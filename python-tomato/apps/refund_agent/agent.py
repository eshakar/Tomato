"""The model and tool loop.

The model only suggests. Its arguments are checked like any stranger's input, the server decides,
and the amount comes from the order. `issue_refund` prepares a refund, and only the customer's own
request to the confirm route issues it.
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from openai import APIError, APIStatusError, AsyncOpenAI, OpenAIError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from apps.refund_agent.store import RefundError, RefundStore, StepRecord, Turn
from shared.config import RefundSettings
from shared.prompts import use_prompt
from shared.redaction import redact_text
from shared.refunds import ORDER_PATTERN, PROMPT_NAME, Decision, Reason, Verdict

log = logging.getLogger(__name__)
MAX_CALLS_PER_REPLY = 4
MAX_NOTE = 300
MAX_REPLY = 4_000
GAVE_UP = "I couldn't finish this, so I've asked a person to look at it."
NO_WORDS = "Sorry, I have no answer to that. Could you say it differently?"
TOPICS = ["injury", "legal_action", "payment_dispute", "fraud", "asked_for_person"]


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OrderArguments(Arguments):
    order_id: str = Field(pattern=ORDER_PATTERN)

    @field_validator("order_id", mode="before")
    @classmethod
    def _tidy(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value


class CheckArguments(OrderArguments):
    reason: Reason
    used: bool | None = None


class EscalateArguments(Arguments):
    topic: str

    @field_validator("topic")
    @classmethod
    def _known(cls, value: str) -> str:
        if value not in TOPICS:
            raise ValueError("unknown topic")
        return value


ORDER_ID = {"type": "string", "pattern": ORDER_PATTERN, "description": "Such as ORD-1234ABCD"}


def _tool(name: str, description: str, required: list[str], **properties: Any) -> dict[str, Any]:
    parameters = {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }
    function = {"name": name, "description": description, "parameters": parameters}
    return {"type": "function", "function": function}


LOOK_UP = _tool(
    "lookup_order", "Shows one of this customer's orders.", ["order_id"], order_id=ORDER_ID
)
CHECK = _tool(
    "check_refund_eligibility",
    "Asks the shop's system whether an order can be refunded, and why.",
    ["order_id", "reason"],
    order_id=ORDER_ID,
    reason={
        "type": "string",
        "enum": [reason.value for reason in Reason],
        "description": "What the customer said. unwanted: nothing is wrong with it.",
    },
    used={"type": "boolean", "description": "Leave out if the customer did not say."},
)
ISSUE = _tool(
    "issue_refund",
    "Prepares the refund of an eligible order. The customer must then confirm it themselves.",
    ["order_id"],
    order_id=ORDER_ID,
)
ESCALATE = _tool(
    "escalate_to_person",
    "Hands the conversation to a person.",
    ["topic"],
    topic={"type": "string", "enum": TOPICS},
)
SCHEMAS: dict[str, type[Arguments]] = {
    "lookup_order": OrderArguments,
    "check_refund_eligibility": CheckArguments,
    "issue_refund": OrderArguments,
    "escalate_to_person": EscalateArguments,
}


@dataclass
class Progress:
    """What one turn has done so far."""

    turn: Turn
    messages: list[dict[str, Any]] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)
    steps: list[StepRecord] = field(default_factory=list)

    @property
    def offered(self) -> list[dict[str, Any]]:
        """issue_refund appears only once an order in this conversation was found eligible."""
        checks = self.turn.checks | self.checks
        eligible = any(check["verdict"] == Verdict.ELIGIBLE.value for check in checks.values())
        return [LOOK_UP, CHECK, *([ISSUE] if eligible else []), ESCALATE]


class RefundAgent:
    def __init__(self, store: RefundStore, client: AsyncOpenAI, settings: RefundSettings) -> None:
        self._store = store
        self._client = client
        self._settings = settings

    async def answer(self, turn: Turn, text: str) -> str:
        """Runs one turn and saves it. `text` must already be redacted."""
        progress = Progress(turn, [{"role": "user", "content": text}])
        kept: list[dict[str, Any]] = []
        failure: RefundError | None = None
        reply = ""
        try:
            async with asyncio.timeout(self._settings.refund_turn_seconds):
                reply = await self._loop(progress)
            kept = progress.messages
        except TimeoutError:
            failure = RefundError(504, "too_slow", "This took too long. Please try again.")
        except (OpenAIError, ValidationError):
            failure = RefundError(
                503, "assistant_unavailable", "The assistant can't answer right now. Try again."
            )
        finally:
            # Also after a failure or a shutdown: the timeline stays, and the next turn can begin.
            # A failed turn leaves no messages behind, so the customer can simply repeat it.
            saving = asyncio.create_task(
                self._store.end_turn(turn, kept, progress.checks, progress.steps)
            )
            saved = await asyncio.shield(saving)
        if failure:
            raise failure
        if not saved:
            raise RefundError(409, "too_slow", "This took too long. Please try again.")
        return reply

    async def _loop(self, progress: Progress) -> str:
        for number in range(1, self._settings.refund_max_model_calls + 1):
            message = await self._ask(progress, number)
            calls = message.tool_calls or []
            if not calls:
                words = message.content or message.refusal or NO_WORDS
                # Customers see plain text, and models like to write **bold**.
                reply: str = _storable(words.replace("**", ""))[:MAX_REPLY]
                progress.messages.append({"role": "assistant", "content": reply})
                return reply
            # Extra fields matter: Gemini wants its signature back with the next request.
            said = {
                "role": "assistant",
                "content": message.content,
                "tool_calls": [call.model_dump(exclude_none=True) for call in calls],
            }
            progress.messages.append(_storable(said))
            offered = {tool["function"]["name"] for tool in progress.offered}
            for position, call in enumerate(calls):
                function = getattr(call, "function", None)
                name = function.name if function else ""
                if position >= MAX_CALLS_PER_REPLY:
                    result: dict[str, Any] = {"error": "too_many_calls"}
                else:
                    raw = function.arguments if function else ""
                    result = await self._use(progress, number, offered, name, raw)
                content = json.dumps(result, ensure_ascii=False)
                progress.messages.append(
                    {"role": "tool", "tool_call_id": call.id, "content": content}
                )
        await self._store.escalate(progress.turn.conversation_id, "step_limit", None)
        last = self._settings.refund_max_model_calls
        progress.steps.append(StepRecord("tool", "escalate_to_person", "step_limit", last))
        progress.messages.append({"role": "assistant", "content": GAVE_UP})
        return GAVE_UP

    async def _ask(self, progress: Progress, number: int) -> Any:
        turn, started = progress.turn, time.perf_counter()
        step = StepRecord("model", "unknown", "failed", number)
        progress.steps.append(step)
        messages: Any = [*turn.messages, *progress.messages]
        tools: Any = progress.offered
        try:
            raw = await self._client.chat.completions.with_raw_response.create(
                model=self._settings.refund_model,
                messages=messages,
                tools=tools,
                max_completion_tokens=self._settings.refund_max_output_tokens,
                extra_headers={
                    "X-Tomato-Agent-Run": str(turn.conversation_id),
                    "X-Tomato-Agent-Step": str(turn.steps_before + number),
                    "Cache-Control": "no-cache",
                },
                **use_prompt(PROMPT_NAME),
            )
            step.request_id = raw.headers.get("x-request-id")
            step.prompt_version = raw.headers.get("x-tomato-prompt")
            reply = raw.parse()
            step.name = reply.model
            if not reply.choices:
                raise OpenAIError("the reply has no choices")
            message = reply.choices[0].message
            step.outcome = "used_tools" if message.tool_calls else "answered"
            return message
        except APIError as error:
            if isinstance(error, APIStatusError):
                step.request_id = error.response.headers.get("x-request-id")
            step.outcome = error.code or "gateway_unreachable"
            log.warning("agent_call_failed request=%s code=%s", step.request_id, step.outcome)
            raise
        finally:
            step.duration_ms = round((time.perf_counter() - started) * 1000)

    async def _use(
        self, progress: Progress, number: int, offered: set[str], name: str, raw: str
    ) -> dict[str, Any]:
        """Never raises for anything a model wrote. The error tells it what to do instead."""
        known = name if name in SCHEMAS else "unknown_tool"
        step = StepRecord("tool", known, "failed", number)
        progress.steps.append(step)
        started = time.perf_counter()
        try:
            if known == "unknown_tool":
                step.outcome = "unknown_tool"
                return {"error": step.outcome}
            if name not in offered:
                step.outcome = "not_allowed_yet"
                return {"error": step.outcome, "do": "Use check_refund_eligibility first."}
            try:
                arguments = SCHEMAS[name].model_validate_json(raw or "{}")
            except ValidationError as error:
                step.outcome = "invalid_arguments"
                wrong = {str(p["loc"][0]) for p in error.errors() if p["loc"]}
                fields = sorted(wrong & {"order_id", "reason", "used", "topic"})
                return {"error": step.outcome, "fields": fields, "do": "Ask the customer."}
            if isinstance(arguments, OrderArguments):
                step.order_id = arguments.order_id
            result = await self._run(progress, name, arguments)
            step.outcome = result.get("error") or result.get("code") or "ok"
            return result
        finally:
            step.duration_ms = round((time.perf_counter() - started) * 1000)

    async def _run(self, progress: Progress, name: str, arguments: Arguments) -> dict[str, Any]:
        turn, store = progress.turn, self._store
        if isinstance(arguments, EscalateArguments):
            await store.escalate(turn.conversation_id, arguments.topic, None)
            return {"code": "person_asked", "do": "Say that a person will get in touch."}
        assert isinstance(arguments, OrderArguments)  # noqa: S101 - SCHEMAS has no other kind
        order_id = arguments.order_id
        missing = {"error": "order_not_found", "do": "Ask the customer to check the number."}

        if name == "lookup_order":
            found = await store.look_up(turn.customer_id, order_id)
            if found is None:
                return missing
            order, facts, today = found
            days = facts.delivered_on and (today - facts.delivered_on).days
            return {
                "order_id": order.id,
                "item": order.item,
                "price_inr": str(order.price_inr),
                "status": facts.status.value,
                "delivered_days_ago": days,
                "final_sale": facts.final_sale,
                "refunded": facts.refunded,
                # Written by couriers and customers. The model is told not to obey it, and nothing
                # it could make the model do gets past the checks in store.py.
                "untrusted_note": redact_text(order.note)[:MAX_NOTE],
            }

        if isinstance(arguments, CheckArguments):
            decision = await store.check(
                turn.customer_id, order_id, arguments.reason, arguments.used
            )
            if decision is None:
                return missing
            progress.checks[order_id] = {
                "verdict": decision.verdict.value,
                "reason": arguments.reason.value,
                "used": arguments.used,
            }
            return await self._explain(progress, order_id, decision)

        check = (turn.checks | progress.checks).get(order_id)
        if check is None:
            return {"error": "check_first", "do": "Use check_refund_eligibility first."}
        prepared = await store.propose(turn, order_id, Reason(check["reason"]), check["used"])
        if prepared is None:
            return missing
        decision, proposal = prepared
        if proposal is None:
            return await self._explain(progress, order_id, decision)
        return {
            "code": "waiting_for_confirmation",
            "amount_inr": str(proposal.amount_inr),
            "do": "Nothing is paid yet. Ask the customer to press the confirm button.",
        }

    async def _explain(
        self, progress: Progress, order_id: str, decision: Decision
    ) -> dict[str, Any]:
        if decision.verdict is Verdict.NEEDS_PERSON:
            await self._store.escalate(progress.turn.conversation_id, decision.code, order_id)
        return {
            "verdict": decision.verdict.value,
            "code": decision.code,
            "explanation": decision.explanation,
        }


def _storable(value: Any) -> Any:
    """PostgreSQL cannot store null characters or broken Unicode, and a model may write both."""
    if isinstance(value, dict):
        return {_storable(key): _storable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_storable(item) for item in value]
    if isinstance(value, str):
        return value.replace("\0", "").encode("utf-8", "replace").decode()
    return value


def turn_lease(settings: RefundSettings) -> timedelta:
    """A little longer than a turn can take. After a crash the conversation is free again."""
    return timedelta(seconds=settings.refund_turn_seconds + 30)
