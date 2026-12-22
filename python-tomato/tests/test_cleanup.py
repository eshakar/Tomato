"""Evaluator teams: what they spend is visible, and expired ones are retired."""

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import create_async_engine

from apps.control.cleanup import retire_expired_evaluators
from shared.keys import hash_key
from shared.models import CacheEntry
from tests.platforms import Platform


def cache_entry(team_id: uuid.UUID) -> dict[str, Any]:
    now = datetime.now(UTC)
    text = {"model": "m", "question": "q", "answer": "a", "embedding": [1.0] * 384}
    times = {"created_at": now, "expires_at": now + timedelta(hours=1)}
    return {"team_id": team_id, "scope": b"s", "question_hash": uuid.uuid4().bytes, **text, **times}


async def test_expired_evaluator_teams_are_retired_and_nothing_else(
    start_platform: Callable[..., Awaitable[Platform]],
) -> None:
    platform = await start_platform()
    expired_key = (await platform.public.post("/api/eval/team")).json()["api_key"]
    await platform.sql("UPDATE teams SET expires_at = now() - interval '1 second'")
    fresh_key = (await platform.public.post("/api/eval/team")).json()["api_key"]
    standard, _ = await platform.team()
    expired, fresh = [
        await platform.sql("SELECT team_id FROM api_keys WHERE key_hash = $1", hash_key(key))
        for key in (expired_key, fresh_key)
    ]
    engine = create_async_engine(platform.database)
    try:
        async with engine.begin() as db:
            await db.execute(insert(CacheEntry), [cache_entry(expired), cache_entry(fresh)])
        assert await retire_expired_evaluators(engine) == (1, 1, 1)
        assert await retire_expired_evaluators(engine) == (0, 0, 0), "nothing left to do"
    finally:
        await engine.dispose()

    teams = await platform.sql("SELECT count(*) FROM teams")
    assert teams == 3, "rows stay, so the ledger and traces still add up"
    for team_id, active in ((expired, False), (fresh, True)):
        assert await platform.sql("SELECT active FROM teams WHERE id = $1", team_id) is active
        cached = await platform.sql(
            "SELECT count(*) FROM cache_entries WHERE team_id = $1", team_id
        )
        assert cached == (0 if not active else 1)
    revoked = "SELECT count(*) FROM api_keys WHERE team_id = $1 AND revoked_at IS NOT NULL"
    assert (await platform.sql(revoked, expired), await platform.sql(revoked, fresh)) == (1, 0)
    actions = "SELECT array_agg(action ORDER BY id) FROM audit_log WHERE actor = 'cleanup'"
    assert await platform.sql(actions) == ["team.updated", "key.revoked", "cache.cleared"]
    assert (await platform.admin.get(f"{standard}")).json()["active"] is True


async def test_the_budgets_report_shows_the_evaluator_pool(
    start_platform: Callable[..., Awaitable[Platform]],
) -> None:
    platform = await start_platform(TOMATO_EVAL_MONTHLY_BUDGET_INR="250")
    await platform.public.post("/api/eval/team")
    await platform.public.post("/api/eval/team")
    await platform.sql(
        "UPDATE teams SET expires_at = now() - interval '1 second' WHERE id = "
        "(SELECT id FROM teams WHERE kind = 'evaluator' ORDER BY created_at LIMIT 1)"
    )
    pool = (await platform.admin.get("/api/admin/metrics/budgets")).json()["evaluators"]
    assert (pool["budget_inr"], pool["spent_inr"], pool["reserved_inr"]) == ("250", "0", "0")
    assert (pool["remaining_inr"], pool["used"]) == ("250", 0.0)
    assert (pool["active_teams"], pool["expired_teams"], pool["teams_last_hour"]) == (1, 1, 2)
