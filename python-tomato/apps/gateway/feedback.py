"""POST /v1/tomato/feedback: the caller says whether one request in an experiment went well.

Only a request of the caller's own team that an experiment assigned can be reported on, so a key
cannot fill the table with made-up IDs or touch another team's results. A report is an outcome and
an optional score, never text. A later report on the same request replaces the earlier one.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.gateway.errors import GatewayError
from shared.models import RequestFeedback, RequestTrace

WINDOW = timedelta(days=30)
RequestId = Annotated[str, Field(pattern=r"^req_[0-9a-f]{32}$")]


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: RequestId = Field(description="The X-Request-ID of a chat request")
    outcome: Literal["success", "failure"]
    score: float | None = Field(default=None, ge=0, le=1, description="Optional, from 0 to 1")


class FeedbackRecorded(BaseModel):
    request_id: str
    experiment_id: uuid.UUID
    variant: str
    outcome: str
    score: float | None


class FeedbackStore:
    def __init__(self, engine: AsyncEngine, timeout_seconds: float) -> None:
        self._engine = engine
        self._timeout = timeout_seconds

    async def record(self, team_id: uuid.UUID, body: FeedbackRequest) -> FeedbackRecorded:
        since = datetime.now(UTC) - WINDOW
        find = select(RequestTrace.experiment_id, RequestTrace.variant).where(
            RequestTrace.request_id == body.request_id,
            RequestTrace.team_id == team_id,
            RequestTrace.experiment_id.is_not(None),
            RequestTrace.variant.is_not(None),
            RequestTrace.started_at >= since,
        )
        try:
            async with asyncio.timeout(self._timeout), self._engine.begin() as connection:
                found = (await connection.execute(find)).one_or_none()
                if found is None:
                    raise GatewayError(
                        404,
                        "request_not_found",
                        "No request of this team in an experiment has this ID in the last 30 "
                        "days. A request's record can take a few seconds to arrive.",
                        param="request_id",
                    )
                values = {
                    "request_id": body.request_id,
                    "team_id": team_id,
                    "experiment_id": found.experiment_id,
                    "variant": found.variant,
                    "outcome": body.outcome,
                    "score": body.score,
                }
                await connection.execute(
                    insert(RequestFeedback)
                    .values(values)
                    .on_conflict_do_update(
                        index_elements=[RequestFeedback.request_id],
                        set_={
                            "outcome": body.outcome,
                            "score": body.score,
                            "updated_at": func.now(),
                        },
                    )
                )
        except (SQLAlchemyError, OSError):  # TimeoutError is an OSError
            raise GatewayError(
                503,
                "service_unavailable",
                "The gateway can't record feedback right now. Try again shortly.",
                type_="server_error",
                headers={"Retry-After": "1"},
            ) from None
        return FeedbackRecorded(
            request_id=body.request_id,
            experiment_id=found.experiment_id,
            variant=found.variant,
            outcome=body.outcome,
            score=body.score,
        )
