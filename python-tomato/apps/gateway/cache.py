"""Semantic cache: answers a question from an earlier answer to the same question.

It serves simple, general English questions only (questions.py) and never holds up or fails a
request: when anything here is slow or broken, the request goes to a model as usual.
"""

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections import Counter
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.gateway.chat_request import DeveloperMessage, SystemMessage, UserMessage
from apps.gateway.directory import TeamContext
from apps.gateway.encoder import ENCODER_VERSION, EncoderPool
from apps.gateway.guardrails import SafeChatRequest
from apps.gateway.prompts import PromptUsed
from apps.gateway.providers.types import Completion, Delta, Usage
from apps.gateway.questions import Question, disagreement, read_question
from apps.gateway.routing import Route
from shared.catalog import ModelSpec
from shared.config import GatewaySettings
from shared.models import CacheCount, CacheEntry
from shared.redaction import redact_text

log = logging.getLogger(__name__)
# Raise this when questions.py changes, so answers matched by the old rules are left behind.
RULES_VERSION = 2
CANDIDATES = 5
MAX_ANSWER_CHARS = 20_000
PAUSE_SECONDS = 1.0  # after a failure, do not wait on the cache again for this long
FLUSH_SECONDS = 5.0


@dataclass(frozen=True)
class Slot:
    """Where a new answer to this question belongs."""

    team_id: uuid.UUID
    scope: bytes
    question: Question
    embedding: list[float]
    model: ModelSpec
    lifetime: timedelta


@dataclass(frozen=True)
class Lookup:
    result: str  # hit, miss or bypass
    reason: str = ""
    similarity: float | None = None
    completion: Completion | None = None
    slot: Slot | None = None

    def header(self) -> str:
        parts = [self.result]
        if self.reason:
            parts.append(f"reason={self.reason}")
        if self.similarity is not None:
            parts.append(f"similarity={self.similarity:.3f}")
        return "; ".join(parts)

    def record(self) -> dict[str, Any]:
        return {"result": self.result, "reason": self.reason, "similarity": self.similarity}


@dataclass
class Draft:
    """Collects a streamed answer. It becomes complete only if the stream ends normally."""

    content: list[str] = field(default_factory=list)
    refusal: str | None = None
    finish_reason: str = ""

    def add(self, delta: Delta) -> None:
        if delta.content:
            self.content.append(delta.content)
        self.refusal = self.refusal or delta.refusal
        self.finish_reason = delta.finish_reason or self.finish_reason

    def completion(self) -> Completion:
        return Completion("".join(self.content), self.refusal, self.finish_reason, None)


def ineligible(
    chat: SafeChatRequest,
    *,
    enabled: bool,
    chaos: bool,
    declined: bool,
    personal_data: bool,
    templated: bool = False,
) -> str | None:
    """Why this request must not use the cache, before looking at the question itself."""
    messages = chat.messages
    checks = {
        "disabled_for_team": not enabled,
        "chaos": chaos,
        "requested": declined,
        # Two filled-in templates look alike even when their values mean different things.
        "prompt_template": templated,
        "tools": chat.uses_tools,
        "response_format": chat.response_format is not None and chat.response_format.type != "text",
        # Asking for variety. Leaving temperature out does not count.
        "sampling": bool(chat.temperature),
        "personal_data": personal_data,
        "several_turns": not isinstance(messages[-1], UserMessage)
        or not all(isinstance(m, SystemMessage | DeveloperMessage) for m in messages[:-1]),
    }
    return next((reason for reason, applies in checks.items() if applies), None)


def _question_text(chat: SafeChatRequest) -> str:
    content = chat.messages[-1].content
    if isinstance(content, str):
        return content
    return "\n".join(part.text for part in content or [])


def scope_of(
    chat: SafeChatRequest,
    team: TeamContext,
    model: ModelSpec,
    *,
    mode: str,
    locale: str,
    prompt_version: str | None = None,
    variant: str | None = None,
) -> bytes:
    """Everything besides the question that can change an answer. Only equal scopes ever meet."""
    settings, _ = chat.payload_for(model)
    messages = settings.pop("messages")
    config = team.config
    parts = {
        "team": str(team.team_id),
        "mode": mode,
        "model": model.id,
        "route": [config.route_strategy.value, sorted(config.allowed_models)],
        "blocked_topics": sorted(config.blocked_topics),
        "prompt_version": prompt_version,
        "instructions": messages[:-1],
        "speaker": messages[-1].get("name"),
        "settings": settings,
        "locale": locale,
        "encoder": ENCODER_VERSION,
        "rules": RULES_VERSION,
    }
    if variant is not None:
        # Added only when there is one, so entries made outside experiments keep their scope.
        parts["variant"] = variant
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).digest()


