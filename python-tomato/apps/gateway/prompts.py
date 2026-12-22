"""Puts a prompt from the registry in front of the caller's messages.

This happens before guardrails.py, so a filled-in prompt is redacted and checked like any other
text. Nothing here logs or stores anything.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy.exc import SQLAlchemyError

from apps.gateway.chat_request import ChatRequest, parse_messages
from apps.gateway.directory import TeamContext, TeamDirectory
from apps.gateway.errors import GatewayError
from shared.experiments import assign
from shared.prompts import PromptError
from shared.teams import TeamKind


@dataclass(frozen=True)
class Exposure:
    """This request is in an experiment, and got this variant."""

    experiment_id: uuid.UUID
    experiment: str
    variant: str
    unit: str  # a pseudonym of the team or session

    def header(self) -> str:
        return f"{self.experiment}={self.variant}"


@dataclass(frozen=True)
class PromptUsed:
    label: str  # name@version, fixed for the whole request
    fills_in_questions: bool
    exposure: Exposure | None = None


async def apply_prompt(
    chat: ChatRequest, team: TeamContext, directory: TeamDirectory
) -> tuple[ChatRequest, PromptUsed | None]:
    """The request as an ordinary one: its messages are complete and its options are gone."""
    options = chat.tomato
    plain = chat.changed(tomato=None)
    if options is None or options.prompt is None:
        return plain, None
    version, exposure = options.version, None
    try:
        # An explicit version is never overridden, and an eval run measures exactly what it asks.
        if version is None and team.team_kind is not TeamKind.EVAL_RUN:
            running = await directory.experiment(team.prompt_team_id, options.prompt)
            if running:
                chosen = assign(running.split, running.salt, team.team_id, options.session)
                version = chosen.variant.version
                exposure = Exposure(running.id, running.name, chosen.variant.name, chosen.unit)
        found = await directory.prompt(team.prompt_team_id, options.prompt, version)
    except (SQLAlchemyError, OSError):  # TimeoutError is an OSError
        raise GatewayError(
            503,
            "service_unavailable",
            "The gateway can't read this team's prompts right now. Try again shortly.",
            type_="server_error",
            headers={"Retry-After": "1"},
        ) from None
    if found is None:
        raise GatewayError(
            404,
            "prompt_not_found",
            "This team has no such prompt or version."
            if options.version
            else "This team has no such prompt, or no version of it is active.",
            param="tomato.prompt",
        )
    try:
        messages = found.content.render(options.variables)
    except PromptError as error:
        raise GatewayError(
            400, "invalid_prompt_variables", f"{error}.", param="tomato.variables"
        ) from None
    label = f"{options.prompt}@{found.number}"
    messages_before = parse_messages(messages)
    used = PromptUsed(label, found.content.fills_in_questions, exposure)
    return plain.changed(messages=[*messages_before, *chat.messages]), used
