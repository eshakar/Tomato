"""Calls between services when the host signs them with its own certificate, as Vercel does."""

import asyncio
import ipaddress
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import openai
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI

from apps.control.app import _ask
from apps.eval_worker import app as eval_worker
from apps.refund_agent import app as refund_agent
from shared.config import EvalWorkerSettings, RefundSettings
from shared.contracts import CheckState, ServiceName
from shared.keys import generate_key
from tests.conftest import serve


@pytest.fixture
def certificate(tmp_path: Path) -> Path:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "private")])
    now = datetime.now(UTC)
    address = x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
    signed = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([address]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    private = key.private_bytes(
        pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    path = tmp_path / "private.pem"
    path.write_bytes(private + signed.public_bytes(pem))
    return path


@pytest.fixture
def gateway(certificate: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    app = FastAPI()

    @app.get("/readyz")
    async def readyz() -> None: ...

    server, url = serve(app, certificate=certificate)
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    monkeypatch.setenv("TOMATO_PORT", "8000")
    monkeypatch.setenv("TOMATO_DATABASE_URL", "postgresql+asyncpg://nobody@127.0.0.1:1/db")
    monkeypatch.setenv("TOMATO_REDIS_URL", "redis://127.0.0.1:1/0")
    yield url
    server.should_exit = True


async def test_the_status_check_trusts_the_systems_list(
    gateway: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (await _ask(ServiceName.GATEWAY, gateway)).state is CheckState.OK
    monkeypatch.delenv("SSL_CERT_FILE")  # and still refuses a certificate nobody vouches for
    assert (await _ask(ServiceName.GATEWAY, gateway)).state is CheckState.FAILED


async def test_the_refund_agent_trusts_the_systems_list(
    gateway: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TOMATO_REFUND_API_KEY", generate_key().secret)
    monkeypatch.setenv("TOMATO_REFUND_GATEWAY_URL", gateway)
    app = refund_agent.create_app(RefundSettings())
    async with app.router.lifespan_context(app):
        with pytest.raises(openai.NotFoundError):  # an answer, not a connection error
            await app.state.agent._client.models.list()


async def test_the_eval_worker_trusts_the_systems_list(
    gateway: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    clients: list[httpx.AsyncClient] = []

    class Runner:
        def __init__(self, _: Any, client: httpx.AsyncClient, __: Any) -> None:
            clients.append(client)

        async def run_forever(self) -> None:
            await asyncio.Event().wait()

    monkeypatch.setattr(eval_worker, "Runner", Runner)
    monkeypatch.setenv("TOMATO_EVAL_GATEWAY_URL", gateway)
    app = eval_worker.create_app(EvalWorkerSettings())
    async with app.router.lifespan_context(app):
        assert (await clients[0].get("/readyz")).status_code == 200
