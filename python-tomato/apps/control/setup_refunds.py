"""One-shot job: gives the refund agent its team, key and prompt, then exits.

The key is made outside (scripts/init-env.ps1 or the native runner), so the agent can have it
before the platform first starts. Only its hash is stored. Running this again changes nothing, and
never revives a key that was revoked or replaces a prompt that was edited.
"""

import asyncio
import json
import logging
from decimal import Decimal
from pathlib import Path

from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.control import prompts, teams
from apps.control.teams import NotFoundError
from shared.config import DatabaseSettings, RefundKey
from shared.keys import VISIBLE_LENGTH, hash_key
from shared.logs import configure_logging
from shared.models import ApiKey, Team
from shared.refunds import PROMPT_NAME, TEAM_NAME
from shared.teams import TeamConfig, TeamKind

log = logging.getLogger(__name__)
ACTOR = "setup"
PROMPT_FILE = Path(__file__).with_name("examples") / "refund_agent.json"


class SetupSettings(DatabaseSettings):
    refund_api_key: RefundKey


async def set_up(session: AsyncSession, secret: SecretStr) -> None:
    # Held until the commit, so two of these cannot both create the team.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('tomato-setup-refunds'))"))
    raw = secret.get_secret_value()
    key = await session.scalar(select(ApiKey).where(ApiKey.key_hash == hash_key(raw)))
    if key is None:
        team = await session.scalar(
            select(Team)
            .where(Team.name == TEAM_NAME, Team.kind == TeamKind.STANDARD.value)
            .order_by(Team.created_at)
            .limit(1)
        )
        if team is None:
            # No cache: every answer depends on an order.
            config = TeamConfig(cache_enabled=False, monthly_budget_inr=Decimal(200))
            team = await teams.create_team(session, actor=ACTOR, name=TEAM_NAME, config=config)
        key = ApiKey(team_id=team.id, prefix=raw[:VISIBLE_LENGTH], key_hash=hash_key(raw))
        session.add(key)
        await session.flush()
        teams.record(session, ACTOR, "key.issued", team.id, key_id=str(key.id), prefix=key.prefix)
    try:
        await prompts.get_prompt(session, key.team_id, PROMPT_NAME, lock=True)
    except NotFoundError:
        example = json.loads(PROMPT_FILE.read_text(encoding="utf-8"))
        new = prompts.PromptCreate.model_validate(example["prompt"])
        prompt = await prompts.create_prompt(session, key.team_id, new, actor=ACTOR)
        version = prompts.VersionCreate.model_validate(example["version"])
        await prompts.add_version(session, prompt, version, actor=ACTOR)
        await prompts.promote(session, prompt, 1, None, actor=ACTOR)


async def main() -> None:
    settings = SetupSettings()
    configure_logging("setup-refunds", "INFO")
    engine = create_async_engine(settings.database_url.get_secret_value(), hide_parameters=True)
    try:
        async with async_sessionmaker(engine).begin() as session:
            await set_up(session, settings.refund_api_key)
    finally:
        await engine.dispose()
    log.info("refund_agent_set_up")


if __name__ == "__main__":
    asyncio.run(main())
