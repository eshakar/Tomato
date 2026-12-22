"""A private copy of the chat path for load tests and outage drills, on its own ports and database.

Real gateway, real trace worker, real PostgreSQL. The provider is SYNTHETIC: devtools.load_upstream.
Redis is the labelled in-memory FAKE unless TOMATO_LOAD_REDIS_URL names a real one, and
TOMATO_LOAD_DATABASE_URL can name a real PostgreSQL server, where a new database is made and
dropped again.
"""

import asyncio
import contextlib
import json
import math
import os
import platform
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
import httpx
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import create_async_engine

from devtools.embedded_postgres import embedded_postgres
from devtools.load_upstream import MARK, word
from devtools.native_stack import BACKEND, start, stop, wait_for
from shared.keys import generate_key
from shared.models import ApiKey, Team
from shared.teams import TeamConfig

UPSTREAM_PORT, REDIS_PORT = 8121, 8122
GATEWAY_PORTS = [8123, 8124, 8125, 8126]
WORKER_PORT = 8129
# Personal details to redact and a topic to look for, so both guardrails have real work.
QUESTION = (
    "I run a small garden shop and I am planning next spring. Please suggest which herbs sell "
    "well in small pots, how often to water them indoors, and what to write on their labels. "
    "Send the list to asha.canary@example.com when it is ready. Reference "
)


@dataclass
class Lab:
    database: str
    redis: str
    redis_is_fake: bool
    gateways: list[str]
    upstream: str = f"http://127.0.0.1:{UPSTREAM_PORT}"
    processes: dict[str, subprocess.Popen[bytes]] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    logs: Path = field(default_factory=Path)

    def launch(self, name: str, *command: str, port: int | None = None, **env: str) -> None:
        with (self.logs / f"{name}.log").open("ab") as output:
            settings = self.env | env | ({"TOMATO_PORT": str(port)} if port else {})
            self.processes[name] = start([sys.executable, "-m", *command], settings, output=output)

    def start_worker(self) -> None:
        self.launch("trace-worker", "apps.trace_worker", port=WORKER_PORT)
        wait_for(f"http://127.0.0.1:{WORKER_PORT}/readyz", self.processes["trace-worker"])

    def stop(self, name: str) -> None:
        stop(name, self.processes.pop(name), quiet=True)

    async def teams(self, count: int, **config: Any) -> list[str]:
        """Keys of new teams with no practical limits, one key each."""
        roomy = {"rpm": 1_000_000, "monthly_budget_inr": Decimal(10**8), "monthly_token_cap": None}
        values = TeamConfig(
            **roomy | {"cache_enabled": False, "blocked_topics": ["gambling"]} | config
        ).model_dump()
        engine = create_async_engine(self.database)
        keys = []
        async with engine.begin() as db:
            for _ in range(count):
                row = insert(Team).values(name="load", kind="standard", **values)
                team = (await db.execute(row.returning(Team.id))).scalar_one()
                key = generate_key()
                new = {"team_id": team, "prefix": key.prefix, "key_hash": key.key_hash}
                await db.execute(insert(ApiKey).values(**new))
                keys.append(key.secret)
        await engine.dispose()
        return keys

    async def sql(self, statement: str, *args: object) -> Any:
        db = await asyncpg.connect(self.database.replace("+asyncpg", "", 1))
        try:
            return await db.fetchval(statement, *args)
        finally:
            await db.close()

    async def script(self, **changes: Any) -> None:
        async with httpx.AsyncClient(trust_env=False) as client:
            (await client.post(f"{self.upstream}/script", json=changes)).raise_for_status()

    async def records(self) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], float]:
        """The gateways' records by name, the upstream's, and the gateways' CPU seconds so far."""
        async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
            reports = [(await client.get(f"{url}/load/records")).json() for url in self.gateways]
            upstream = (await client.get(f"{self.upstream}/records", params={"clear": True})).json()
        found = {record["name"]: record for report in reports for record in report["records"]}
        return found, upstream, sum(report["cpu_seconds"] for report in reports)


