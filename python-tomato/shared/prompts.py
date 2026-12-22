"""Prompt templates: what they may contain, and how values are put into them.

A template can only say `{{name}}`. There are no expressions, conditions or attributes, so saving
or filling in a prompt can never run code. Values are inserted in one pass and never read as
templates themselves.
"""

import json
import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Any, Literal, Self, TypedDict

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from shared.experiments import Session

MAX_TEXT = 50_000
MAX_VALUE = 20_000
MAX_FILLED = 1_000_000  # one long value can appear in many places
_PLACEHOLDER = re.compile(r"\{\{[ ]*([a-z][a-z0-9_]{0,62})[ ]*\}\}")

PromptName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
VariableName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
Value = str | int | FiniteFloat | bool


class PromptError(Exception):
    """Safe to show: it names variables, never their values."""


class VariableType(StrEnum):
    STRING = "string"
    INTEGER = "integer"
    NUMBER = "number"
    BOOLEAN = "boolean"


class Variable(BaseModel):
    """Required, unless it has a default."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: VariableType = VariableType.STRING
    description: str = Field(default="", max_length=500)
    default: Value | None = None
    choices: list[str] | None = Field(default=None, min_length=1, max_length=100)
    max_length: int = Field(default=MAX_VALUE, ge=1, le=MAX_VALUE)

    @model_validator(mode="after")
    def _is_consistent(self) -> Self:
        if self.choices and self.type is not VariableType.STRING:
            raise ValueError("only a string variable can have choices")
        if self.default is not None and (problem := self.problem(self.default)):
            raise ValueError(f"the default {problem}")
        return self

    def problem(self, value: Any) -> str | None:
        """Types must match exactly. Guessing that "7" means 7 would hide mistakes."""
        if self.type is VariableType.STRING:
            if not isinstance(value, str):
                return "must be a string"
            if any("\ud800" <= character <= "\udfff" for character in value):
                return "has characters that are not valid text"
            if len(value) > self.max_length:
                return f"must have at most {self.max_length} characters"
            if self.choices and value not in self.choices:
                return f"must be one of: {', '.join(self.choices)}"
        elif self.type is VariableType.BOOLEAN:
            if not isinstance(value, bool):
                return "must be true or false"
        elif isinstance(value, bool) or not isinstance(value, int | float):
            return f"must be a{'n' * (self.type is VariableType.INTEGER)} {self.type.value}"
        elif self.type is VariableType.INTEGER and not isinstance(value, int):
            return "must be an integer"
        elif not abs(value) <= 1e15:  # also true for NaN
            return "is out of range"
        return None


class PromptMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Literal["system", "developer", "user", "assistant"]
    content: str = Field(min_length=1, max_length=MAX_TEXT)


class PromptContent(BaseModel):
    """Everything in one version of a prompt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    messages: list[PromptMessage] = Field(min_length=1, max_length=20)
    variables: dict[VariableName, Variable] = Field(default={}, max_length=50)

    @model_validator(mode="after")
    def _placeholders_match_variables(self) -> Self:
        used: set[str] = set()
        for message in self.messages:
            used |= set(_PLACEHOLDER.findall(message.content))
            if "{{" in _PLACEHOLDER.sub("", message.content):
                raise ValueError("a placeholder must look like {{variable_name}}, nothing else")
        if unknown := used - self.variables.keys():
            raise ValueError(f"these placeholders have no variable: {', '.join(sorted(unknown))}")
        if unused := self.variables.keys() - used:
            raise ValueError(f"these variables are never used: {', '.join(sorted(unused))}")
        return self

    @property
    def fills_in_questions(self) -> bool:
        """Whether the prompt writes the user's side of the conversation as well."""
        return any(message.role not in ("system", "developer") for message in self.messages)

    def render(self, values: Mapping[str, Any]) -> list[dict[str, str]]:
        """Raises PromptError unless every value is there and has the right type."""
        if values.keys() - self.variables.keys():
            known = ", ".join(self.variables) or "none"
            raise PromptError(f"variables has a name this prompt does not use. It uses: {known}")
        given = {k: v for k, v in values.items() if v is not None}
        needed = [k for k, v in self.variables.items() if v.default is None and k not in given]
        if needed:
            raise PromptError(f"variables is missing: {', '.join(needed)}")
        texts = {}
        for name, variable in self.variables.items():
            value = given.get(name, variable.default)
            if problem := variable.problem(value):
                raise PromptError(f"variables.{name} {problem}")
            texts[name] = value if isinstance(value, str) else json.dumps(value)
        size = sum(
            len(texts[name]) for m in self.messages for name in _PLACEHOLDER.findall(m.content)
        )
        if size > MAX_FILLED:
            raise PromptError(f"variables fill in more than {MAX_FILLED:,} characters")
        return [
            {
                "role": message.role,
                "content": _PLACEHOLDER.sub(lambda found: texts[found[1]], message.content),
            }
            for message in self.messages
        ]


class TomatoOptions(BaseModel):
    """The optional `tomato` field of a chat request. Without it, nothing here applies."""

    model_config = ConfigDict(extra="forbid")

    prompt: PromptName | None = None
    # Without a version, the active one is used.
    version: int | None = Field(default=None, ge=1, le=2**31 - 1)
    variables: dict[str, Any] = {}
    # Only the requested model may answer. Without this, another may step in.
    strict_model: bool = False
    # An opaque ID of the end user's session, for experiments: the same session always gets the
    # same variant. Not stored. Without it, the whole team is one unit.
    session: Session | None = None

    @model_validator(mode="after")
    def _belongs_to_a_prompt(self) -> Self:
        if self.prompt is None and (
            self.version is not None or self.variables or self.session is not None
        ):
            raise ValueError("version, variables and session need a prompt")
        return self


class ExtraBody(TypedDict):
    extra_body: dict[str, Any]


def use_prompt(
    name: str,
    variables: Mapping[str, Value] | None = None,
    *,
    version: int | None = None,
    strict_model: bool = False,
    session: str | None = None,
) -> ExtraBody:
    """Arguments that make an ordinary OpenAI SDK call use a prompt from the registry:

        client.chat.completions.create(
            model="auto", messages=[], **use_prompt("refund-classifier", {"message": text})
        )

    `messages` are added after the prompt's own. The response header X-Tomato-Prompt says which
    version was used, and X-Tomato-Experiment which variant, if an experiment chose it.
    """
    options = TomatoOptions(
        prompt=name,
        version=version,
        variables=dict(variables or {}),
        strict_model=strict_model,
        session=session,
    )
    return {"extra_body": {"tomato": options.model_dump(exclude_defaults=True)}}
