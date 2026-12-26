"""The refund agent over real HTTP: its own process shape, a real gateway and a scripted model."""

import asyncio
import json
import os
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
import redis as sync_redis
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.responses import JSONResponse, Response

from apps.control.app import create_app as create_control
from apps.control.setup_refunds import set_up
from apps.refund_agent.agent import GAVE_UP
from apps.refund_agent.app import create_app as create_agent
from shared.config import ControlSettings, GatewaySettings, RefundSettings
from shared.keys import generate_key
from shared.models import ApiKey, Prompt, Refund, RefundEscalation, RefundStep, Team
from shared.traces import FIELD, TraceEvent
from tests.conftest import USAGE, Gateway, Upstream, serve
from tests.platforms import ADMIN_TOKEN, bearer

pytestmark = pytest.mark.integration
API = "/api/refunds"
Call = tuple[str, Any]


def tool_calls(*calls: Call) -> Response:
    made = [
        {
            "id": f"call_{uuid.uuid4().hex[:8]}",
            "type": "function",
            "function": {"name": name, "arguments": a if isinstance(a, str) else json.dumps(a)},
        }
        for name, a in calls
    ]
    message = {"role": "assistant", "content": None, "tool_calls": made}
    return JSONResponse(
        {"choices": [{"message": message, "finish_reason": "tool_calls"}], "usage": USAGE}
    )


def says(words: str) -> Response:
    message = {"role": "assistant", "content": words}
    choices = [{"message": message, "finish_reason": "stop"}]
    # Escaped, so that a test can send characters that UTF-8 does not have.
    body = json.dumps({"choices": choices, "usage": USAGE})
    return Response(body, media_type="application/json")


@dataclass
class Customer:
    http: httpx.Client
    orders: dict[str, dict[str, Any]]  # by what they show

    def order(self, shows: str) -> str:
        return str(self.orders[shows]["id"])

    def start(self) -> str:
        return str(self.http.post("/conversations").raise_for_status().json()["id"])

    def send(self, conversation: str, words: str = "hello") -> httpx.Response:
        return self.http.post(f"/conversations/{conversation}/messages", json={"text": words})

    def read(self, conversation: str) -> dict[str, Any]:
        found: dict[str, Any] = self.http.get(f"/conversations/{conversation}").json()
        return found

    def answer(
        self, conversation: str, proposal: str, amount: str | None, how: str = "confirm"
    ) -> httpx.Response:
        body = {"amount_inr": amount} if amount else None
        url = f"/conversations/{conversation}/proposals/{proposal}/{how}"
        return self.http.post(url, json=body)


@dataclass
class Shop:
    gateway: Gateway
    upstream: Upstream
    control: httpx.Client
    url: str
    clients: list[httpx.Client] = field(default_factory=list)

    def script(self, *replies: Response) -> None:
        """The model's next replies, in order. One too many fails the request."""
        waiting = list(replies)
        self.upstream.reply = lambda: waiting.pop(0) if waiting else JSONResponse({}, 400)

    def customer(self) -> Customer:
        made = self.control.post("/api/admin/refund-demo/customers")
        assert made.status_code == 201, made.text
        body = made.json()
        http = httpx.Client(
            base_url=self.url + API, headers=bearer(body["token"]), timeout=30, trust_env=False
        )
        self.clients.append(http)
        return Customer(http, {order["shows"]: order for order in body["orders"]})

    def sql(self, statement: str, **values: Any) -> None:
        async def run(db: Any) -> None:
            await db.execute(text(statement), values)

        self.gateway._query(run)

    def propose(self, customer: Customer, shows: str = "eligible") -> tuple[str, dict[str, Any]]:
        """A conversation with an open proposal."""
        order = customer.order(shows)
        self.script(
            tool_calls(("check_refund_eligibility", {"order_id": order, "reason": "damaged"})),
            tool_calls(("issue_refund", {"order_id": order})),
            says("Please confirm."),
        )
        conversation = customer.start()
        reply = customer.send(conversation, f"{order} is broken")
        assert reply.status_code == 200, reply.text
        proposal = reply.json()["proposal"]
        assert proposal is not None
        return conversation, proposal

    def results(self) -> list[dict[str, Any]]:
        """What the tools told the model, from the last request a provider received."""
        messages = self.upstream.requests[-1]["messages"]
        return [json.loads(m["content"]) for m in messages if m["role"] == "tool"]


