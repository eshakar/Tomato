"""The publication check finds credentials without printing them."""

import secrets
import string

import pytest

from devtools.secret_scan import NEVER_COMMIT, fingerprint, scan_line


def random_text(length: int, alphabet: str = string.ascii_letters + string.digits) -> str:
    return "".join(secrets.choice(alphabet) for _ in range(length))


# Built at run time, so this file holds no value the scan itself would find.
SAMPLES = {
    "OpenAI key": "sk-" + "proj-" + random_text(48),
    "Google API key": "AI" + "za" + random_text(35),
    "GitHub token": "gh" + "p_" + random_text(36),
    "AWS access key": "AK" + "IA" + random_text(16, string.ascii_uppercase + string.digits),
    "Private key": "-----BEGIN " + "RSA PRIVATE KEY-----",
    "Tomato API key": "tmt" + "_" + random_text(43),
}


@pytest.mark.parametrize("rule", sorted(SAMPLES))
def test_each_kind_of_credential_is_found(rule: str) -> None:
    line = f'  key = "{SAMPLES[rule]}"'
    assert rule in [found for found, _ in scan_line(line)]


def test_secrets_in_settings_and_urls_are_found() -> None:
    password = random_text(32)
    assert [rule for rule, _ in scan_line(f"POSTGRES_PASSWORD={password}")] == ["Secret assignment"]
    url = f"postgresql://tomato:{password}@db:5432/tomato"
    assert "Password in a URL" in [rule for rule, _ in scan_line(url)]


@pytest.mark.parametrize(
    "line",
    [
        "POSTGRES_PASSWORD=",
        "TOMATO_ADMIN_TOKEN=${TOMATO_ADMIN_TOKEN}",
        'owner_database_url = "postgresql+asyncpg://tomato:$pg@postgres:5432/tomato"',
        'PASSWORD = "test-only-app-role-password"',
        "api_key: <your key here>",
        "REDIS_PASSWORD=aaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "TOKEN_LIMIT = estimate_tokens(prompt_text)",
    ],
)
def test_placeholders_and_code_are_not_findings(line: str) -> None:
    assert list(scan_line(line)) == []


@pytest.mark.parametrize(
    ("path", "flagged"),
    [
        (".env", True),
        ("infra/.env.production", True),
        ("server.pem", True),
        (".local/admin-token", True),
        (".local/metrics-reader-token", True),
        (".env.example", False),
        ("infra/deploy/evaluator.env.example", False),
        ("python-tomato/shared/keys.py", False),
    ],
)
def test_files_that_must_never_be_committed(path: str, flagged: bool) -> None:
    assert bool(NEVER_COMMIT.search(path)) is flagged


def test_a_fingerprint_does_not_reveal_the_value() -> None:
    value = SAMPLES["OpenAI key"]
    assert value[:6] not in fingerprint(value)
    assert len(fingerprint(value)) == 12
