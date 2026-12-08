"""Expected connector transitions, independent of the machine-readable tables."""

import json
from itertools import product
from pathlib import Path
from typing import get_args, get_type_hints

from macpd.agentops import AgentOperation, AgentOpError, AnswerInput, GuideSource, StartGuideInput
from macpd.sessions.adapter import (
    ActionKind,
    Ended,
    PermissionDecision,
    RawUsage,
    ReasonCode,
    SessionState,
    TurnEvent,
    Usage,
)

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts" / "v3"

PRE_ACCEPTANCE_TERMINALS = {"failed", "expired", "cancelled"}
ACCEPTED_TERMINALS = PRE_ACCEPTANCE_TERMINALS | {"declined", "resolved"}
DELIVERY_TERMINALS = ACCEPTED_TERMINALS | {"answered"}
DELIVERY_EDGES = {
    "pending": PRE_ACCEPTANCE_TERMINALS | {"held", "queued"},
    "held": PRE_ACCEPTANCE_TERMINALS | {"pending"},
    "queued": PRE_ACCEPTANCE_TERMINALS | {"delivered"},
    "delivered": ACCEPTED_TERMINALS | {"read"},
    "read": DELIVERY_TERMINALS,
}

MANAGED_EXITS = {"blocked", "stopped", "lost"}
MANAGED_EDGES = {
    "ready": MANAGED_EXITS | {"working"},
    "working": MANAGED_EXITS | {"ready", "waiting-permission"},
    "waiting-permission": MANAGED_EXITS | {"working", "ready"},
    "blocked": {"ready", "stopped", "lost"},
}

ATTACHED_EXITS = {"closed", "blocked", "stopped", "lost"}
ATTACHED_EDGES = {
    "pairing": ATTACHED_EXITS | {"ready", "away"},
    "ready": ATTACHED_EXITS | {"working", "away"},
    "working": ATTACHED_EXITS | {"ready", "away"},
    "away": ATTACHED_EXITS | {"ready", "working"},
    "closed": {"ready", "away", "blocked", "stopped", "lost"},
    "blocked": {"pairing", "ready", "away", "closed", "stopped", "lost"},
}
SESSION_STATES = set(MANAGED_EDGES) | set(ATTACHED_EDGES) | {"stopped", "lost"}


def load_table(name):
    return json.loads((CONTRACTS / f"{name}-transitions.json").read_text())


def test_delivery_transition_pairs():
    states = load_table("delivery")["states"]
    assert set(states) == set(DELIVERY_EDGES) | DELIVERY_TERMINALS
    for source in states:
        actual = states[source]["next"]
        assert len(set(actual)) == len(actual)
        assert set(actual) <= set(states)
    for source, target in product(states, repeat=2):
        assert (target in states[source]["next"]) == (
            target in DELIVERY_EDGES.get(source, set())
        ), (source, target)


def test_delivery_admission_terminal_facts_and_ordinals():
    table = load_table("delivery")
    assert table["initial"] == "pending"
    assert table["slot"] == {
        "acquireOnEntry": "queued",
        "perSessionLimit": 1,
        "managedGlobalLimit": 3,
        "owningStates": ["queued", "delivered", "read"],
        "releaseOnTerminal": True,
        "attachedStallReleasesWithoutTransition": True,
    }
    assert table["factOrdinals"] == {"delivery": 0, "firstItem": 1, "nullable": False}
    assert table["completedWithoutReply"] == {
        "state": "failed",
        "reason": "no-reply",
        "retainRequestForManualRetry": True,
        "preserveSideEffectEvidence": True,
    }
    assert table["interruption"] == {"state": "cancelled", "reason": "interrupted"}
    assert table["appQuit"] == {
        "queuedAfterHandoff": True,
        "preserveBeforeHandoff": ["pending", "held", "queued"],
        "managedAfterHandoff": {"state": "failed", "reason": "app-quit"},
    }
    assert table["guards"] == {
        "held": {
            "managed": ["outstanding", "slot", "blocked", "agent-budget"],
            "attached": ["outstanding", "blocked", "agent-budget"],
        },
        "answered": {"kinds": ["request"], "requiresCommittedReply": True},
        "declined": {"adapters": ["attached"]},
        "resolved": {
            "kinds": ["pair", "approval", "decision"],
            "requiresCommittedDisposition": True,
        },
        "expiredAfterAcceptance": {"adapters": ["attached"], "requiresReleasedSlot": True},
    }
    assert {
        state: row["terminalFact"]
        for state, row in table["states"].items()
        if "terminalFact" in row
    } == {state: state for state in DELIVERY_TERMINALS}


