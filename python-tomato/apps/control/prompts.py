"""The prompt registry: immutable versions, and a pointer to the active one.

Promotion moves the pointer in one short transaction, and a trigger tells every gateway. Requests
already in progress keep the version they started with.
"""

import difflib
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.control import teams
from apps.control.sessions import actor
from apps.control.teams import ConflictError, NotFoundError
from shared.dependencies import Dependencies
from shared.models import Prompt, PromptRelease, PromptVersion
from shared.prompts import PromptContent, PromptError, PromptName, Variable
from shared.redaction import Redactor, redact_text
from shared.service import get_dependencies

Deps = Annotated[Dependencies, Depends(get_dependencies)]
Name = Annotated[str, Path(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
Number = Annotated[int, Path(ge=1, le=2**31 - 1)]
After = Annotated[str, Query(pattern=r"^[a-z0-9-]{0,63}$")]
Limit = Annotated[int, Query(ge=1, le=200)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PromptCreate(Strict):
    name: PromptName
    description: str = Field(default="", max_length=1000)


class VersionCreate(PromptContent):
    note: str = Field(default="", max_length=1000, description="What changed, for other people")


class PreviewRequest(Strict):
    values: dict[str, Any] = {}


class DraftPreviewRequest(PreviewRequest):
    content: PromptContent


class Preview(BaseModel):
    """What a model would receive, after personal details have been replaced."""

    messages: list[dict[str, str]]
    redactions: dict[str, int]


class PromotionRequest(Strict):
    version: int = Field(ge=1, le=2**31 - 1)
    # Required, so nobody can undo a colleague's promotion without having seen it.
    expected_active: int | None = Field(description="The active version you saw. null: none")


class RollbackRequest(Strict):
    expected_active: int = Field(description="The active version you want to leave")


class PromptView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    team_id: uuid.UUID
    name: str
    description: str
    active_version: int | None
    created_at: datetime


class VersionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    number: int
    messages: list[dict[str, str]]
    variables: dict[str, Variable]
    note: str
    created_at: datetime


class PromptDetail(PromptView):
    versions: list[VersionView] = Field(description="Newest first, at most 200")


class ReleaseView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    at: datetime
    actor: str
    action: Literal["promoted", "rolled_back"]
    version: int
    previous: int | None


class DiffView(BaseModel):
    before: int
    after: int
    lines: list[str] = Field(description="Unified diff. Lines start with a space, +, - or @@")
    variables_added: list[str]
    variables_removed: list[str]
    variables_changed: list[str]


async def get_prompt(
    session: AsyncSession, team_id: uuid.UUID, name: str, *, lock: bool = False
) -> Prompt:
    await teams.get_team(session, team_id)
    query = select(Prompt).where(Prompt.team_id == team_id, Prompt.name == name)
    prompt = await session.scalar(query.with_for_update() if lock else query)
    if prompt is None:
        raise NotFoundError("Prompt not found")
    return prompt


async def get_version(session: AsyncSession, prompt: Prompt, number: int) -> PromptVersion:
    version = await session.get(PromptVersion, (prompt.id, number))
    if version is None:
        raise NotFoundError(f"This prompt has no version {number}")
    return version


def content_of(version: PromptVersion) -> PromptContent:
    return PromptContent.model_validate(
        {"messages": version.messages, "variables": version.variables}
    )


def strings_in(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [text for item in value.values() for text in strings_in(item)]
    if isinstance(value, list):
        return [text for item in value for text in strings_in(item)]
    return [value] if isinstance(value, str) else []


def refuse_unusable(*texts: str) -> None:
    """The gateway replaces personal details, so a model would never see them. PostgreSQL cannot
    store a null character."""
    if any("\0" in text for text in texts):
        raise HTTPException(422, "This text contains a null character")
    if any(redact_text(text) != text for text in texts):
        raise HTTPException(
            422, "This text contains an email, phone, Aadhaar or PAN number. Use invented words"
        )


async def create_prompt(
    session: AsyncSession, team_id: uuid.UUID, body: PromptCreate, *, actor: str
) -> Prompt:
    await teams.get_team(session, team_id, lock=True)  # so two equal names cannot race
    existing = select(Prompt.id).where(Prompt.team_id == team_id, Prompt.name == body.name)
    if await session.scalar(existing):
        raise ConflictError("This team already has a prompt with that name")
    refuse_unusable(body.description)
    prompt = Prompt(team_id=team_id, name=body.name, description=body.description)
    session.add(prompt)
    await session.flush()
    teams.record(session, actor, "prompt.created", team_id, prompt=body.name)
    return prompt


async def last_number(session: AsyncSession, prompt: Prompt) -> int:
    query = select(func.max(PromptVersion.number)).where(PromptVersion.prompt_id == prompt.id)
    return await session.scalar(query) or 0


async def add_version(
    session: AsyncSession, prompt: Prompt, body: VersionCreate, *, actor: str
) -> PromptVersion:
    """`prompt` must be locked, so that two new versions cannot take the same number."""
    values = body.model_dump(mode="json", include={"messages", "variables"}, exclude_none=True)
    refuse_unusable(body.note, *strings_in(values))
    number = await last_number(session, prompt) + 1
    version = PromptVersion(prompt_id=prompt.id, number=number, note=body.note, **values)
    session.add(version)
    await session.flush()
    teams.record(
        session,
        actor,
        "prompt.version_created",
        prompt.team_id,
        prompt=prompt.name,
        version=version.number,
    )
    return version


async def _release(
    session: AsyncSession, prompt: Prompt, version: int, action: str, actor: str
) -> None:
    previous, prompt.active_version = prompt.active_version, version
    session.add(
        PromptRelease(
            prompt_id=prompt.id, actor=actor, action=action, version=version, previous=previous
        )
    )
    teams.record(
        session,
        actor,
        f"prompt.{action}",
        prompt.team_id,
        prompt=prompt.name,
        version=version,
        previous=previous,
    )
    await session.flush()


def _check_expected(prompt: Prompt, expected: int | None) -> None:
    if prompt.active_version != expected:
        now = "none" if prompt.active_version is None else f"version {prompt.active_version}"
        raise ConflictError(f"The active version is now {now}. Reload and try again")


async def promote(
    session: AsyncSession, prompt: Prompt, number: int, expected: int | None, *, actor: str
) -> None:
    """`prompt` must be locked: the second of two simultaneous promotions sees the first."""
    _check_expected(prompt, expected)
    await get_version(session, prompt, number)
    if prompt.active_version != number:
        await _release(session, prompt, number, "promoted", actor)


async def roll_back(session: AsyncSession, prompt: Prompt, expected: int, *, actor: str) -> None:
    """Undoes the latest promotion that has not been undone yet. Repeating it goes further back,
    instead of switching between the same two versions."""
    _check_expected(prompt, expected)
    releases = await session.scalars(
        select(PromptRelease)
        .where(PromptRelease.prompt_id == prompt.id)
        .order_by(PromptRelease.id.desc())
    )
    undone = 0
    for release in releases:
        if release.action == "rolled_back":
            undone += 1
        elif undone:
            undone -= 1
        elif release.previous is None:
            break
        else:
            await _release(session, prompt, release.previous, "rolled_back", actor)
            return
    raise ConflictError("No version was active before this one")


def _preview(content: PromptContent, values: dict[str, Any]) -> Preview:
    try:
        messages = content.render(values)
    except PromptError as error:
        raise HTTPException(422, str(error)) from None
    redactor = Redactor()
    shown = [message | {"content": redactor.text(message["content"])} for message in messages]
    return Preview(messages=shown, redactions=dict(redactor.counts))


def _as_lines(content: PromptContent) -> list[str]:
    lines = []
    for message in content.messages:
        lines += [f"[{message.role}]", *message.content.splitlines(), ""]
    return lines


def compare(before: PromptVersion, after: PromptVersion) -> DiffView:
    old, new = content_of(before), content_of(after)
    lines = list(difflib.unified_diff(_as_lines(old), _as_lines(new), lineterm="", n=3))
    both = old.variables.keys() & new.variables.keys()
    return DiffView(
        before=before.number,
        after=after.number,
        lines=lines[2:],  # without the two file names
        variables_added=sorted(new.variables.keys() - old.variables.keys()),
        variables_removed=sorted(old.variables.keys() - new.variables.keys()),
        variables_changed=sorted(n for n in both if old.variables[n] != new.variables[n]),
    )


def create_prompts_router() -> APIRouter:
    router = APIRouter(prefix="/teams/{team_id}/prompts")

    @router.get("")
    async def list_prompts(
        team_id: uuid.UUID, deps: Deps, limit: Limit = 50, after: After = ""
    ) -> list[PromptView]:
        """By name. For the next page, pass the last name as `after`."""
        async with deps.sessions() as session:
            await teams.get_team(session, team_id)
            rows = await session.scalars(
                select(Prompt)
                .where(Prompt.team_id == team_id, Prompt.name > after)
                .order_by(Prompt.name)
                .limit(limit)
            )
            return [PromptView.model_validate(row) for row in rows]

    @router.post("", status_code=201)
    async def create(team_id: uuid.UUID, body: PromptCreate, deps: Deps) -> PromptView:
        async with deps.sessions.begin() as session:
            prompt = await create_prompt(session, team_id, body, actor=actor())
            await session.refresh(prompt)
            return PromptView.model_validate(prompt)

    @router.post("/preview")
    async def preview_draft(team_id: uuid.UUID, body: DraftPreviewRequest, deps: Deps) -> Preview:
        """For text that has not been saved. Nothing is stored."""
        async with deps.sessions() as session:
            await teams.get_team(session, team_id)
        return _preview(body.content, body.values)

    @router.get("/{name}")
    async def show(team_id: uuid.UUID, name: Name, deps: Deps) -> PromptDetail:
        async with deps.sessions() as session:
            prompt = await get_prompt(session, team_id, name)
            rows = await session.scalars(
                select(PromptVersion)
                .where(PromptVersion.prompt_id == prompt.id)
                .order_by(PromptVersion.number.desc())
                .limit(200)
            )
            versions = [VersionView.model_validate(row) for row in rows]
            view = PromptView.model_validate(prompt)
            return PromptDetail(**view.model_dump(), versions=versions)

    @router.post("/{name}/versions", status_code=201)
    async def create_version(
        team_id: uuid.UUID, name: Name, body: VersionCreate, deps: Deps
    ) -> VersionView:
        """Saved, but not used until it is promoted."""
        async with deps.sessions.begin() as session:
            prompt = await get_prompt(session, team_id, name, lock=True)
            version = await add_version(session, prompt, body, actor=actor())
            await session.refresh(version)
            return VersionView.model_validate(version)

    @router.post("/{name}/versions/{number}/preview")
    async def preview(
        team_id: uuid.UUID, name: Name, number: Number, body: PreviewRequest, deps: Deps
    ) -> Preview:
        async with deps.sessions() as session:
            prompt = await get_prompt(session, team_id, name)
            return _preview(content_of(await get_version(session, prompt, number)), body.values)

    @router.get("/{name}/diff")
    async def diff(
        team_id: uuid.UUID,
        name: Name,
        before: Annotated[int, Query(ge=1, le=2**31 - 1)],
        after: Annotated[int, Query(ge=1, le=2**31 - 1)],
        deps: Deps,
    ) -> DiffView:
        async with deps.sessions() as session:
            prompt = await get_prompt(session, team_id, name)
            old = await get_version(session, prompt, before)
            return compare(old, await get_version(session, prompt, after))

    @router.post("/{name}/promote")
    async def promote_version(
        team_id: uuid.UUID, name: Name, body: PromotionRequest, deps: Deps
    ) -> PromptView:
        async with deps.sessions.begin() as session:
            prompt = await get_prompt(session, team_id, name, lock=True)
            await promote(session, prompt, body.version, body.expected_active, actor=actor())
            return PromptView.model_validate(prompt)

    @router.post("/{name}/rollback")
    async def roll_back_version(
        team_id: uuid.UUID, name: Name, body: RollbackRequest, deps: Deps
    ) -> PromptView:
        async with deps.sessions.begin() as session:
            prompt = await get_prompt(session, team_id, name, lock=True)
            await roll_back(session, prompt, body.expected_active, actor=actor())
            return PromptView.model_validate(prompt)

    @router.get("/{name}/releases")
    async def list_releases(
        team_id: uuid.UUID, name: Name, deps: Deps, before_id: int | None = None, limit: Limit = 50
    ) -> list[ReleaseView]:
        async with deps.sessions() as session:
            prompt = await get_prompt(session, team_id, name)
            query = select(PromptRelease).where(PromptRelease.prompt_id == prompt.id)
            if before_id is not None:
                query = query.where(PromptRelease.id < before_id)
            rows = await session.scalars(query.order_by(PromptRelease.id.desc()).limit(limit))
            return [ReleaseView.model_validate(row) for row in rows]

    return router
