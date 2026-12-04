"""The normative MACP fixture corpus must have the same verdict on both runtimes."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts" / "v3"
SCHEMAS = {
    path.stem: json.loads(path.read_text()) for path in (CONTRACTS / "schemas").glob("*.json")
}
CASES = json.loads((CONTRACTS / "fixtures.json").read_text())
GUIDE_SEMANTIC_CASES = json.loads((CONTRACTS / "guided-semantic-fixtures.json").read_text())["cases"]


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


@pytest.mark.parametrize("case", GUIDE_SEMANTIC_CASES, ids=lambda case: case["name"])
def test_guide_semantic_fixture(case):
    from macpd.guides import guide_steps

    steps = [
        {
            "stepId": f"root-{root}",
            "text": f"Review branch {root}.",
            "children": [
                {"stepId": f"child-{root}-{child}", "text": f"Review child {child}."}
                for child in range(count)
            ],
        }
        for root, count in enumerate(case["childCounts"])
    ]
    if case["repeatChildIdAcrossBranches"]:
        steps[1]["children"][0]["stepId"] = steps[0]["children"][0]["stepId"]

    for fixture_name in ("message-post-walkthrough-two-levels", "message-drill-three-levels"):
        fixture = next(item for item in CASES if item["name"] == fixture_name)
        value = deepcopy(fixture["value"])
        value["body"]["guided"].update(mode="walkthrough", steps=steps)
        Draft202012Validator(SCHEMAS[fixture["schema"]]).validate(value)

    if case["valid"]:
        assert len(guide_steps(steps, mode="walkthrough")) == sum(case["childCounts"]) + len(steps)
    else:
        with pytest.raises(ValueError):
            guide_steps(steps, mode="walkthrough")


def test_installed_request_schemas_match_public_contract():
    from importlib.resources import files

    resource_root = files("macpd.api")
    resources = {path.name: path for path in resource_root.iterdir() if path.name.endswith(".json")}
    assert resources
    for name, path in resources.items():
        assert json.loads(path.read_bytes()) == SCHEMAS[Path(name).stem]
