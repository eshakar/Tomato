"""Prepares a hosted database for the Vercel demo and writes the project's variables to a file.

    scripts\\vercel-setup.ps1        (steps: docs/deployment.md, "Everything on Vercel")

Reads two files the operator fills in: the database owner's address and the Redis address. The
owner's address is used here only and never goes to Vercel. Prints file names, never values. Safe
to run again: it keeps the secrets it made before.
"""

import os
import secrets
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit

import certifi

from shared.db_roles import APP_ROLE
from shared.keys import generate_key

BACKEND = Path(__file__).resolve().parent.parent
FOLDER = BACKEND.parent / ".local" / "vercel"
LOCAL = {"127.0.0.1", "localhost"}


class SetupError(Exception):
    """Says what to correct, without repeating any value."""


def read_address(path: Path, schemes: set[str]) -> str:
    if not path.exists() or not (value := path.read_text(encoding="utf-8-sig").strip()):
        raise SetupError(f"Put the address in {path}, on one line, then run this again.")
    try:
        url = urlsplit(value)
        complete = url.scheme in schemes and url.hostname and url.password
    except ValueError:
        complete = None
    if not complete:
        raise SetupError(f"{path} must hold one {' or '.join(sorted(schemes))} address.")
    return value


def database_addresses(owner: str, password: str) -> tuple[str, str]:
    """The owner's address and the services' one, in the form the services read."""
    url = urlsplit(owner)
    if "-pooler" in (url.hostname or ""):
        raise SetupError(
            "Use the direct database address, not the pooled one (its host contains '-pooler'): "
            "the gateway listens for notices, which a pooler does not pass on."
        )
    # Options such as sslmode are left out: PGSSLMODE decides, here and in vercel.sh.
    place = url.netloc.rpartition("@")[2] + url.path
    user = url.netloc.rpartition("@")[0]
    app = f"{APP_ROLE}:{quote(password, safe='')}"
    return f"postgresql+asyncpg://{user}@{place}", f"postgresql+asyncpg://{app}@{place}"


def read_made(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    lines = path.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)


def run(module: str, host: str | None, **values: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TOMATO_", "PG"))} | values
    if host not in LOCAL:
        env |= {"PGSSLMODE": "verify-full", "PGSSLROOTCERT": certifi.where()}
    if subprocess.run([sys.executable, "-m", module], cwd=BACKEND, env=env).returncode:
        raise SetupError(f"{module} failed. Nothing was written.")


def set_up(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    owner = read_address(folder / "database-url", {"postgresql", "postgres"})
    redis = read_address(folder / "redis-url", {"redis", "rediss"})
    if urlsplit(redis).scheme == "redis" and urlsplit(redis).hostname not in LOCAL:
        raise SetupError("The Redis address must start with rediss://, which is encrypted.")

    made = folder / "project.env"
    before = read_made(made)
    password = urlsplit(before.get("TOMATO_DATABASE_URL", "")).password or secrets.token_hex(24)
    owner_url, app_url = database_addresses(owner, password)
    values = {
        "PORT": "8000",
        "TOMATO_DATABASE_URL": app_url,
        "TOMATO_REDIS_URL": redis,
        "TOMATO_ADMIN_TOKEN": before.get("TOMATO_ADMIN_TOKEN") or secrets.token_hex(24),
        "TOMATO_REFUND_API_KEY": before.get("TOMATO_REFUND_API_KEY") or generate_key().secret,
    }
    host = urlsplit(owner).hostname
    run("shared.migrate", host, TOMATO_DATABASE_URL=owner_url, TOMATO_APP_DB_PASSWORD=password)
    run(
        "apps.control.setup_refunds",
        host,
        TOMATO_DATABASE_URL=app_url,
        TOMATO_REFUND_API_KEY=values["TOMATO_REFUND_API_KEY"],
    )
    made.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return made


def main() -> int:
    try:
        made = set_up(FOLDER)
    except SetupError as error:
        print(error, file=sys.stderr)
        return 1
    print(f"The database is ready. Import {made} into the Vercel project's variables.")
    print("Add GROQ_API_KEY and GEMINI_API_KEY there yourself.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
