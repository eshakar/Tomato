"""Architecture rules that would otherwise rely on people remembering them."""

import ast
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
SOURCES = [
    p.relative_to(BACKEND).as_posix()
    for top in ("apps", "shared")
    for p in (BACKEND / top).rglob("*.py")
]


def imported_modules(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path} uses a relative import"
            found.add(node.module or "")
    return found


@pytest.mark.parametrize("source", SOURCES)
def test_services_share_libraries_and_never_import_each_other(source: str) -> None:
    parts = source.split("/")
    for module in imported_modules(BACKEND / source):
        root, _, rest = module.partition(".")
        assert root not in {"devtools", "tests"}, f"{source} imports development code"
        if root == "apps":
            assert parts[0] == "apps", f"{source}: shared code must not import a service"
            assert rest.split(".")[0] == parts[1], f"{source} imports another service: {module}"
