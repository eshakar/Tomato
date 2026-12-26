"""Everything on Vercel: vercel.json, the start script, the setup tool, and being paused."""

import asyncio
import json
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import asyncpg
import pytest
from redis import Redis
from sqlalchemy.engine import make_url
from starlette.types import Message, Receive, Scope, Send

from devtools import vercel_setup
from devtools.dev_proxy import ROUTES, resolve
from shared.db_roles import APP_ROLE, grant
from shared.service import FinishBeforeReply
from tests.conftest import BACKEND, Gateway, Upstream, _execute, answer

VERCEL = json.loads((BACKEND.parent / "vercel.json").read_text(encoding="utf-8"))
SECRETS = {
    "GROQ_API_KEY": {"gateway"},
    "GEMINI_API_KEY": {"gateway"},
    "TOMATO_ADMIN_TOKEN": {"control"},
    "TOMATO_REFUND_API_KEY": {"refund_agent"},
    "DATABASE_URL": set(),  # what a database integration adds: the owner's address
}
# Stands in for a service: writes down its variables, then waits until every part has done so,
# because vercel.sh stops the other worker as soon as one ends.
STUB = """
import os, pathlib, sys, time
folder, wanted = pathlib.Path(sys.argv[1]), int(sys.argv[2])
(folder / "writing").mkdir(exist_ok=True)
new = folder / "writing" / sys.argv[4]
new.write_text(" ".join(os.environ))
new.rename(folder / sys.argv[4])
end = time.monotonic() + 20
while len(list(folder.glob("apps.*"))) < wanted and time.monotonic() < end:
    time.sleep(0.01)
"""


def routed(path: str) -> str:
    for rule in VERCEL["rewrites"]:
        if re.fullmatch(rule["source"], path):
            return str(rule["destination"]["service"])
    raise AssertionError(f"{path} goes nowhere")


@pytest.mark.parametrize("path", [pattern.replace("*", "some/path") for pattern, _ in ROUTES])
def test_vercel_routes_like_the_proxy(path: str) -> None:
    # An unknown API path gets the control API's own 404 instead of the proxy's.
    assert routed(path) == (resolve(path) or "control")


def test_vercel_headers_match_the_proxy() -> None:
    headers = {rule["source"]: rule["headers"] for rule in VERCEL["headers"]}
    names = {header["key"] for header in headers["/(.*)"]}
    assert names >= {"X-Content-Type-Options", "Referrer-Policy", "X-Frame-Options"}
    for source in ("/api/(.*)", "/v1/(.*)"):
        assert headers[source] == [{"key": "Cache-Control", "value": "no-store"}]


def test_each_part_has_its_own_image_stage() -> None:
    dockerfile = (BACKEND / "Dockerfile").read_text(encoding="utf-8")
    parts = [part for part in VERCEL["services"].values() if part.get("runtime") == "container"]
    stages = {
        part["entrypoint"].partition("#")[2] for part in [*parts, *VERCEL["daemons"].values()]
    }
    assert stages == {"gateway", "control", "refund_agent", "workers"}
    for stage in stages:
        assert f'FROM app AS {stage}\nCMD ["bash", "vercel.sh", "{stage}"]\n' in dockerfile
    # Compose and CI build the last stage, which must not start a part by itself.
    assert "Choose a service" in dockerfile.rpartition("\nFROM ")[2]


def test_both_vercel_setups_install_the_web_app_alike() -> None:
    alone = json.loads((BACKEND.parent / "web-tomato" / "vercel.json").read_text(encoding="utf-8"))
    assert VERCEL["services"]["web"]["installCommand"] == alone["installCommand"]


def test_what_strangers_can_spend_is_limited() -> None:
    script = (BACKEND / "vercel.sh").read_text(encoding="utf-8")
    assert "TOMATO_ENV=evaluator TOMATO_PROVIDER_MODE=real TOMATO_EVAL_ENABLED=true" in script
    assert "export TOMATO_EVAL_MONTHLY_BUDGET_INR=200\n" in script


def test_the_workers_stay_off_until_someone_turns_them_on() -> None:
    assert VERCEL["daemons"]["workers"]["instances"] == {"iad1": 0}


@pytest.mark.skipif(sys.platform == "win32", reason="needs bash, as in the image")
@pytest.mark.parametrize("part", ["gateway", "control", "refund_agent", "workers"])
def test_each_part_starts_with_only_its_own_secrets(part: str, tmp_path: Path) -> None:
    modules = {"workers": {"apps.trace_worker", "apps.eval_worker"}}.get(part, {f"apps.{part}"})
    started = tmp_path / "started"
    started.mkdir()
    (tmp_path / "stub.py").write_text(STUB)
    stub = tmp_path / "python"
    command = f"{sys.executable} {tmp_path}/stub.py {started} {len(modules)}"
    stub.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
    stub.chmod(0o755)
    result = subprocess.run(
        ["bash", "vercel.sh", part],  # noqa: S607
        cwd=BACKEND,
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}"} | dict.fromkeys(SECRETS, "x"),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert {file.name for file in started.glob("apps.*")} == modules, result.stderr
    for file in started.glob("apps.*"):
        names = set(file.read_text().split())
        assert names & set(SECRETS) == {name for name, who in SECRETS.items() if part in who}
        assert {"PGSSLMODE", "TOMATO_ENV"} <= names


