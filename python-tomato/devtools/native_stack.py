"""Runs the whole platform without Docker: real services, real PostgreSQL, FAKE Redis.

Startup order matches Compose: data stores, one-shot migration, services, then the proxy.
"""

import argparse
import asyncio
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import IO

import httpx
from sqlalchemy.engine import make_url

from devtools.embedded_postgres import embedded_postgres
from shared.db_roles import APP_ROLE, grant

BACKEND = Path(__file__).resolve().parent.parent
REPO = BACKEND.parent
WEB = REPO / "web-tomato"

SERVICES = {
    "gateway": ("apps.gateway", 8101),
    "control": ("apps.control", 8102),
    "refund-agent": ("apps.refund_agent", 8103),
    "trace-worker": ("apps.trace_worker", 8104),
    "eval-worker": ("apps.eval_worker", 8105),
}
REDIS_PORT = 8106
WEB_PORT = 8107
ADMIN_TOKEN = "TOMATO_ADMIN_TOKEN"  # noqa: S105 - a variable name, not a token
REFUND_KEY = "TOMATO_REFUND_API_KEY"
READER_TOKEN = "TOMATO_METRICS_READER_TOKEN"  # noqa: S105 - a variable name, not a token
# Which process may see which secret. Nothing else inherits them.
SECRETS = {
    "gateway": ("GROQ_API_KEY", "GEMINI_API_KEY"),
    "control": (ADMIN_TOKEN, READER_TOKEN),
    "refund-agent": (REFUND_KEY,),
}
GATEWAY_URLS = {
    "eval-worker": "TOMATO_EVAL_GATEWAY_URL",
    "refund-agent": "TOMATO_REFUND_GATEWAY_URL",
}
# Made once if the environment has none, and kept in git-ignored files.
GENERATED = {
    ADMIN_TOKEN: ("admin-token", ""),
    REFUND_KEY: ("refund-key", "tmt_"),
    READER_TOKEN: ("metrics-reader-token", ""),
}

Process = subprocess.Popen[bytes]


def say(message: str) -> None:
    print(f"[native] {message}", flush=True)


# A new group lets us signal children one at a time instead of the whole console.
if sys.platform == "win32":
    NEW_GROUP, STOP_SIGNAL = subprocess.CREATE_NEW_PROCESS_GROUP, signal.CTRL_BREAK_EVENT
else:
    NEW_GROUP, STOP_SIGNAL = 0, signal.SIGTERM


def start(
    command: list[str], env: dict[str, str], cwd: Path = BACKEND, output: IO[bytes] | None = None
) -> Process:
    return subprocess.Popen(
        command, env=env, cwd=cwd, creationflags=NEW_GROUP, stdout=output, stderr=output
    )


def stop(name: str, process: Process, *, quiet: bool = False) -> None:
    if process.poll() is None:
        process.send_signal(STOP_SIGNAL)
        try:
            process.wait(timeout=25)
        except subprocess.TimeoutExpired:
            say(f"{name} ignored shutdown, killing it")
            process.kill()
            process.wait()
    if not quiet:
        say(f"{name} stopped")


def wait_for(url: str, process: Process, timeout: float = 60) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise SystemExit(f"[native] process for {url} exited with {process.returncode}")
        try:
            if httpx.get(url, timeout=5, trust_env=False).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.2)
    raise SystemExit(f"[native] timed out waiting for {url}")


def ensure_secrets() -> None:
    """Uses what the environment sets, otherwise random values kept in git-ignored files."""
    for variable, (name, start_with) in GENERATED.items():
        if os.environ.get(variable):
            continue
        file = REPO / ".local" / name
        if not file.exists():
            file.parent.mkdir(exist_ok=True)
            file.write_text(start_with + secrets.token_hex(24), encoding="utf-8")
        os.environ[variable] = file.read_text(encoding="utf-8").strip()
        say(f"{name} is in {file}")


