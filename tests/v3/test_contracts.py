"""The normative MACP fixture corpus must have the same verdict on both runtimes."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts" / "v3"
# Schemas in subfolders are named by their path, such as process/initialize-request.
SCHEMAS = {
    path.relative_to(CONTRACTS / "schemas").with_suffix("").as_posix(): json.loads(path.read_text())
    for path in (CONTRACTS / "schemas").rglob("*.json")
}
CASES = [
    case
    for corpus in ("fixtures.json", "process-fixtures.json")
    for case in json.loads((CONTRACTS / corpus).read_text())
]
GUIDE_SEMANTIC_CASES = json.loads((CONTRACTS / "guided-semantic-fixtures.json").read_text())[
    "cases"
]


def test_complete_corpus():
    assert SCHEMAS and CASES
    assert len({case["name"] for case in CASES}) == len(CASES)
    assert {case["schema"] for case in CASES} == set(SCHEMAS)
    for name, schema in SCHEMAS.items():
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        Draft202012Validator.check_schema(schema)
        assert {case["valid"] for case in CASES if case["schema"] == name} == {True, False}


def test_process_schemas_share_definitions():
    """Each process schema is self-contained, so repeated definitions must stay identical."""
    process = {name: schema for name, schema in SCHEMAS.items() if name.startswith("process/")}
    assert process
    seen = {}
    for name, schema in sorted(process.items()) + [
        ("provider-manifest", SCHEMAS["provider-manifest"])
    ]:
        for definition, value in schema.get("$defs", {}).items():
            assert seen.setdefault(definition, (name, value))[1] == value, (definition, name)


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


@pytest.mark.parametrize("name", ["message-post", "history-page", "inbox-page"])
def test_embedded_guided_definitions_match_message_contract(name):
    message = SCHEMAS["message"]
    candidate = SCHEMAS[name]
    candidate_defs = candidate["$defs"]
    if name != "message-post":
        assert candidate_defs["message"] == {
            key: value for key, value in message.items() if key not in {"$schema", "$defs", "title"}
        }
        assert set(candidate_defs) - {"message", "entry"} == set(message["$defs"])
    for definition, value in message["$defs"].items():
        assert candidate_defs[definition] == value


@pytest.mark.parametrize("name", ["history-page", "inbox-page"])
@pytest.mark.parametrize("level", ["root", "child", "grandchild"])
def test_projection_contract_rejects_more_than_32_siblings(name, level):
    fixture = next(case for case in CASES if case["name"] == f"{name}-guided-three-levels")
    page = deepcopy(fixture["value"])
    message = page["messages"][-1] if name == "history-page" else page["entries"][0]["message"]
    step_lists = {"root": message["body"]["guided"]["steps"]}
    step_lists["child"] = step_lists["root"][0]["children"]
    step_lists["grandchild"] = step_lists["child"][0]["children"]
    siblings = step_lists[level]
    anchor = siblings[0]["anchor"]
    siblings[:] = [
        dict(stepId=f"bound-{index}", text="Review a step.", anchor=anchor) for index in range(32)
    ]
    validator = Draft202012Validator(SCHEMAS[name])
    validator.validate(page)
    siblings.append(dict(stepId="extra", text="Review one more step.", anchor=anchor))
    assert not validator.is_valid(page)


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