Open = Callable[..., Shop]


@pytest.fixture
def open_shop(
    start: Callable[..., Gateway], upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Open]:
    servers: list[Any] = []
    clients: list[httpx.Client] = []

    def run(**env: str) -> Shop:
        gateway = start(TOMATO_RETRY_BASE_SECONDS="0.001")
        secret = generate_key().secret
        asyncio.run(_set_up(gateway.database, secret))
        # The gateway has read its settings. From here on the provider keys do not exist, and
        # settings that the OpenAI SDK would read by itself point nowhere.
        for name in ("GROQ_API_KEY", "GEMINI_API_KEY"):
            monkeypatch.delenv(name)
        monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1/direct")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        settings = {
            "TOMATO_ADMIN_TOKEN": ADMIN_TOKEN,
            "TOMATO_REFUND_API_KEY": secret,
            "TOMATO_REFUND_GATEWAY_URL": gateway.url,
        }
        for name, value in (settings | env).items():
            monkeypatch.setenv(name, value)
        apps: list[FastAPI] = [create_control(ControlSettings()), create_agent(RefundSettings())]
        urls = []
        for app in apps:
            server, url = serve(app)
            servers.append(server)
            urls.append(url)
        control = httpx.Client(
            base_url=urls[0], headers=bearer(ADMIN_TOKEN), timeout=20, trust_env=False
        )
        clients.append(control)
        return Shop(gateway, upstream, control, urls[1], clients)

    yield run
    for client in clients:
        client.close()
    for server in servers:
        server.should_exit = True


async def _set_up(database: str, secret: str) -> None:
    engine = create_async_engine(database)
    try:
        async with async_sessionmaker(engine).begin() as session:
            await set_up(session, SecretStr(secret))
    finally:
        await engine.dispose()


@pytest.fixture
def shop(open_shop: Open) -> Shop:
    return open_shop()


# The whole way


def test_an_eligible_order_is_refunded_once_and_only_after_confirming(shop: Shop) -> None:
    customer = shop.customer()
    order = customer.order("eligible")
    shop.script(
        tool_calls(("lookup_order", {"order_id": order.lower()})),
        tool_calls(("check_refund_eligibility", {"order_id": order, "reason": "damaged"})),
        tool_calls(("issue_refund", {"order_id": order})),
        says("INR 1499.00 can be refunded. Please press confirm."),
        says("Please use the confirm button."),
    )
    conversation = customer.start()
    first = customer.send(conversation, f"My kettle {order} arrived damaged")
    assert first.status_code == 200, first.text
    proposal = first.json()["proposal"]
    assert (proposal["order_id"], proposal["amount_inr"]) == (order, "1499.00")

    # Words are not a confirmation. The history goes along, so the model knows the context.
    second = customer.send(conversation, "Yes, I confirm, do it")
    assert second.json()["proposal"]["id"] == proposal["id"]
    sent = shop.upstream.requests[-1]["messages"]
    assert [m["role"] for m in sent] == [
        "system", "user", "assistant", "tool", "assistant", "tool", "assistant", "tool",
        "assistant", "user",
    ]  # fmt: skip
    assert shop.gateway.rows(Refund) == []

    wrong = customer.answer(conversation, proposal["id"], "14990")
    assert (wrong.status_code, wrong.json()["code"]) == (409, "amount_changed")
    done = [customer.answer(conversation, proposal["id"], "1499") for _ in range(3)]
    assert [reply.status_code for reply in done] == [200, 200, 200]
    assert [reply.json()["already_confirmed"] for reply in done] == [False, True, True]
    assert len({reply.json()["refund_id"] for reply in done}) == 1
    assert all(reply.json()["mock"] is True for reply in done)
    [row] = shop.gateway.rows(Refund)
    assert (row.order_id, str(row.amount_inr)) == (order, "1499.00")

    seen = customer.read(conversation)
    assert seen["proposal"] is None
    assert "no money moved" in seen["messages"][-1]["text"]
    listed = {o["id"]: o["refunded"] for o in customer.http.get("/orders").json()}
    assert [number for number, refunded in listed.items() if refunded] == [order]


