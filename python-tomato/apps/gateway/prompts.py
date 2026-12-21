"""Puts a prompt from the registry in front of the caller's messages.

This happens before guardrails.py, so a filled-in prompt is redacted and checked like any other
text. Nothing here logs or stores anything.
"""

from dataclasses import dataclass

from sqlalchemy.exc import SQLAlchemyError

from apps.gateway.chat_request import ChatRequest, parse_messages
from apps.gateway.directory import TeamContext, TeamDirectory
from apps.gateway.errors import GatewayError
from shared.prompts import PromptError


@dataclass(frozen=True)
class PromptUsed:
    label: str  # name@version, fixed for the whole request
    fills_in_questions: bool


async def apply_prompt(
    chat: ChatRequest, team: TeamContext, directory: TeamDirectory
) -> tuple[ChatRequest, PromptUsed | None]:
    """The request as an ordinary one: its messages are complete and its options are gone."""
    options = chat.tomato
    plain = chat.changed(tomato=None)
    if options is None or options.prompt is None:
        return plain, None
    try:
        found = await directory.prompt(team.prompt_team_id, options.prompt, options.version)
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
    used = PromptUsed(label, found.content.fills_in_questions)
    return plain.changed(messages=[*messages_before, *chat.messages]), used
