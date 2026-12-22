"""Looks for credentials in the repository before it is published.

    python -m devtools.secret_scan            # every commit, the working tree, unignored new files

Scans lines added in every commit of every branch, the current tracked files and untracked files
that .gitignore does not exclude, because the next commit would include them. It also flags
files that should never be committed, such as .env or private keys. A finding prints where it is,
which rule matched and a short fingerprint of the value, never the value itself.

A reviewed false alarm goes in devtools/secret_scan_allow.txt as its fingerprint, with a comment.
"""

import hashlib
import math
import re
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ALLOW_FILE = Path(__file__).with_name("secret_scan_allow.txt")

RULES: dict[str, re.Pattern[str]] = {
    "OpenAI key": re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{32,}"),
    "Google API key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    "GitHub token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})"),
    "AWS access key": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "Slack token": re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{20,}"),
    "Private key": re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
    "Tomato API key": re.compile(r"\btmt_[A-Za-z0-9_-]{32,}"),
    "Password in a URL": re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s:/@'\"]+:([^\s@/'\"]{8,})@"),
    "Secret assignment": re.compile(
        r"(?i)\b[A-Z0-9_]*(?:PASSWORD|SECRET|TOKEN|API_KEY)\b\s*[:=]\s*['\"]?([A-Za-z0-9+/_=-]{20,})"
    ),
}
# Placeholders and values built at run time are not secrets.
PLACEHOLDER = re.compile(
    r"[${}<>%*]|example|placeholder|changeme|redacted|xxxx|test-only|ci-only", re.IGNORECASE
)
NEVER_COMMIT = re.compile(
    r"(^|/)(\.env(\.(?!example$)[^/]+)?|id_(rsa|ed25519|ecdsa)|[^/]+\.(pem|p12|pfx|key)|"
    r"credentials\.json|\.npmrc|\.pypirc|admin-token|refund-key|metrics-reader-token)$"
)
MIN_ENTROPY = 3.3


@dataclass(frozen=True)
class Finding:
    where: str
    rule: str
    fingerprint: str


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def entropy(value: str) -> float:
    counts = Counter(value)
    return -sum(n / len(value) * math.log2(n / len(value)) for n in counts.values())


def scan_line(line: str) -> Iterator[tuple[str, str]]:
    for rule, pattern in RULES.items():
        for match in pattern.finditer(line):
            value = match.group(match.lastindex or 0)
            if PLACEHOLDER.search(value):
                continue
            if rule in {"Secret assignment", "Password in a URL"} and entropy(value) < MIN_ENTROPY:
                continue
            yield rule, value


def git(*args: str) -> str:
    executable = shutil.which("git")
    if executable is None:
        raise SystemExit("git is not installed")
    reply = subprocess.run(
        [executable, "-C", str(REPO), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return reply.stdout


def history() -> Iterator[Finding]:
    commit, path = "", ""
    log = git(
        "log", "--all", "-p", "--no-color", "--unified=0", "--no-ext-diff", "--format=@@commit %h"
    )
    for line in log.splitlines():
        if line.startswith("@@commit "):
            commit = line.split()[1]
        elif line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else ""
            if path and NEVER_COMMIT.search(path):
                yield Finding(f"{commit} {path}", "File that should not be committed", "-")
        elif line.startswith("+") and path:
            for rule, value in scan_line(line[1:]):
                yield Finding(f"{commit} {path}", rule, fingerprint(value))


def working_tree() -> Iterator[Finding]:
    tracked = git("ls-files", "-z").split("\0")
    untracked = git("ls-files", "-z", "--others", "--exclude-standard").split("\0")
    for name in filter(None, tracked + untracked):
        if NEVER_COMMIT.search(name):
            yield Finding(name, "File that should not be committed", "-")
        file = REPO / name
        if not file.is_file() or file.stat().st_size > 2_000_000:
            continue
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            for rule, value in scan_line(line):
                yield Finding(f"{name}:{number}", rule, fingerprint(value))


def allowed() -> set[str]:
    if not ALLOW_FILE.exists():
        return set()
    lines = ALLOW_FILE.read_text(encoding="utf-8").splitlines()
    return {line.split("#", 1)[0].strip() for line in lines if line.split("#", 1)[0].strip()}


def main() -> int:
    allow = allowed()
    findings = sorted(
        {f for f in [*history(), *working_tree()] if f.fingerprint not in allow},
        key=lambda f: f.where,
    )
    for finding in findings:
        print(f"FOUND {finding.where}  {finding.rule}  fingerprint {finding.fingerprint}")
    commits = len(git("rev-list", "--all").split())
    print(f"Scanned {commits} commits and the working tree: {len(findings)} finding(s).")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