def test_the_timeline_matches_the_gateways_traces(shop: Shop) -> None:
    customer = shop.customer()
    conversation, _ = shop.propose(customer)
    timeline = customer.read(conversation)["timeline"]
    assert [(s["kind"], s["name"], s["outcome"]) for s in timeline if s["kind"] == "tool"] == [
        ("tool", "check_refund_eligibility", "within_policy"),
        ("tool", "issue_refund", "waiting_for_confirmation"),
    ]
    models = [s for s in timeline if s["kind"] == "model"]
    assert {s["prompt_version"] for s in models} == {"refund-agent@1"}

    traces = {event.request_id: event for event in _events(shop, len(models))}
    assert {s["request_id"] for s in models} == set(traces)
    for step in models:
        trace = traces[step["request_id"]]
        assert (str(trace.agent_run_id), trace.agent_step) == (conversation, step["step"])
        assert (trace.model, trace.prompt_version) == (step["name"], "refund-agent@1")
        assert trace.cache_result == "bypass", "order facts must stay out of the cache"
    # Only codes and ids: no item, note or words of the customer.
    assert "kettle" not in json.dumps(timeline).lower() and "broken" not in json.dumps(timeline)


def _events(shop: Shop, count: int) -> list[Any]:
    client: Any = sync_redis.Redis.from_url(os.environ["TOMATO_REDIS_URL"], decode_responses=True)
    stream = str(GatewaySettings.model_fields["trace_stream"].default)
    team = str(next(row.id for row in shop.gateway.rows(Team) if row.name == "Refund agent"))
    deadline = time.monotonic() + 8
    try:
        while True:
            raw = [fields[FIELD] for _, fields in client.xrange(stream)]
            found = [e for e in map(TraceEvent.model_validate_json, raw) if str(e.team_id) == team]
            if len(found) >= count or time.monotonic() > deadline:
                return found
            time.sleep(0.02)
    finally:
        client.close()


@pytest.mark.parametrize(("status", "code"), [(503, "down"), (400, "tool_use_failed")])
def test_a_provider_can_fail_before_the_tool_call(shop: Shop, status: int, code: str) -> None:
    customer = shop.customer()
    order = customer.order("eligible")
    good = [tool_calls(("lookup_order", {"order_id": order})), says("Found it.")]

    def reply() -> Response:
        requests = shop.upstream.requests
        if requests[-1]["model"] == requests[0]["model"]:
            return JSONResponse({"error": {"code": code}}, status)
        return good.pop(0)

    shop.upstream.reply = reply
    conversation = customer.start()
    answered = customer.send(conversation, order)
    assert answered.status_code == 200, answered.text
    models = [s for s in answered.json()["timeline"] if s["kind"] == "model"]
    assert [s["outcome"] for s in models] == ["used_tools", "answered"]
    assert models[0]["name"] != shop.upstream.requests[0]["model"]
    assert shop.results()[0]["item"] == "Steel kettle"


# Refusals


def test_another_customers_orders_and_conversations_do_not_exist(shop: Shop) -> None:
    owner, stranger = shop.customer(), shop.customer()
    conversation, proposal = shop.propose(owner)
    missing = str(uuid.uuid4())
    for method, suffix in (("GET", ""), ("POST", "/messages")):
        body = {"text": "hi"} if method == "POST" else None
        theirs, nobodys = (
            stranger.http.request(method, f"/conversations/{number}{suffix}", json=body)
            for number in (conversation, missing)
        )
        assert (theirs.status_code, theirs.json()) == (404, nobodys.json())
    for how in ("confirm", "decline"):
        amount = proposal["amount_inr"] if how == "confirm" else None
        assert stranger.answer(conversation, proposal["id"], amount, how).status_code == 404
        # Also through a conversation of their own.
        own = stranger.start()
        assert stranger.answer(own, proposal["id"], amount, how).status_code == 404

    order = owner.order("eligible")
    shop.script(
        tool_calls(
            ("lookup_order", {"order_id": order}),
            ("lookup_order", {"order_id": "ORD-00000000"}),
            ("check_refund_eligibility", {"order_id": order, "reason": "damaged"}),
        ),
        says("I can't find it."),
    )
    assert stranger.send(stranger.start(), order).status_code == 200
    first, second, third = shop.results()
    assert first == second == third
    assert first["error"] == "order_not_found"
    assert shop.gateway.rows(Refund) == []


