"""The console's types are generated from these files, so they must match the code."""

import pytest

from devtools.export_openapi import FOLDER, PLACEHOLDERS, describe, render


@pytest.mark.parametrize("name", ["control", "refunds"])
def test_the_committed_api_descriptions_are_current(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    for variable, value in PLACEHOLDERS.items():
        monkeypatch.setenv(variable, value)  # and removed again afterwards
    committed = (FOLDER / f"{name}.openapi.json").read_text(encoding="utf-8")
    assert committed == render(describe()[name]), "run scripts/api-types.ps1"
