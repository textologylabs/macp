"""The core is agent-neutral: it imports no provider or connector package and names no agent tool.

Requirements 1.1 to 1.3 of the provider and connector architecture spec.
"""

from __future__ import annotations

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_CORE = _ROOT / "src" / "macpd"
_AGENT_TOOLS = ("claude", "codex", "kiro")
_PACKAGES = frozenset({"providers", "connectors"})
# The core's schemas are links to the published v3 contract, which this change does not edit.
# One schema description still gives ``.claude`` as an example of a protected edit target; the
# core's own rule now protects every dot path inside the project. Nothing else may be added here.
_CONTRACT_TEXT = frozenset({"api/turn-event.json: names claude"})


def _connector_modules() -> frozenset[str]:
    """Every package or module a connector folder ships, such as ``macp_connector_acp``."""
    found = set()
    for folder in (_ROOT / "connectors").iterdir():
        if not folder.is_dir():
            continue
        for item in folder.iterdir():
            if item.name.startswith(("_", ".")):
                continue
            if item.is_dir() and (item / "__init__.py").is_file():
                found.add(item.name)
            elif item.suffix == ".py":
                found.add(item.stem)
    return frozenset(found)


def _sources(root: Path) -> list[Path]:
    return sorted(
        path
        for pattern in ("*.py", "*.json")
        for path in root.rglob(pattern)
        if "__pycache__" not in path.parts
    )


def _forbidden(module: str, modules: frozenset[str]) -> bool:
    return module.split(".", 1)[0] in _PACKAGES | modules


def violations(root: Path, modules: frozenset[str]) -> list[str]:
    """Agent tool names, and imports or module strings of provider or connector packages."""
    found = []
    for source in _sources(root):
        text = source.read_text(encoding="utf-8")
        relative = source.relative_to(root)
        folded = text.casefold()
        found.extend(f"{relative}: names {name}" for name in _AGENT_TOOLS if name in folded)
        if source.suffix != ".py":
            continue
        for node in ast.walk(ast.parse(text, str(source))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                value = node.value
                if any(module in value for module in modules) or any(
                    value.startswith(f"{package}.") for package in _PACKAGES
                ):
                    found.append(f"{relative}:{node.lineno}: refers to {value!r}")
                continue
            else:
                continue
            found.extend(
                f"{relative}:{node.lineno}: imports {name}"
                for name in names
                if _forbidden(name, modules)
            )
    return found


def test_connector_modules_are_found():
    assert {"macp_connector_acp", "fake_connector"} <= _connector_modules()


def test_core_names_no_agent_tool_and_imports_no_provider_or_connector():
    assert _sources(_CORE)
    for allowed in _CONTRACT_TEXT:
        link = _CORE / allowed.split(":", 1)[0]
        assert link.resolve().is_relative_to(_ROOT / "contracts" / "v3"), allowed
    remaining = violations(_CORE, _connector_modules())
    assert [item for item in remaining if item not in _CONTRACT_TEXT] == []


def test_checker_reports_a_connector_import_and_an_agent_name(tmp_path):
    (tmp_path / "module.py").write_text(
        "# Started by Codex.\n"
        "import macp_connector_acp\n"
        "from providers import manifest\n"
        "MODULE = 'fake_connector'\n",
        encoding="utf-8",
    )
    (tmp_path / "data.json").write_text('{"tool": "Kiro"}', encoding="utf-8")
    assert violations(tmp_path, _connector_modules()) == [
        "data.json: names kiro",
        "module.py: names codex",
        "module.py:2: imports macp_connector_acp",
        "module.py:3: imports providers",
        "module.py:4: refers to 'fake_connector'",
    ]