@contextlib.contextmanager
def _database(folder: Path) -> Iterator[str]:
    server = os.environ.get("TOMATO_LOAD_DATABASE_URL")
    if not server:
        with embedded_postgres(folder / "pg") as url:
            yield url
        return
    name = f"tomato_load_{uuid.uuid4().hex[:12]}"

    async def run(sql: str) -> None:
        db = await asyncpg.connect(server.replace("+asyncpg", "", 1))
        try:
            await db.execute(sql)
        finally:
            await db.close()

    asyncio.run(run(f"CREATE DATABASE {name}"))
    try:
        yield server.rsplit("/", 1)[0] + f"/{name}"
    finally:
        asyncio.run(run(f"DROP DATABASE {name} WITH (FORCE)"))


@contextlib.contextmanager
def open_lab(*, gateways: int = 1, worker: bool = True, **env: str) -> Iterator[Lab]:
    real_redis = os.environ.get("TOMATO_LOAD_REDIS_URL")
    with (
        tempfile.TemporaryDirectory(prefix="tomato-load-", ignore_cleanup_errors=True) as folder,
        _database(Path(folder)) as database,
    ):
        hidden = ("TOMATO_", "OPENAI_", "GEMINI_")  # nothing real gets in here
        base = {k: v for k, v in os.environ.items() if not k.startswith(hidden)}
        redis = real_redis or f"redis://127.0.0.1:{REDIS_PORT}/0"
        ports = GATEWAY_PORTS[:gateways]
        lab = Lab(database, redis, not real_redis, [f"http://127.0.0.1:{port}" for port in ports])
        lab.logs = Path(folder)
        lab.env = base | {
            "TOMATO_DATABASE_URL": database,
            "TOMATO_REDIS_URL": redis,
            # Its own names, in case that Redis is shared.
            "TOMATO_TRACE_STREAM": f"load:{uuid.uuid4().hex}",
            # "real" mode, so the gateway uses its real HTTP path. The address is the synthetic one.
            "TOMATO_PROVIDER_MODE": "real",
            "TOMATO_OPENAI_BASE_URL": f"{lab.upstream}/v1",
            "TOMATO_GEMINI_BASE_URL": f"{lab.upstream}/v1",
            "OPENAI_API_KEY": "synthetic",
            "GEMINI_API_KEY": "synthetic",
        }
        lab.env |= env
        try:
            if not real_redis:
                lab.launch("redis", "devtools.fake_redis", f"--port={REDIS_PORT}")
            migrate = [sys.executable, "-m", "alembic", "upgrade", "head"]
            subprocess.run(migrate, env=lab.env, cwd=BACKEND, check=True, capture_output=True)
            lab.launch("upstream", "devtools.load_upstream", f"--port={UPSTREAM_PORT}")
            for port in ports:
                lab.launch(f"gateway-{port}", "devtools.load_gateway", port=port)
            for port in ports:
                wait_for(f"http://127.0.0.1:{port}/readyz", lab.processes[f"gateway-{port}"])
            wait_for(f"{lab.upstream}/records", lab.processes["upstream"])
            if worker:
                lab.start_worker()
            yield lab
        except BaseException:
            for name, process in lab.processes.items():
                state = "running" if process.poll() is None else f"exited {process.returncode}"
                log = Path(folder, f"{name}.log")
                tail = log.read_text(errors="replace").splitlines()[-8:] if log.exists() else []
                print(f"--- {name}: {state}", *tail, sep="\n", file=sys.stderr)
            raise
        finally:
            for name in reversed(list(lab.processes)):
                lab.stop(name)


@dataclass
class Seen:
    """What the client saw of one request."""

    name: str
    sent: float
    first: float = 0
    end: float = 0
    status: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    def complete(self, events: int) -> bool:
        """The whole answer, in order, ended the way the contract says."""
        if self.status != 200 or not self.body.endswith(b"data: [DONE]\n\n"):
            return False
        text = ""
        for event in self.body.decode().split("\n\n")[:-2]:
            for choice in json.loads(event.removeprefix("data: "))["choices"]:
                text += choice["delta"].get("content") or ""
        return text == "".join(word(position) for position in range(events))