def launch(running: dict[str, Process], database_url: str, port: int, node: str) -> None:
    python = sys.executable
    hidden = {name for names in SECRETS.values() for name in names}
    base = {k: v for k, v in os.environ.items() if k not in hidden}
    env = base | {
        "TOMATO_DATABASE_URL": database_url,
        "TOMATO_REDIS_URL": f"redis://127.0.0.1:{REDIS_PORT}/0",
    }

    say("Redis here is an in-memory FAKE (fakeredis)")
    running["redis"] = start([python, "-m", "devtools.fake_redis", f"--port={REDIS_PORT}"], base)
    subprocess.run([python, "-m", "alembic", "upgrade", "head"], env=env, cwd=BACKEND, check=True)
    say("migrations applied")
    setup = [python, "-m", "apps.control.setup_refunds"]
    key = {REFUND_KEY: os.environ[REFUND_KEY]}
    subprocess.run(setup, env=env | key, cwd=BACKEND, check=True)
    # Services connect as the restricted role, as in a deployment. The owner only migrates.
    password = secrets.token_urlsafe(24)
    asyncio.run(grant(database_url, password))
    app_url = make_url(database_url).set(username=APP_ROLE, password=password)
    env["TOMATO_DATABASE_URL"] = app_url.render_as_string(hide_password=False)
    say(f"services connect as {APP_ROLE}, without rights to change schema or history")

    for name, (module, service_port) in SERVICES.items():
        service_env = env | {"TOMATO_PORT": str(service_port)}
        if name in GATEWAY_URLS:
            service_env[GATEWAY_URLS[name]] = f"http://127.0.0.1:{SERVICES['gateway'][1]}"
        service_env |= {k: os.environ[k] for k in SECRETS.get(name, ()) if k in os.environ}
        running[name] = start([python, "-m", module], service_env)
    next_cli = str(WEB / "node_modules" / "next" / "dist" / "bin" / "next")
    running["web"] = start(
        [node, next_cli, "start", "-H", "127.0.0.1", "-p", str(WEB_PORT)], base, WEB
    )
    for name, (_, service_port) in SERVICES.items():
        wait_for(f"http://127.0.0.1:{service_port}/readyz", running[name])
    wait_for(f"http://127.0.0.1:{WEB_PORT}/healthz", running["web"])

    ports = {name: p for name, (_, p) in SERVICES.items()} | {"web": WEB_PORT}
    upstreams = [f"--upstream={name}=http://127.0.0.1:{p}" for name, p in ports.items()]
    running["proxy"] = start(
        [python, "-m", "devtools.dev_proxy", f"--port={port}", *upstreams], base
    )
    wait_for(f"http://127.0.0.1:{port}/api/health", running["proxy"])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--data-dir", type=Path, default=REPO / ".local" / "pgdata")
    args = parser.parse_args()
    if not (WEB / ".next" / "BUILD_ID").exists():
        raise SystemExit("Build the UI first: scripts\\setup.ps1")
    node = shutil.which("node")
    if node is None:
        raise SystemExit("Node.js 24 is not on PATH")

    def interrupt(*_: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    if sys.platform == "win32":
        signal.signal(signal.SIGBREAK, interrupt)

    ensure_secrets()
    running: dict[str, Process] = {}
    with embedded_postgres(args.data_dir) as database_url:
        try:
            launch(running, database_url, args.port, node)
            say(f"ready on http://127.0.0.1:{args.port}  (Ctrl+C stops it)")
            reported: set[str] = set()
            while True:
                for name, process in running.items():
                    if process.poll() is not None and name not in reported:
                        reported.add(name)
                        say(f"{name} exited with {process.returncode}")
                time.sleep(1)
        except KeyboardInterrupt:
            say("shutting down")
        finally:
            for name, process in reversed(running.items()):
                stop(name, process)


if __name__ == "__main__":
    main()
