"""/api/refunds/*: conversations with the refund agent, for one signed-in customer at a time."""

import contextlib
import uuid
from collections.abc import AsyncIterator
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

import httpx2
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.responses import JSONResponse

from apps.refund_agent.agent import RefundAgent, turn_lease
from apps.refund_agent.store import RefundError, RefundStore
from shared.config import RefundSettings
from shared.contracts import ServiceName
from shared.dependencies import Dependencies
from shared.models import Refund, RefundConversation, RefundCustomer, RefundProposal, RefundStep
from shared.redaction import redact_text
from shared.service import create_service

Text = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2000, pattern=r"^[^\x00]+$"),
]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewMessage(Strict):
    text: Text


class Confirmation(Strict):
    amount_inr: Decimal = Field(description="The amount the customer saw. Anything else is refused")


class OrderView(BaseModel):
    id: str
    item: str
    price_inr: Decimal
    status: str
    delivered_on: date | None
    final_sale: bool
    refunded: bool


class MessageView(BaseModel):
    role: Literal["user", "assistant"]
    text: str


class ProposalView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    order_id: str
    amount_inr: Decimal
    reason: str
    expires_at: datetime


class StepView(BaseModel):
    """`request_id` finds the matching trace. Order text and tool arguments are left out."""

    model_config = ConfigDict(from_attributes=True)

    at: datetime
    turn: int
    step: int
    kind: Literal["model", "tool", "customer"]
    name: str
    outcome: str
    order_id: str | None
    request_id: str | None
    prompt_version: str | None
    duration_ms: int


class ConversationView(BaseModel):
    id: uuid.UUID = Field(description="Also the agent run id in the gateway's traces")
    messages: list[MessageView]
    proposal: ProposalView | None = Field(description="Waiting for the customer to confirm")
    person_asked: bool
    timeline: list[StepView]


class RefundView(BaseModel):
    refund_id: uuid.UUID
    order_id: str
    amount_inr: Decimal
    created_at: datetime
    already_confirmed: bool = Field(description="true: an earlier confirmation made this refund")
    mock: Literal[True] = Field(default=True, description="No money moves")


def _conversation_view(
    conversation: RefundConversation,
    proposal: RefundProposal | None,
    person_asked: bool,
    steps: list[RefundStep],
) -> ConversationView:
    return ConversationView(
        id=conversation.id,
        messages=[
            MessageView(role=message["role"], text=message["content"])
            for message in conversation.messages
            if message["role"] in ("user", "assistant") and message.get("content")
        ],
        proposal=ProposalView.model_validate(proposal) if proposal else None,
        person_asked=person_asked,
        timeline=[StepView.model_validate(step) for step in steps],
    )


def _refund_view(refund: Refund, *, repeated: bool) -> RefundView:
    return RefundView(
        refund_id=refund.id,
        order_id=refund.order_id,
        amount_inr=refund.amount_inr,
        created_at=refund.created_at,
        already_confirmed=repeated,
    )


def _store(request: Request) -> RefundStore:
    store: RefundStore = request.app.state.store
    return store


Store = Annotated[RefundStore, Depends(_store)]
_bearer = HTTPBearer(auto_error=False)


async def _customer(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    store: Store,
    response: Response,
) -> RefundCustomer:
    response.headers["Cache-Control"] = "no-store"
    customer = await store.customer(credentials.credentials) if credentials else None
    if customer is None:
        raise HTTPException(
            401, "A valid customer token is required", headers={"WWW-Authenticate": "Bearer"}
        )
    return customer


Customer = Annotated[RefundCustomer, Depends(_customer)]


def create_refunds_router(settings: RefundSettings) -> APIRouter:
    router = APIRouter(prefix="/api/refunds")

    @router.get("/orders")
    async def list_orders(customer: Customer, store: Store) -> list[OrderView]:
        return [
            OrderView(
                id=order.id,
                item=order.item,
                price_inr=order.price_inr,
                status=order.status,
                delivered_on=order.delivered_on,
                final_sale=order.final_sale,
                refunded=refunded,
            )
            for order, refunded in await store.orders(customer.id)
        ]

    @router.post("/conversations", status_code=201)
    async def start(customer: Customer, store: Store) -> ConversationView:
        made = await store.start_conversation(customer.id, settings.refund_max_conversations)
        return _conversation_view(made, None, False, [])

    @router.get("/conversations/{conversation_id}")
    async def show(
        conversation_id: uuid.UUID, customer: Customer, store: Store
    ) -> ConversationView:
        return _conversation_view(*await store.read(customer.id, conversation_id))

    @router.post("/conversations/{conversation_id}/messages")
    async def send(
        conversation_id: uuid.UUID,
        body: NewMessage,
        customer: Customer,
        store: Store,
        request: Request,
    ) -> ConversationView:
        """Answers when the whole turn is done. Typing "yes" here never confirms a refund."""
        agent: RefundAgent = request.app.state.agent
        turn = await store.begin_turn(
            customer.id,
            conversation_id,
            most_turns=settings.refund_max_turns,
            lease=turn_lease(settings),
        )
        # Redacted before it is stored or sent anywhere, like in the gateway.
        await agent.answer(turn, redact_text(body.text))
        return _conversation_view(*await store.read(customer.id, conversation_id))

    @router.post("/conversations/{conversation_id}/proposals/{proposal_id}/confirm")
    async def confirm(
        conversation_id: uuid.UUID,
        proposal_id: uuid.UUID,
        body: Confirmation,
        customer: Customer,
        store: Store,
    ) -> RefundView:
        """The only way to issue a refund. Repeating it returns the same refund."""
        refund, repeated = await store.answer_proposal(
            customer.id, conversation_id, proposal_id, body.amount_inr
        )
        if refund is None:  # a confirmed proposal always has one
            raise RefundError(409, "not_refunded", "This is no longer open.")
        return _refund_view(refund, repeated=repeated)

    @router.post("/conversations/{conversation_id}/proposals/{proposal_id}/decline")
    async def decline(
        conversation_id: uuid.UUID, proposal_id: uuid.UUID, customer: Customer, store: Store
    ) -> ConversationView:
        await store.answer_proposal(customer.id, conversation_id, proposal_id, None)
        return _conversation_view(*await store.read(customer.id, conversation_id))

    return router


def create_app(settings: RefundSettings) -> FastAPI:
    @contextlib.asynccontextmanager
    async def resources(app: FastAPI, deps: Dependencies) -> AsyncIterator[None]:
        # trust_env=False: a proxy setting must not send this anywhere but the gateway.
        http = httpx2.AsyncClient(
            timeout=httpx2.Timeout(settings.refund_turn_seconds, connect=5), trust_env=False
        )
        async with AsyncOpenAI(
            base_url=f"{settings.refund_gateway_url.rstrip('/')}/v1",
            api_key=settings.refund_api_key.get_secret_value(),
            http_client=http,
            max_retries=1,  # the gateway has already retried and switched providers
        ) as client:
            app.state.store = store = RefundStore(deps.sessions, settings.billing_timezone)
            app.state.agent = RefundAgent(store, client, settings)
            yield

    app = create_service(ServiceName.REFUND_AGENT, settings, resources=resources)
    app.include_router(create_refunds_router(settings))

    @app.exception_handler(RefundError)
    async def refused(_: Request, error: RefundError) -> JSONResponse:
        body = {"detail": str(error), "code": error.code}
        return JSONResponse(body, error.status, {"Cache-Control": "no-store"})

    return app
