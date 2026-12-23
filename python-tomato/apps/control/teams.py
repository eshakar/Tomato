"""Team, key and audit operations. Every function runs inside the caller's transaction.

Anything that touches a key takes the team id too and filters on both, so an id from another
team behaves exactly like one that does not exist.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic_core import to_jsonable_python
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.keys import NewKey, generate_key
from shared.models import ApiKey, AuditEntry, Team, TeamLimits
from shared.teams import TeamConfig, TeamConfigPatch, TeamKind

LIMITS = ("rpm", "monthly_token_cap", "monthly_budget_inr")


class NotFoundError(Exception):
    pass


class ConflictError(Exception):
    pass


def record(
    session: AsyncSession, actor: str, action: str, team_id: uuid.UUID, **detail: Any
) -> None:
    session.add(AuditEntry(actor=actor, action=action, team_id=team_id, detail=detail))


async def create_team(
    session: AsyncSession,
    *,
    actor: str,
    name: str,
    config: TeamConfig,
    kind: TeamKind = TeamKind.STANDARD,
    expires_at: datetime | None = None,
) -> Team:
    team = Team(name=name, kind=kind.value, expires_at=expires_at, **config.model_dump())
    session.add(team)
    await session.flush()
    record(
        session,
        actor,
        "team.created",
        team.id,
        name=name,
        kind=kind.value,
        config=config.model_dump(mode="json"),
    )
    return team


async def get_team(session: AsyncSession, team_id: uuid.UUID, *, lock: bool = False) -> Team:
    team = await session.get(Team, team_id, with_for_update=lock)
    if team is None:
        raise NotFoundError("Team not found")
    return team


async def update_team(
    session: AsyncSession,
    team_id: uuid.UUID,
    *,
    actor: str,
    expected_version: int | None,
    config: TeamConfigPatch,
    name: str | None,
    active: bool | None,
    by_admin: bool = True,
) -> Team:
    """`by_admin`: a limit set here also becomes the most a client may set it to."""
    team = await get_team(session, team_id, lock=True)
    if expected_version is not None and expected_version != team.config_version:
        raise ConflictError(f"The team is at version {team.config_version}, reload and try again")
    before = TeamConfig.model_validate(team)
    after = TeamConfig.model_validate(before.model_dump() | config.model_dump(exclude_unset=True))
    old = before.model_dump() | {"name": team.name, "active": team.active}
    new = after.model_dump() | {
        "name": team.name if name is None else name,
        "active": team.active if active is None else active,
    }
    changed = [field for field in old if old[field] != new[field]]
    if not changed:
        return team
    for field in changed:
        setattr(team, field, new[field])
    if by_admin and (limits := await session.get(TeamLimits, team_id, with_for_update=True)):
        for field in set(changed) & set(LIMITS):
            setattr(limits, field, new[field])
    team.config_version += 1
    changes = {field: [to_jsonable_python(v[field]) for v in (old, new)] for field in changed}
    record(session, actor, "team.updated", team.id, version=team.config_version, changes=changes)
    await session.flush()
    return team


async def admin_limits(session: AsyncSession, team: Team) -> TeamLimits:
    """The administrator's limits, kept apart the first time a client changes its own."""
    limits = await session.get(TeamLimits, team.id, with_for_update=True)
    if limits is None:
        limits = TeamLimits(team_id=team.id, **{field: getattr(team, field) for field in LIMITS})
        session.add(limits)
        await session.flush()
    return limits


async def issue_key(
    session: AsyncSession, team_id: uuid.UUID, *, actor: str, replaces: uuid.UUID | None = None
) -> tuple[ApiKey, NewKey]:
    new = generate_key()
    key = ApiKey(team_id=team_id, prefix=new.prefix, key_hash=new.key_hash)
    session.add(key)
    await session.flush()
    detail = {"replaces": str(replaces)} if replaces else {}
    record(session, actor, "key.issued", team_id, key_id=str(key.id), prefix=key.prefix, **detail)
    return key, new


async def _get_key(session: AsyncSession, team_id: uuid.UUID, key_id: uuid.UUID) -> ApiKey:
    key = await session.scalar(
        select(ApiKey).where(ApiKey.id == key_id, ApiKey.team_id == team_id).with_for_update()
    )
    if key is None:
        raise NotFoundError("Key not found")
    return key


async def revoke_key(
    session: AsyncSession, team_id: uuid.UUID, key_id: uuid.UUID, *, actor: str
) -> ApiKey:
    """Takes effect now, and cuts short any rotation overlap. Repeating it changes nothing."""
    key = await _get_key(session, team_id, key_id)
    now = datetime.now(UTC)
    if key.revoked_at is None or key.revoked_at > now:
        key.revoked_at = now
        record(session, actor, "key.revoked", team_id, key_id=str(key.id), prefix=key.prefix)
        await session.flush()
    return key


async def rotate_key(
    session: AsyncSession, team_id: uuid.UUID, key_id: uuid.UUID, *, actor: str, overlap: timedelta
) -> tuple[ApiKey, NewKey]:
    old = await _get_key(session, team_id, key_id)
    if old.revoked_at is not None:
        raise ConflictError("This key is already revoked or being replaced")
    old.revoked_at = datetime.now(UTC) + overlap
    return await issue_key(session, team_id, actor=actor, replaces=old.id)