class SemanticCache:
    """One per gateway process."""

    def __init__(
        self,
        engine: AsyncEngine,
        encoder: EncoderPool,
        settings: GatewaySettings,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._encoder = encoder
        self._mode = settings.provider_mode.value
        self._timeout = settings.cache_timeout_seconds
        self._write_timeout = settings.dependency_timeout_seconds
        self._max_entries = settings.cache_max_entries_per_team
        self._purge_seconds = settings.cache_purge_seconds
        self._clock = clock
        self._paused_until = 0.0
        self._counts: Counter[tuple[uuid.UUID, date, str, str]] = Counter()
        self._writes: set[asyncio.Task[None]] = set()

    async def look_up(
        self,
        chat: SafeChatRequest,
        team: TeamContext,
        route: Route,
        *,
        personal_data: bool,
        declined: bool,
        locale: str,
        prompt: PromptUsed | None = None,
    ) -> Lookup:
        seen = await self._look_up(chat, team, route, personal_data, declined, locale, prompt)
        day = self._clock().date()
        self._counts[team.team_id, day, seen.result, seen.reason] += 1
        return seen

    async def _look_up(
        self,
        chat: SafeChatRequest,
        team: TeamContext,
        route: Route,
        personal_data: bool,
        declined: bool,
        locale: str,
        prompt: PromptUsed | None,
    ) -> Lookup:
        reason = ineligible(
            chat,
            enabled=team.config.cache_enabled,
            chaos=route.chaos is not None,
            declined=declined,
            personal_data=personal_data,
            templated=prompt is not None and prompt.fills_in_questions,
        )
        if reason:
            return Lookup("bypass", reason)
        question = read_question(_question_text(chat))
        if isinstance(question, str):
            return Lookup("bypass", question)
        if self._encoder.not_ready:
            return Lookup("bypass", self._encoder.not_ready)
        if time.monotonic() < self._paused_until:
            return Lookup("bypass", "cache_unavailable")
        model = route.ranked[0]
        version = prompt.label if prompt else None
        exposure = prompt.exposure if prompt else None
        variant = f"{exposure.experiment_id}:{exposure.variant}" if exposure else None
        scope = scope_of(
            chat,
            team,
            model,
            mode=self._mode,
            locale=locale,
            prompt_version=version,
            variant=variant,
        )
        try:
            async with asyncio.timeout(self._timeout):
                embedding = await self._encoder.encode(question.text)
                lifetime = timedelta(seconds=team.config.cache_ttl_seconds)
                slot = Slot(team.team_id, scope, question, embedding, model, lifetime)
                return await self._search(slot, float(team.config.cache_similarity_threshold))
        except TimeoutError:
            # Usually a busy CPU, so the next request may well succeed.
            log.warning("cache_lookup_timed_out")
            return Lookup("bypass", "cache_timeout")
        except Exception:  # a broken cache must never become a failed request
            self._paused_until = time.monotonic() + PAUSE_SECONDS
            log.warning("cache_lookup_failed", exc_info=True)
            return Lookup("bypass", "cache_unavailable")

    async def _search(self, slot: Slot, threshold: float) -> Lookup:
        now = self._clock()
        distance = CacheEntry.embedding.cosine_distance(slot.embedding)
        query = (
            select(
                CacheEntry.question,
                CacheEntry.answer,
                (1 - distance).label("similarity"),
            )
            .where(
                CacheEntry.team_id == slot.team_id,
                CacheEntry.scope == slot.scope,
                CacheEntry.expires_at > now,
                # The team may have shortened the lifetime since this was stored.
                CacheEntry.created_at > now - slot.lifetime,
            )
            .order_by(distance)
            .limit(CANDIDATES)
        )
        async with self._engine.connect() as db:
            rows = (await db.execute(query)).all()
        reason, nearest = "no_match", None
        for row in rows:
            similarity = round(row.similarity, 4)  # equal texts can come out as 0.99999
            if similarity < threshold:
                break
            stored = read_question(row.question)
            differs = "wording" if isinstance(stored, str) else disagreement(slot.question, stored)
            if differs is None:
                # Nothing was generated for this reply, so it used no tokens.
                completion = Completion(row.answer, None, "stop", Usage(0, 0))
                return Lookup("hit", similarity=similarity, completion=completion)
            if nearest is None:
                reason, nearest = differs, similarity
        return Lookup("miss", reason, nearest, slot=slot)

    def keep(self, seen: Lookup, model: ModelSpec, completion: Completion) -> None:
        """Stores a complete answer in the background, if it is one the cache may repeat."""
        slot, answer = seen.slot, completion.content
        if (
            slot is None
            or model.id != slot.model.id  # a fallback's answer is not the chosen model's
            or completion.finish_reason != "stop"
            or completion.refusal
            or completion.tool_calls
            or not answer
            or not answer.strip()
            or len(answer) > MAX_ANSWER_CHARS
            or redact_text(answer) != answer
        ):
            return
        self._start(self._store(slot, answer))

    async def _store(self, slot: Slot, answer: str) -> None:
        now = self._clock()
        question = slot.question.text
        values = {
            "question": question,
            "answer": answer,
            "embedding": slot.embedding,
            "created_at": now,
            "expires_at": now + slot.lifetime,
        }
        statement = insert(CacheEntry).values(
            team_id=slot.team_id,
            scope=slot.scope,
            question_hash=hashlib.sha256(question.encode()).digest(),
            model=slot.model.id,
            **values,
        )
        # Requests that missed together each store an answer. The last one stays.
        statement = statement.on_conflict_do_update(
            index_elements=["team_id", "scope", "question_hash"], set_=values
        )
        async with self._engine.begin() as db:
            await db.execute(statement)

    def _start(self, work: Coroutine[Any, Any, None]) -> None:
        async def guarded() -> None:
            try:
                async with asyncio.timeout(self._write_timeout):
                    await work
            except Exception:
                log.warning("cache_write_failed", exc_info=True)

        task = asyncio.create_task(guarded())
        self._writes.add(task)
        task.add_done_callback(self._writes.discard)

    async def purge(self) -> None:
        """Removes expired entries, and each team's oldest ones beyond its share."""
        rank = func.row_number().over(
            partition_by=CacheEntry.team_id, order_by=CacheEntry.created_at.desc()
        )
        ranked = select(CacheEntry.id, rank.label("rank")).subquery()
        surplus = select(ranked.c.id).where(ranked.c.rank > self._max_entries)
        async with self._engine.begin() as db:
            await db.execute(
                delete(CacheEntry).where(
                    or_(CacheEntry.expires_at <= self._clock(), CacheEntry.id.in_(surplus))
                )
            )

    async def flush(self) -> None:
        """Adds what was counted in memory since the last time to the shared totals."""
        counts, self._counts = self._counts, Counter()
        if not counts:
            return
        rows = [
            {"team_id": team, "day": day, "result": result, "reason": reason, "count": count}
            # In a fixed order, so that two gateways never wait for each other's rows.
            for (team, day, result, reason), count in sorted(counts.items())
        ]
        statement = insert(CacheCount).values(rows)
        statement = statement.on_conflict_do_update(
            index_elements=["team_id", "day", "result", "reason"],
            set_={"count": CacheCount.count + statement.excluded.count},
        )
        try:
            async with asyncio.timeout(self._write_timeout), self._engine.begin() as db:
                await db.execute(statement)
        except BaseException:
            self._counts.update(counts)
            raise

    async def run_forever(self) -> None:
        next_purge = 0.0
        while True:
            try:
                await self.flush()
                if time.monotonic() >= next_purge:
                    next_purge = time.monotonic() + self._purge_seconds
                    await self.purge()
            except Exception:
                log.warning("cache_upkeep_failed", exc_info=True)
            await asyncio.sleep(FLUSH_SECONDS)

    async def drain(self) -> None:
        await asyncio.gather(*self._writes)
        try:
            await self.flush()
        except Exception:
            log.warning("cache_upkeep_failed", exc_info=True)