async def test_a_reply_ends_only_after_the_work_is_finished() -> None:
    order: list[str] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"part", "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        order.append("app returned")

    async def finish() -> None:
        order.append("finished")

    async def send(message: Message) -> None:
        order.append("end" if message.get("more_body") is False else message["type"][14:])

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    await FinishBeforeReply(app, finish)({"type": "http"}, receive, send)
    assert order == ["start", "body", "app returned", "finished", "end"]


async def test_the_work_is_finished_when_the_client_leaves() -> None:
    done = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        raise asyncio.CancelledError

    async def finish() -> None:
        await asyncio.sleep(0)
        done.set()

    async def unused(*_: Any) -> Any:
        raise AssertionError("nothing to send")

    with pytest.raises(asyncio.CancelledError):
        await FinishBeforeReply(app, finish)({"type": "http"}, unused, unused)
    assert done.is_set()


def test_the_ledger_and_the_trace_are_written_when_the_reply_arrives(
    start: Callable[..., Gateway], upstream: Upstream, redis_url: str, monkeypatch: Any
) -> None:
    stream = f"test:{uuid.uuid4().hex}"
    upstream.reply = answer()
    gateway = start(TOMATO_FINISH_BEFORE_REPLY="true", TOMATO_TRACE_STREAM=stream)
    publisher = gateway.app.state.traces
    publish = publisher._publish

    async def slowly(redis: Any) -> bool:
        await asyncio.sleep(0.5)  # long enough to see a reply that did not wait
        return bool(await publish(redis))

    monkeypatch.setattr(publisher, "_publish", slowly)
    assert gateway.post(gateway.team()[0]).status_code == 200
    client: Redis = Redis.from_url(redis_url)
    try:
        assert client.xlen(stream) == 1
        gateway.entries("reserved", "settled")
    finally:
        client.delete(stream, f"{stream}:totals", f"{stream}:instances")
        client.close()


@pytest.fixture
def hosted_database(empty_database: str) -> Any:
    """Like a hosted service: its owner may make roles, but is not a superuser."""
    owner = f"owner_{uuid.uuid4().hex[:8]}"
    name = empty_database.rsplit("/", 1)[1]
    # A hosted service offers this extension to owners. Here it takes the superuser.
    _execute(empty_database, "CREATE EXTENSION vector")
    _execute(empty_database, f"CREATE ROLE {owner} LOGIN CREATEROLE CREATEDB PASSWORD 'owner'")
    _execute(empty_database, f"ALTER DATABASE {name} OWNER TO {owner}")
    # Roles are shared by all databases of the test server, and another test may have made it.
    role = f"app_{uuid.uuid4().hex[:8]}"
    url = make_url(empty_database).set(username=owner, password="owner")
    yield url.render_as_string(hide_password=False), role
    _execute(
        empty_database,
        f"DROP OWNED BY {role}; REASSIGN OWNED BY {owner} TO CURRENT_USER; "
        f"DROP OWNED BY {owner}; DROP ROLE {role}; DROP ROLE {owner}",
    )


def test_an_owner_without_superuser_rights_can_make_the_services_role(
    hosted_database: tuple[str, str],
) -> None:
    from tests.conftest import alembic

    owner_url, role = hosted_database
    assert alembic(owner_url, "upgrade", "head").returncode == 0
    for _ in range(2):  # safe to run again
        assert "usage_ledger" in asyncio.run(grant(owner_url, "test-only-password", role))

    async def rights() -> Any:
        conn = await asyncpg.connect(owner_url.replace("+asyncpg", "", 1))
        try:
            return await conn.fetchrow(
                "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, "
                "rolcanlogin FROM pg_roles WHERE rolname = $1",
                role,
            )
        finally:
            await conn.close()

    assert tuple(asyncio.run(rights())) == (False, False, False, False, False, True)


def test_setup_prepares_the_database_and_keeps_its_secrets(
    empty_database: str, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    owner = make_url(empty_database).set(drivername="postgresql")
    if not owner.password:  # the embedded server trusts loopback; the one in CI checks
        owner = owner.set(password="owner-password")
    given = owner.render_as_string(hide_password=False) + "?sslmode=require"
    (tmp_path / "database-url").write_text(given + "\n")
    (tmp_path / "redis-url").write_text("redis://:redis-password@127.0.0.1:6379\n")
    first = vercel_setup.read_made(vercel_setup.set_up(tmp_path))
    again = vercel_setup.read_made(vercel_setup.set_up(tmp_path))
    assert first == again

    app = urlsplit(first["TOMATO_DATABASE_URL"])
    assert (app.scheme, app.username, app.query) == ("postgresql+asyncpg", APP_ROLE, "")
    assert app.password != owner.password
    assert len(first["TOMATO_ADMIN_TOKEN"]) >= 32
    printed = "".join(capfd.readouterr())
    assert not [value for name, value in first.items() if name != "PORT" and value in printed]


@pytest.mark.parametrize(
    ("database", "redis"),
    [
        ("postgresql://u:p@db-pooler.example.com/d", "rediss://:p@redis.example.com"),
        ("postgresql://u:p@db.example.com/d", "redis://:p@redis.example.com"),
        ("https://u:p@db.example.com/d", "rediss://:p@redis.example.com"),
        ("", "rediss://:p@redis.example.com"),
    ],
)
def test_setup_refuses_addresses_that_cannot_work(
    database: str, redis: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vercel_setup, "run", lambda *_, **__: pytest.fail("used a bad address"))
    (tmp_path / "database-url").write_text(database)
    (tmp_path / "redis-url").write_text(redis)
    with pytest.raises(vercel_setup.SetupError):
        vercel_setup.set_up(tmp_path)
    assert not (tmp_path / "project.env").exists()