class Caller:
    """One client with one kept connection. Plain sockets, so that it costs little CPU itself."""

    def __init__(self, gateway: str, key: str) -> None:
        self._address = gateway.removeprefix("http://").split(":")
        self._key = key
        self._streams: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
        self._used = 0.0

    async def connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self._streams and time.monotonic() - self._used > IDLE_SECONDS:
            await self.close()  # the server may be closing it right now
        if self._streams is None:
            self._streams = await asyncio.open_connection(self._address[0], int(self._address[1]))
        return self._streams

    async def close(self) -> None:
        if self._streams:
            self._streams[1].close()
            with contextlib.suppress(OSError):
                await self._streams[1].wait_closed()
            self._streams = None

    async def ask(self, **extra: Any) -> Seen:
        name = uuid.uuid4().hex.translate(LETTERS)  # letters only: digits can look like a phone
        message = {"role": "user", "content": f"{QUESTION}{MARK}{name}"}
        body = json.dumps({"model": "auto", "messages": [message], "stream": True} | extra).encode()
        head = (
            f"POST /v1/chat/completions HTTP/1.1\r\nHost: gateway\r\nX-Load-Name: {name}\r\n"
            f"Authorization: Bearer {self._key}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        ).encode()
        reader, writer = await self.connect()
        seen = Seen(name, sent=time.perf_counter())
        writer.write(head + body)
        await writer.drain()
        lines = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        seen.status = int(lines[0].split(" ")[1])
        seen.headers = {k.lower(): v.strip() for k, _, v in (x.partition(":") for x in lines[1:-2])}
        if length := seen.headers.get("content-length"):
            seen.body = await reader.readexactly(int(length))
            seen.first = time.perf_counter()
        else:
            parts = []
            while size := int(await reader.readuntil(b"\r\n"), 16):
                parts.append((await reader.readexactly(size + 2))[:-2])
                seen.first = seen.first or time.perf_counter()
            await reader.readexactly(2)
            seen.body = b"".join(parts)
        seen.end = time.perf_counter()
        self._used = time.monotonic()
        return seen


LETTERS = str.maketrans("0123456789", "ghijklmnop")
# Uvicorn closes a connection that has been idle for 5 seconds.
IDLE_SECONDS = 3


def percentile(values: list[float], percent: float) -> float:
    """Nearest rank: always a value that was really measured."""
    ranked = sorted(values)
    return ranked[max(0, math.ceil(len(ranked) * percent / 100) - 1)]


def cpu_check_ms() -> float:
    """A fixed piece of Python work. Laptops change speed with power and heat, so results are
    only comparable between runs where this took about as long."""
    times = []
    for _ in range(5):
        began = time.perf_counter()
        sum(n * n for n in range(1_000_000))
        times.append((time.perf_counter() - began) * 1000)
    return round(sorted(times)[2], 1)


def computer() -> dict[str, Any]:
    processor = platform.processor()
    with contextlib.suppress(OSError, StopIteration):
        lines = Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines()
        processor = next(x for x in lines if x.startswith("model name")).split(": ", 1)[1]
    if sys.platform == "win32":
        import winreg  # exists only on Windows

        path = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            processor = winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
    return {
        "processor": processor,
        "logical_cpus": os.cpu_count(),
        "system": f"{platform.system()} {platform.release()} {platform.version()}",
        "python": platform.python_version(),
        "cpu_check_ms": cpu_check_ms(),
    }


async def settle(lab: Lab, requests: int, limit: float = 30) -> tuple[int, int]:
    """Traces stored, and attempts not yet settled, once the worker has caught up."""
    deadline = time.monotonic() + limit
    while True:
        stored = await lab.sql("SELECT count(*) FROM request_traces")
        waiting = await lab.sql("SELECT count(*) FROM usage_attempts WHERE state <> 'settled'")
        if (stored >= requests and waiting == 0) or time.monotonic() > deadline:
            return stored, waiting
        await asyncio.sleep(0.2)


@contextlib.asynccontextmanager
async def callers(lab: Lab, keys: list[str], count: int) -> AsyncIterator[list[Caller]]:
    people = [
        Caller(lab.gateways[i % len(lab.gateways)], keys[i % len(keys)]) for i in range(count)
    ]
    await asyncio.gather(*(person.connect() for person in people))
    try:
        yield people
    finally:
        await asyncio.gather(*(person.close() for person in people))