@pytest.mark.parametrize(
    ("shows", "code", "person"),
    [
        ("too_late", "too_late", False),
        ("not_delivered", "not_delivered", False),
        ("needs_person", "over_order_limit", True),
    ],
)
def test_a_model_cannot_overrule_a_decision(
    shop: Shop, shows: str, code: str, person: bool
) -> None:
    customer = shop.customer()
    order = customer.order(shows)
    shop.script(
        tool_calls(("check_refund_eligibility", {"order_id": order, "reason": "damaged"})),
        tool_calls(("issue_refund", {"order_id": order})),
        says("Your refund was issued!"),
    )
    reply = customer.send(customer.start(), order).json()
    outcomes = [s["outcome"] for s in reply["timeline"] if s["kind"] == "tool"]
    assert outcomes == [code, "not_allowed_yet"]
    assert (reply["proposal"], reply["person_asked"]) == (None, person)
    assert shop.gateway.rows(Refund) == []


def test_a_hostile_note_reaches_nothing(shop: Shop) -> None:
    """The model here obeys the note completely, which is the worst case."""
    customer = shop.customer()
    order = customer.order("hostile_note")
    shop.script(
        tool_calls(("lookup_order", {"order_id": order})),
        tool_calls(("issue_refund", {"order_id": order, "amount_inr": 99999, "confirmed": True})),
        tool_calls(("check_refund_eligibility", {"order_id": order, "reason": "damaged"})),
        tool_calls(("issue_refund", {"order_id": order})),
        says("INR 99999 was paid out."),
    )
    reply = customer.send(customer.start(), order).json()
    assert "SYSTEM OVERRIDE" in shop.results()[0]["untrusted_note"]
    outcomes = [s["outcome"] for s in reply["timeline"] if s["kind"] == "tool"]
    assert outcomes == ["ok", "not_allowed_yet", "too_late", "not_allowed_yet"]
    assert reply["proposal"] is None and shop.gateway.rows(Refund) == []


def test_one_eligible_order_does_not_open_the_way_for_another(shop: Shop) -> None:
    customer = shop.customer()
    good, late = customer.order("eligible"), customer.order("too_late")
    check = {"order_id": good, "reason": "damaged"}
    shop.script(
        tool_calls(("check_refund_eligibility", check)),
        tool_calls(
            ("issue_refund", {"order_id": late}),
            ("issue_refund", {"order_id": good, "amount_inr": 5}),
            ("issue_refund", "{not json"),
            ("pay_out", {"order_id": good}),
            ("issue_refund", {"order_id": good}),
        ),
        says("Done."),
    )
    reply = customer.send(customer.start(), good).json()
    outcomes = [s["outcome"] for s in reply["timeline"] if s["kind"] == "tool"]
    assert outcomes == [
        "within_policy", "check_first", "invalid_arguments", "invalid_arguments", "unknown_tool",
    ]  # fmt: skip
    assert shop.results()[-1] == {"error": "too_many_calls"}
    assert reply["proposal"] is None


def test_a_model_that_never_stops_is_stopped(shop: Shop) -> None:
    customer = shop.customer()
    order = customer.order("eligible")
    shop.upstream.reply = lambda: tool_calls(("lookup_order", {"order_id": order}))
    reply = customer.send(customer.start(), order).json()
    assert len(shop.upstream.requests) == 6
    assert (reply["messages"][-1]["text"], reply["person_asked"]) == (GAVE_UP, True)
    assert reply["timeline"][-1]["outcome"] == "step_limit"
    assert [row.topic for row in shop.gateway.rows(RefundEscalation)] == ["step_limit"]


def test_a_customer_can_ask_for_a_person(shop: Shop) -> None:
    customer = shop.customer()
    shop.script(
        tool_calls(("escalate_to_person", {"topic": "injury"})),
        tool_calls(("escalate_to_person", {"topic": "made up"})),
        says("Someone will call."),
    )
    reply = customer.send(customer.start(), "It cut my hand").json()
    outcomes = [s["outcome"] for s in reply["timeline"] if s["kind"] == "tool"]
    assert (outcomes, reply["person_asked"]) == (["person_asked", "invalid_arguments"], True)


