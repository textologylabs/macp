"""The normative MACP fixture corpus must have the same verdict on both runtimes."""

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts" / "v3"
SCHEMAS = {
    path.stem: json.loads(path.read_text()) for path in (CONTRACTS / "schemas").glob("*.json")
}
CASES = json.loads((CONTRACTS / "fixtures.json").read_text())


def test_complete_corpus():
    assert SCHEMAS and CASES
    assert len({case["name"] for case in CASES}) == len(CASES)
    assert {case["schema"] for case in CASES} == set(SCHEMAS)
    for name, schema in SCHEMAS.items():
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        Draft202012Validator.check_schema(schema)
        assert {case["valid"] for case in CASES if case["schema"] == name} == {True, False}


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_contract_fixture(case):
    validator = Draft202012Validator(SCHEMAS[case["schema"]], format_checker=FormatChecker())
    errors = list(validator.iter_errors(case["value"]))
    assert (not errors) is case["valid"], [error.message for error in errors]


def test_installed_json_resources_match_public_contract():
    from importlib.resources import files

    resource_root = files("macpd.api")
    resources = {path.name: path for path in resource_root.iterdir() if path.name.endswith(".json")}
    for name in ("delivery-transitions.json", "session-transitions.json"):
        assert resources.pop(name).read_bytes() == (CONTRACTS / name).read_bytes()
    for connector in ("claude-code", "codex", "kiro"):
        manifest = CONTRACTS.parents[1] / "connectors" / f"macp.{connector}" / "connector.json"
        assert resources.pop(f"builtin-{connector}.json").read_bytes() == manifest.read_bytes()
    assert resources
    for name, path in resources.items():
        assert json.loads(path.read_bytes()) == SCHEMAS[Path(name).stem]