def test_session_transition_pairs():
    states = load_table("session")["states"]
    assert set(states) == SESSION_STATES == set(get_args(SessionState))
    for kind, expected_edges in (("managed", MANAGED_EDGES), ("attached", ATTACHED_EDGES)):
        for source in states:
            actual = states[source][kind]
            assert len(set(actual)) == len(actual)
            assert set(actual) <= SESSION_STATES
        for source, target in product(states, repeat=2):
            assert (target in states[source][kind]) == (
                target in expected_edges.get(source, set())
            ), (kind, source, target)


def test_session_initial_and_terminal_rules():
    table = load_table("session")
    assert table["initial"] == {
        "managed": {"checkPassed": "ready", "checkFailed": "blocked"},
        "attached": {"consentPending": "pairing"},
    }
    assert set(table["terminal"]) == {"stopped", "lost"}
    assert table["guards"] == {
        "managedReadyRequiresCheck": True,
        "managedWaitingRequiresActiveDeliveryAndOpenPermission": True,
        "managedExitTurnRequiresTerminalDelivery": True,
        "attachedReadyRequiresConsentAndListening": True,
        "attachedWorkingRequiresConsentAndUnresolvedAcceptedDelivery": True,
    }


def load_schema(name):
    return json.loads((CONTRACTS / "schemas" / f"{name}.json").read_text())


def test_wire_state_and_fact_vocabularies_match_tables():
    session = load_schema("session")
    delivery = load_schema("delivery-page")["properties"]["deliveries"]["items"]["properties"]
    states = set(load_table("delivery")["states"])
    held_reasons = load_table("delivery")["guards"]["held"]
    assert set(session["properties"]["state"]["enum"]) == SESSION_STATES
    assert set(session["properties"]["open"]["items"]["properties"]["state"]["enum"]) == states
    assert set(delivery["state"]["enum"]) == states
    assert set(session["properties"]["open"]["items"]["properties"]["heldReason"]["enum"]) == set(
        held_reasons["managed"] + held_reasons["attached"]
    )
    assert set(delivery["heldReason"]["enum"]) == set(
        held_reasons["managed"] + held_reasons["attached"]
    )
    assert set(delivery["facts"]["items"]["properties"]["fact"]["enum"]) >= DELIVERY_TERMINALS
    assert delivery["facts"]["items"]["properties"]["ordinal"]["type"] == "integer"


def test_wire_event_and_operation_vocabularies_match_interfaces():
    event = load_schema("turn-event")
    definitions = event["$defs"]
    kinds = {get_args(get_type_hints(variant)["kind"])[0] for variant in get_args(TurnEvent)}
    assert set(event["properties"]["kind"]["enum"]) == kinds
    reasons = set(get_args(ReasonCode))
    for schema in (event, load_schema("session"), load_schema("delivery-page")):
        assert set(schema["$defs"]["reason"]["enum"]) == reasons
    assert set(definitions["ended"]["properties"]["outcome"]["enum"]) == set(
        get_args(get_type_hints(Ended)["outcome"])
    )
    usage = definitions["usage"]["properties"]
    assert set(usage["scope"]["enum"]) == set(get_args(get_type_hints(Usage)["scope"]))
    assert set(usage["figures"]["required"]) == {
        "inputTokens",
        "outputTokens",
        "cacheReadTokens",
        "cacheWriteTokens",
        "contextTokens",
        "costUsd",
    }
    assert set(get_type_hints(RawUsage)) == {
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "context_tokens",
        "cost_usd",
    }

    permission = load_schema("permission-request")["properties"]
    assert set(permission["action"]["properties"]["kind"]["enum"]) == set(get_args(ActionKind))
    decision = load_schema("permission-decision")["properties"]
    assert set(decision["decision"]["enum"]) == set(
        get_args(get_type_hints(PermissionDecision)["decision"])
    )

    operation = load_schema("agent-op")
    assert set(operation["properties"]["op"]["enum"]) == set(get_args(AgentOperation))
    assert set(load_schema("frame")["properties"]["allowed"]["items"]["enum"]) == set(
        get_args(AgentOperation)
    )
    assert set(operation["$defs"]["errorCode"]["enum"]) == set(get_args(AgentOpError))
    assert set(operation["$defs"]["guideSource"]["required"]) == set(get_type_hints(GuideSource))
    inputs = {"answer": AnswerInput, "start_guide": StartGuideInput}
    for rule in operation["allOf"]:
        name = rule["if"]["properties"]["op"]["const"]
        fields = rule["then"]["properties"]["input"]["properties"]
        assert set(fields) == set(get_type_hints(inputs[name]))