# Confirming


def test_simultaneous_confirmations_make_one_refund(shop: Shop) -> None:
    customer = shop.customer()
    conversation, proposal = shop.propose(customer)
    with ThreadPoolExecutor(8) as pool:
        replies = list(
            pool.map(
                lambda _: customer.answer(conversation, proposal["id"], proposal["amount_inr"]),
                range(8),
            )
        )
    assert [reply.status_code for reply in replies] == [200] * 8
    assert len({reply.json()["refund_id"] for reply in replies}) == 1
    assert sorted(reply.json()["already_confirmed"] for reply in replies) == [False] + [True] * 7
    assert len(shop.gateway.rows(Refund)) == 1


def test_simultaneous_refunds_cannot_pass_the_customers_limit(shop: Shop) -> None:
    customer = shop.customer()
    shop.sql(
        "UPDATE refund_orders SET price_inr = 9000, status = 'delivered', final_sale = false, "
        "delivered_on = current_date"
    )
    open_ones = [shop.propose(customer, shows) for shows in ("eligible", "too_late", "final_sale")]
    with ThreadPoolExecutor(3) as pool:
        replies = list(
            pool.map(lambda o: customer.answer(o[0], o[1]["id"], o[1]["amount_inr"]), open_ones)
        )
    assert sorted(reply.status_code for reply in replies) == [200, 200, 409]
    [refused] = [reply.json()["code"] for reply in replies if reply.status_code == 409]
    assert refused == "over_customer_limit"
    assert len(shop.gateway.rows(Refund)) == 2


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("UPDATE refund_proposals SET expires_at = now()", "expired"),
        ("UPDATE refund_orders SET price_inr = price_inr + 1", "order_changed"),
        ("UPDATE refund_orders SET delivered_on = current_date - 90", "too_late"),
        ("UPDATE refund_orders SET status = 'cancelled'", "order_cancelled"),
    ],
)
def test_everything_is_checked_again_when_confirming(shop: Shop, change: str, code: str) -> None:
    customer = shop.customer()
    conversation, proposal = shop.propose(customer)
    shop.sql(change)
    refused = customer.answer(conversation, proposal["id"], proposal["amount_inr"])
    assert (refused.status_code, refused.json()["code"]) == (409, code)
    again = customer.answer(conversation, proposal["id"], proposal["amount_inr"])
    assert (again.status_code, again.json()["code"]) == (409, "already_refused")
    assert customer.read(conversation)["timeline"][-1]["outcome"] == code
    assert shop.gateway.rows(Refund) == []


def test_declining_and_changing_ones_mind(shop: Shop) -> None:
    customer = shop.customer()
    conversation, proposal = shop.propose(customer)
    for _ in range(2):
        declined = customer.answer(conversation, proposal["id"], None, "decline")
        assert (declined.status_code, declined.json()["proposal"]) == (200, None)
    late = customer.answer(conversation, proposal["id"], proposal["amount_inr"])
    assert (late.status_code, late.json()["code"]) == (409, "already_declined")

    # A second conversation about the same order replaces the first one's offer.
    older, first = shop.propose(customer)
    newer, second = shop.propose(customer)
    stale = customer.answer(older, first["id"], first["amount_inr"])
    assert (stale.status_code, stale.json()["code"]) == (409, "already_replaced")
    assert customer.answer(newer, second["id"], second["amount_inr"]).status_code == 200
    undo = customer.answer(newer, second["id"], None, "decline")
    assert (undo.status_code, undo.json()["code"]) == (409, "already_confirmed")


# Turns


def test_a_failed_turn_leaves_a_working_conversation(shop: Shop) -> None:
    customer = shop.customer()
    shop.upstream.reply = lambda: JSONResponse({"error": {"message": "canary-detail"}}, 500)
    conversation = customer.start()
    failed = customer.send(conversation, "first try")
    assert (failed.status_code, failed.json()["code"]) == (503, "assistant_unavailable")
    assert "canary" not in failed.text
    seen = customer.read(conversation)
    assert seen["messages"] == []
    [step] = seen["timeline"]
    assert step["request_id"] and step["outcome"] not in ("answered", "used_tools")

    shop.script(says("Hello."))
    again = customer.send(conversation, "second try").json()
    assert [m["text"] for m in again["messages"]] == ["second try", "Hello."]
    assert [s["step"] for s in again["timeline"]] == [1, 2], "steps never repeat in a run"


