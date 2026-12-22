"""Retires evaluator teams that have expired:

    python -m apps.control.cleanup

An expired evaluator team can no longer call the gateway. This also deactivates it, revokes its
keys and deletes its cached answers, each with an audit entry under the actor "cleanup", so the
admin lists stay short and nothing of the team's data lingers in the cache. The team's row, its
ledger entries and its traces stay, because spending and history must still add up. Running it
again changes nothing.
"""

import asyncio
import sys
from datetime import UTC, datetime
from typing import NamedTuple

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from apps.control import teams
from shared.config import DatabaseSettings
from shared.models import ApiKey, CacheEntry, Team
from shared.teams import TeamConfigPatch, TeamKind

ACTOR = "cleanup"
BATCH = 500


class Retired(NamedTuple):
    teams: int
    keys: int
    cached_answers: int


async def retire_expired_evaluators(engine: AsyncEngine) -> Retired:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    totals = [0, 0, 0]
    async with sessions() as session:
        expired = list(
            await session.scalars(
                select(Team.id)
                .where(
                    Team.kind == TeamKind.EVALUATOR.value,
                    Team.active.is_(True),
                    Team.expires_at <= now,
                )
                .order_by(Team.created_at)
                .limit(BATCH)
            )
        )
    for team_id in expired:
        # One transaction per team, so a failure part-way leaves each team whole.
        async with sessions.begin() as session:
            await teams.update_team(
                session,
                team_id,
                actor=ACTOR,
                expected_version=None,
                config=TeamConfigPatch(),
                name=None,
                active=False,
            )
            live = await session.scalars(
                select(ApiKey.id).where(
                    ApiKey.team_id == team_id,
                    (ApiKey.revoked_at.is_(None)) | (ApiKey.revoked_at > now),
                )
            )
            for key_id in list(live):
                await teams.revoke_key(session, team_id, key_id, actor=ACTOR)
                totals[1] += 1
            removed = len(
                (
                    await session.scalars(
                        delete(CacheEntry)
                        .where(CacheEntry.team_id == team_id)
                        .returning(CacheEntry.id)
                    )
                ).all()
            )
            teams.record(session, ACTOR, "cache.cleared", team_id, removed=removed)
            totals[0] += 1
            totals[2] += removed
    return Retired(*totals)


async def run() -> Retired:
    url = DatabaseSettings().database_url.get_secret_value()
    engine = create_async_engine(url, hide_parameters=True)
    try:
        return await retire_expired_evaluators(engine)
    finally:
        await engine.dispose()


def main() -> int:
    retired = asyncio.run(run())
    print(
        f"Retired {retired.teams} expired evaluator teams: {retired.keys} keys revoked, "
        f"{retired.cached_answers} cached answers deleted."
    )
    if retired.teams == BATCH:
        print("There may be more. Run it again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
