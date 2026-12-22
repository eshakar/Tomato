"""GitHub Actions stays safe for forks: no secrets, read-only, nothing untrusted in scripts."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOWS = sorted((Path(__file__).resolve().parents[2] / ".github" / "workflows").glob("*.yml"))


def load(path: Path) -> dict[Any, Any]:
    data: dict[Any, Any] = yaml.safe_load(path.read_text("utf-8"))
    return data


def steps(workflow: dict[Any, Any]) -> list[dict[str, Any]]:
    return [step for job in workflow["jobs"].values() for step in job["steps"]]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_workflows_use_no_secrets_and_only_read(path: Path) -> None:
    text = path.read_text("utf-8")
    workflow = load(path)
    assert "secrets." not in text
    assert "pull_request_target" not in text
    assert workflow["permissions"] == {"contents": "read"}
    for step in steps(workflow):
        if str(step.get("uses", "")).startswith("actions/checkout"):
            assert step["with"]["persist-credentials"] is False


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_input_or_event_text_is_pasted_into_a_script(path: Path) -> None:
    for step in steps(load(path)):
        assert not re.search(r"\$\{\{\s*(inputs|github\.event)", step.get("run", "")), step


def test_history_is_scanned_in_full() -> None:
    ci = load(next(path for path in WORKFLOWS if path.name == "ci.yml"))
    job = ci["jobs"]["secrets"]
    assert job["steps"][0]["with"]["fetch-depth"] == 0
    assert "devtools.secret_scan" in job["steps"][1]["run"]