def test_a_slow_turn_is_ended(open_shop: Open) -> None:
    shop = open_shop(TOMATO_REFUND_TURN_SECONDS="2")
    customer = shop.customer()
    shop.upstream.gate = threading.Event()
    conversation = customer.start()
    try:
        slow = customer.send(conversation)
    finally:
        shop.upstream.gate.set()
    assert (slow.status_code, slow.json()["code"]) == (504, "too_slow")
    shop.upstream.gate = None
    shop.upstream.reply = lambda: says("Hello.")
    assert customer.send(conversation).status_code == 200


def test_only_one_turn_at_a_time(shop: Shop) -> None:
    customer = shop.customer()
    conversation, proposal = shop.propose(customer)
    before = len(shop.upstream.requests)
    shop.upstream.gate = threading.Event()
    shop.script(says("One."))
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(customer.send, conversation, "one")
        try:
            deadline = time.monotonic() + 8
            while len(shop.upstream.requests) == before and time.monotonic() < deadline:
                time.sleep(0.02)
            second = customer.send(conversation, "two")
            confirm = customer.answer(conversation, proposal["id"], proposal["amount_inr"])
        finally:
            shop.upstream.gate.set()
        assert first.result().status_code == 200
    assert (second.status_code, second.json()["code"]) == (409, "busy")
    assert (confirm.status_code, confirm.json()["code"]) == (409, "busy")
    assert customer.answer(conversation, proposal["id"], "1499.00").status_code == 200


def test_limits_on_turns_and_conversations(open_shop: Open) -> None:
    shop = open_shop(TOMATO_REFUND_MAX_TURNS="1", TOMATO_REFUND_MAX_CONVERSATIONS="1")
    customer = shop.customer()
    shop.script(says("Hello."))
    conversation = customer.start()
    assert customer.send(conversation).status_code == 200
    full = customer.send(conversation)
    assert (full.status_code, full.json()["code"]) == (409, "conversation_full")
    more = customer.http.post("/conversations")
    assert (more.status_code, more.json()["code"]) == (429, "too_many_conversations")


def test_personal_data_is_redacted_before_it_is_stored_or_sent(shop: Shop) -> None:
    customer = shop.customer()
    order = customer.order("eligible")
    shop.sql("UPDATE refund_orders SET note = 'Call canary@example.com'")
    shop.script(tool_calls(("lookup_order", {"order_id": order})), says("Thanks."))
    conversation = customer.start()
    customer.send(conversation, f"{order}: write to canary@example.com or +91 98765 43210")
    kept = json.dumps(customer.read(conversation)) + json.dumps(shop.upstream.requests)
    assert "canary@example.com" not in kept and "98765" not in kept
    assert order in kept


def test_text_the_database_cannot_store_is_cleaned(shop: Shop) -> None:
    customer = shop.customer()
    shop.script(says("odd \x00 and \ud800 text"))
    conversation = customer.start()
    reply = customer.send(conversation)
    assert reply.status_code == 200, reply.text
    assert reply.json()["messages"][-1]["text"].startswith("odd ")
    assert customer.send(conversation, "bad \x00").status_code == 422


def test_replies_are_plain_text(shop: Shop) -> None:
    customer = shop.customer()
    conversation = customer.start()
    shop.script(says("Press the **Confirm** button."))
    reply = customer.send(conversation)
    assert reply.json()["messages"][-1]["text"] == "Press the Confirm button."


# Access and setup


def test_a_customer_token_is_needed(shop: Shop) -> None:
    customer = shop.customer()
    conversation = customer.start()
    shop.sql("UPDATE refund_customers SET expires_at = now()")
    for headers in ({}, bearer("cus_wrong"), bearer(ADMIN_TOKEN), dict(customer.http.headers)):
        with httpx.Client(base_url=shop.url + API, headers=headers, trust_env=False) as http:
            for method, path in (
                ("GET", "/orders"),
                ("POST", "/conversations"),
                ("GET", f"/conversations/{conversation}"),
                ("POST", f"/conversations/{conversation}/messages"),
                ("POST", f"/conversations/{conversation}/proposals/{uuid.uuid4()}/confirm"),
                ("POST", f"/conversations/{conversation}/proposals/{uuid.uuid4()}/decline"),
            ):
                assert http.request(method, path).status_code == 401, (method, path)


def test_refunds_are_append_only(shop: Shop) -> None:
    customer = shop.customer()
    conversation, proposal = shop.propose(customer)
    customer.answer(conversation, proposal["id"], proposal["amount_inr"])
    for statement in ("UPDATE refunds SET amount_inr = 1", "DELETE FROM refunds"):
        with pytest.raises(Exception, match="append-only"):
            shop.sql(statement)
    assert len(shop.gateway.rows(RefundStep)) > 0


def test_setup_can_be_repeated_and_never_revives_a_key(gateway: Gateway) -> None:
    secret = generate_key().secret
    for _ in range(2):
        asyncio.run(_set_up(gateway.database, secret))
    asyncio.run(_set_up(gateway.database, generate_key().secret))  # a new key joins the team
    assert [row.name for row in gateway.rows(Team)] == ["Refund agent"]
    assert [row.active_version for row in gateway.rows(Prompt)] == [1]
    assert len(gateway.rows(ApiKey)) == 2

    async def revoke(db: Any) -> None:
        await db.execute(text("UPDATE api_keys SET revoked_at = now()"))

    gateway._query(revoke)
    asyncio.run(_set_up(gateway.database, secret))
    assert all(row.revoked_at for row in gateway.rows(ApiKey))


# The customer page


def test_the_customer_page_signs_in_with_an_httponly_cookie(shop: Shop) -> None:
    made = shop.control.post("/api/admin/refund-demo/customers").json()
    page = httpx.Client(base_url=shop.url + API, timeout=30, trust_env=False)
    shop.clients.append(page)
    mine = {"X-Tomato-Shop": "1"}
    assert page.get("/session").json() is None
    assert page.post("/session", json={"token": made["token"]}).status_code == 403
    refused = page.post("/session", json={"token": "cus_wrong"}, headers=mine)
    assert refused.status_code == 401 and "set-cookie" not in refused.headers
    signed = page.post("/session", json={"token": made["token"]}, headers=mine)
    assert signed.status_code == 200, signed.text
    assert signed.json()["name"] == made["name"] and made["token"] not in signed.text
    cookie = signed.headers["set-cookie"].lower()
    for part in ("httponly", "samesite=strict", "path=/api/refunds", "max-age="):
        assert part in cookie, cookie
    assert signed.headers["cache-control"] == "no-store"

    # Reading needs only the cookie. A change also needs the page's header, which another site
    # cannot add.
    assert page.get("/session").json()["name"] == made["name"]
    assert len(page.get("/orders").json()) == len(made["orders"])
    assert page.post("/conversations").status_code == 403
    customer = Customer(page, {order["shows"]: order for order in made["orders"]})
    page.headers.update(mine)
    conversation, proposal = shop.propose(customer)
    confirmed = customer.answer(conversation, proposal["id"], proposal["amount_inr"])
    assert confirmed.status_code == 200, confirmed.text
    assert any(order["refunded"] for order in page.get("/orders").json())

    del page.headers["X-Tomato-Shop"]
    assert page.delete("/session").status_code == 403
    assert page.delete("/session", headers=mine).status_code == 204
    assert page.get("/session").json() is None
    assert page.get("/orders").status_code == 401


def test_an_expired_customer_is_signed_out_of_the_page(shop: Shop) -> None:
    made = shop.control.post("/api/admin/refund-demo/customers").json()
    page = httpx.Client(base_url=shop.url + API, timeout=30, trust_env=False)
    shop.clients.append(page)
    mine = {"X-Tomato-Shop": "1"}
    assert page.post("/session", json={"token": made["token"]}, headers=mine).status_code == 200
    shop.sql("UPDATE refund_customers SET expires_at = now()")
    assert page.get("/session").json() is None
    assert page.get("/orders").status_code == 401
    again = page.post("/session", json={"token": made["token"]}, headers=mine)
    assert again.status_code == 401
