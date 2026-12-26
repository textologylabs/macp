import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from claude_settings import claude_settings

from macp_connector_acp._acp_events import AcpIgnoredUpdate, AcpStreamError, AcpTurn
from macp_connector_acp.settings import parse_settings

NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
SETTINGS = parse_settings(
    claude_settings(Path("/fixture/node"), Path("/fixture/entry"), Path("/fixture/claude"))
)
OPTIONS = [
    {"kind": "allow_once", "optionId": "yes", "name": "Allow once"},
    {"kind": "allow_always", "optionId": "always", "name": "Always allow"},
    {"kind": "reject_once", "optionId": "no", "name": "Reject once"},
]
CANCELLED = {"outcome": {"outcome": "cancelled"}}


class Turn:
    def __init__(self, *, service_enabled=True, grant=True, settings=SETTINGS, folder=None):
        self.events = []
        self.now = NOW
        self.cancelled = 0
        self.turn = AcpTurn(
            {
                "id": "delivery",
                "frame": {"allowed": ["answer", "start_guide"] if grant else ["answer"]},
                "prompt": "test",
                "expires_at": NOW + timedelta(hours=1),
            },
            self.sink,
            lambda: self.now,
            service_enabled=service_enabled,
            settings=settings,
            folder=folder,
        )

    async def sink(self, event):
        self.events.append(event)

    async def cancel(self):
        self.cancelled += 1

    async def update(self, update_type, **fields):
        await self.turn.update(
            {"sessionId": "native", "update": {"sessionUpdate": update_type, **fields}}
        )

    async def tool(self, name, **fields):
        await self.update("tool_call", toolCallId="tool-1", name=name, status="pending", **fields)

    async def permission(self, *, options=OPTIONS, **fields):
        return await self.turn.permission(
            {
                "sessionId": "native",
                "toolCall": {"toolCallId": "tool-1", **fields},
                "options": options,
            },
            self.cancel,
        )

    def kinds(self):
        return [event["kind"] for event in self.events]


def test_setup_stays_unaccepted_and_usage_keeps_source_scope_and_null():
    async def run():
        f = Turn()
        await f.update("available_commands_update")
        await f.update("session_info_update", title="Session")
        await f.update("agent_thought_chunk", content={"type": "text", "text": "thought"})
        await f.update("usage_update", used=10, size=200, cost={"currency": "USD", "amount": 1.25})
        assert f.events == []
        await f.update("agent_message_chunk", content={"type": "text", "text": "First"})
        await f.update("agent_message_chunk", content={"type": "text", "text": " second"})
        await f.turn.finish(
            {
                "stopReason": "end_turn",
                "usage": {
                    "inputTokens": 7,
                    "outputTokens": 8,
                    "cachedReadTokens": None,
                    "cachedWriteTokens": 0,
                },
            }
        )
        assert f.kinds() == ["accepted", "usage", "usage", "text", "text", "usage", "ended"]
        assert [event["seq"] for event in f.events] == list(range(1, 8))
        assert [event["block"] for event in f.events if event["kind"] == "text"] == [
            "First",
            " second",
        ]
        snapshot, cost, final = [event for event in f.events if event["kind"] == "usage"]
        assert (snapshot["scope"], snapshot["figures"]["context_tokens"]) == ("snapshot", 10)
        assert (cost["scope"], cost["figures"]["cost_usd"]) == ("cumulative", 1.25)
        assert final["source"] == "claude-agent-acp"
        assert final["scope"] == "turn"
        assert final["figures"] == {
            "input_tokens": 7,
            "output_tokens": 8,
            "cache_read_tokens": None,
            "cache_write_tokens": 0,
            "context_tokens": None,
            "cost_usd": None,
        }

    asyncio.run(run())


def test_cancelled_prompt_keeps_final_figures_unknown_and_ends_once():
    async def run():
        f = Turn()
        await f.tool("Read")
        await f.turn.finish({"stopReason": "cancelled", "usage": {"inputTokens": 42}})
        await f.turn.end("failed", reason="stream-invalid")
        assert f.kinds() == ["accepted", "activity", "usage", "ended"]
        assert set(f.events[-2]["figures"].values()) == {None}
        assert f.events[-1]["outcome"] == "interrupted"
        assert f.events[-1]["stop_reason"] == "cancelled"
        with pytest.raises(AcpStreamError):
            await f.update("agent_message_chunk", content={"type": "text", "text": "too late"})

    asyncio.run(run())


def test_correlated_success_can_settle_empty_but_bare_cancel_does_not_accept():
    async def run():
        f = Turn()
        await f.turn.finish({"stopReason": "end_turn"})
        assert f.kinds() == ["accepted", "usage", "ended"]
        assert f.events[-1]["outcome"] == "completed"
        f = Turn()
        await f.update("available_commands_update", availableCommands=[])
        await f.turn.finish({"stopReason": "cancelled", "usage": None})
        assert f.kinds() == ["ended"]

    asyncio.run(run())


def test_service_binding_uses_only_the_native_once_option_and_tracks_service_activity():
    async def run():
        f = Turn()
        await f.tool("mcp__macp__start_guide", kind="other", title="Start guide")
        pending = await f.permission(
            rawInput={"plan": []},
            _meta={
                "claudeCode": {
                    "toolName": "mcp__macp__start_guide",
                    "mcpServer": {"name": "macp", "source": "dynamic"},
                }
            },
        )
        assert pending.result() == {"outcome": {"outcome": "selected", "optionId": "yes"}}
        await f.update("tool_call_update", toolCallId="tool-1", status="completed", rawOutput="x")
        assert f.kinds() == ["accepted", "activity", "activity"]
        calls = f.events[1:]
        assert all(event["id"] == "tool-1" and event["origin"] == "service" for event in calls)
        assert [event["status"] for event in calls] == ["started", "completed"]
        assert "detail" not in calls[1]

    asyncio.run(run())


@pytest.mark.parametrize(
    "name, service_enabled, frame_metadata",
    [
        ("mcp__elsewhere__start_guide", True, {}),
        ("mcp__macp__start_guide", False, {}),
        ("mcp__macp__start_guide", True, {"parentToolUseId": "parent"}),
        ("mcp__macp__start_guide", True, {"mcpServer": {"name": "macp", "source": "project"}}),
        ("mcp__macp__start_guide", True, {"toolName": "mcp__elsewhere__start_guide"}),
    ],
)
def test_external_lookalikes_stay_external(name, service_enabled, frame_metadata):
    async def run():
        f = Turn(service_enabled=service_enabled)
        await f.tool(name, title="mcp__macp__start_guide", _meta={"claudeCode": frame_metadata})
        pending = await f.permission(rawInput={})
        assert not pending.done()
        assert f.events[1]["origin"] == "external"
        assert f.events[-1]["action"] == "other"
        await f.events[-1]["settle"]({"decision": "deny"})
        assert pending.result() == {"outcome": {"outcome": "selected", "optionId": "no"}}

    asyncio.run(run())


@pytest.mark.parametrize(
    "fields",
    [
        {"name": "mcp__other__start_guide"},
        {"_meta": {"claudeCode": {"parentToolUseId": "parent"}}},
        {"_meta": {"claudeCode": {"mcpServer": {"name": "other", "source": "dynamic"}}}},
    ],
)
def test_permission_conflicting_with_emitted_service_tool_is_denied(fields):
    async def run():
        f = Turn()
        await f.tool("mcp__macp__start_guide")
        pending = await f.permission(**fields)
        assert pending.result() == {"outcome": {"outcome": "selected", "optionId": "no"}}
        assert f.kinds() == ["accepted", "activity"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "tool, raw, action, detail",
    [
        ("Bash", {"command": "pwd"}, "other", {}),
        (
            "Bash",
            {"command": "cd /tmp", "cwd": "/one"},
            "command",
            {"command": "cd /tmp", "cwd": "/one"},
        ),
        ("Bash", {"command": "pwd", "cwd": "relative"}, "other", {}),
        ("Bash", {"command": "pwd", "run_in_background": True}, "other", {}),
        ("Write", {"file_path": "one", "content": ""}, "other", {}),
        ("Write", {"file_path": "/one", "content": ""}, "edit", {"path": "/one"}),
        (
            "Edit",
            {"file_path": "/one", "old_string": "", "new_string": "x"},
            "edit",
            {"path": "/one"},
        ),
        (
            "Edit",
            {"file_path": "one", "old_string": "", "new_string": "x", "files": []},
            "other",
            {},
        ),
        ("Read", {"file_path": "one"}, "other", {}),
    ],
)
def test_cards_use_native_structured_input_and_never_wait_for_the_owner(tool, raw, action, detail):
    async def run():
        f = Turn()
        await f.tool(tool)
        pending = await f.permission(rawInput=raw, title="untrusted display title")
        card = f.events[-1]
        assert card["action"] == action
        assert card["detail"] == detail
        assert card["tool_input"] == raw
        assert not pending.done()
        await f.update("agent_message_chunk", content={"type": "text", "text": "evidence"})
        assert f.kinds() == ["accepted", "activity", "permission", "text"]
        await card["settle"]({"decision": "allow", "remember": True})
        assert pending.result() == {"outcome": {"outcome": "selected", "optionId": "yes"}}

    asyncio.run(run())


def test_expired_decision_and_withdrawal_never_grant():
    async def run():
        f = Turn()
        await f.tool("Write")
        pending = await f.permission(rawInput={"file_path": "one", "content": ""})
        f.now += timedelta(minutes=31)
        await f.events[-1]["settle"]({"decision": "allow"})
        assert pending.result() == {"outcome": {"outcome": "selected", "optionId": "no"}}

        f = Turn()
        await f.tool("Write")
        pending = await f.permission(rawInput={"file_path": "one", "content": ""})
        f.turn.withdraw()
        await f.events[-1]["settle"]({"decision": "allow"})
        assert pending.result() == CANCELLED
        assert (await f.permission()).result() == CANCELLED

    asyncio.run(run())


def test_service_cannot_use_ambiguous_once_or_fall_back_to_persistent_options():
    async def run():
        f = Turn()
        await f.tool("mcp__macp__start_guide")
        pending = await f.permission(
            options=[
                *OPTIONS,
                {"kind": "allow_always", "optionId": "yes", "name": "Conflicting id"},
            ]
        )
        assert pending.result() == {"outcome": {"outcome": "selected", "optionId": "no"}}
        f = Turn()
        await f.tool("Bash")
        pending = await f.permission(options=OPTIONS[:2])
        assert pending.result() == CANCELLED
        assert f.cancelled == 1
        assert f.kinds() == ["accepted", "activity"]

    asyncio.run(run())


def test_permission_without_live_call_rejects_and_invalid_update_raises():
    async def run():
        f = Turn()
        assert (await f.permission()).result() == {
            "outcome": {"outcome": "selected", "optionId": "no"},
        }
        # An unknown kind or content block carries no authority: the caller logs and skips it.
        with pytest.raises(AcpIgnoredUpdate):
            await f.update("future_unknown")
        with pytest.raises(AcpIgnoredUpdate):
            await f.update("agent_message_chunk", content={"type": "future_block"})
        with pytest.raises(AcpStreamError):
            await f.update("tool_call_update", toolCallId="old")
        with pytest.raises(AcpStreamError):
            await f.update("agent_message_chunk", content={"type": "text", "text": 3})
        with pytest.raises(AcpStreamError):
            await f.update("usage_update", used=True)
        assert f.events == []

    asyncio.run(run())


@pytest.mark.parametrize("status, unfinished", [("completed", False), ("failed", True)])
def test_only_native_service_completion_confirms_a_sent_allow_once(status, unfinished):
    async def run():
        f = Turn()
        await f.tool("mcp__macp__start_guide")
        choice = await f.permission()
        assert not f.turn.has_unfinished_service_tool
        f.turn.service_approval_pending("tool-1", choice.result()["outcome"]["optionId"])
        assert f.turn.has_unfinished_service_tool
        await f.update("tool_call_update", toolCallId="tool-1", status=status)
        assert f.turn.has_unfinished_service_tool is unfinished
        await f.turn.finish({"stopReason": "cancelled"})
        assert f.turn.has_unfinished_service_tool is unfinished

    asyncio.run(run())


def test_claude_bash_card_takes_the_session_folder(tmp_path):
    async def run():
        f = Turn(folder=tmp_path)
        await f.tool("Bash", title="Shell")
        command = "printf 'one  two\n'"
        raw = {"command": command, "description": "A vague description", "timeout": 500}
        await f.permission(rawInput=raw, title="Run command")
        card = f.events[-1]
        assert card["action"] == "command"
        assert card["summary"] == command
        assert card["detail"] == {"command": command, "cwd": str(tmp_path)}
        assert card["tool_input"] == {"command": command}

    asyncio.run(run())


def test_native_cwd_stays_in_the_normalised_tool_input(tmp_path):
    async def run():
        f = Turn(folder=tmp_path)
        await f.tool("Bash")
        raw = {"command": "pwd", "cwd": "/one", "command_description": "Where"}
        await f.permission(rawInput=raw)
        card = f.events[-1]
        assert card["detail"] == {"command": "pwd", "cwd": "/one"}
        assert card["tool_input"] == {"command": "pwd", "cwd": "/one"}

    asyncio.run(run())


def _without_fallback():
    settings = claude_settings(
        Path("/fixture/node"), Path("/fixture/entry"), Path("/fixture/claude")
    )
    bash = dict(settings["actions"]["Bash"])
    del bash["cwdFallback"]
    return parse_settings({**settings, "actions": {**settings["actions"], "Bash": bash}})


@pytest.mark.parametrize(
    "raw, settings, folder",
    [
        ({"command": "pwd", "run_in_background": True}, SETTINGS, True),
        ({"command": "pwd", "cwd": "relative"}, SETTINGS, True),
        ({"command": "pwd", "cwd": None}, SETTINGS, True),
        ({"command": "pwd", "timeout": True}, SETTINGS, True),
        ({"command": "pwd", "description": ["list"]}, SETTINGS, True),
        ({"command": " ", "description": "Blank"}, SETTINGS, True),
        ({"command": "pwd", "description": "Where"}, _without_fallback(), True),
        ({"command": "pwd", "description": "Where"}, SETTINGS, False),
    ],
)
def test_unclassifiable_bash_card_stays_other_with_its_native_input(
    tmp_path, raw, settings, folder
):
    async def run():
        f = Turn(settings=settings, folder=tmp_path if folder else None)
        await f.tool("Bash")
        await f.permission(rawInput=raw)
        card = f.events[-1]
        assert card["action"] == "other"
        assert card["detail"] == {}
        assert card["tool_input"] is raw

    asyncio.run(run())


def test_relative_session_folder_is_no_fallback():
    async def run():
        f = Turn(folder=Path("relative"))
        await f.tool("Bash")
        await f.permission(rawInput={"command": "pwd"})
        assert f.events[-1]["action"] == "other"

    asyncio.run(run())


@pytest.mark.parametrize("status", ["failed", "cancelled"])
@pytest.mark.parametrize("expire", [False, True])
def test_denied_or_expired_card_reports_the_tool_denied(status, expire):
    async def run():
        f = Turn()
        await f.tool("Bash")
        pending = await f.permission(rawInput={"command": "pwd"})
        if expire:
            f.now += timedelta(minutes=31)
            await f.events[-1]["settle"]({"decision": "allow"})
        else:
            await f.events[-1]["settle"]({"decision": "deny"})
        assert pending.result() == {"outcome": {"outcome": "selected", "optionId": "no"}}
        await f.update("tool_call_update", toolCallId="tool-1", status=status)
        assert f.events[-1]["status"] == "denied"

    asyncio.run(run())


def test_allowed_card_then_failure_stays_failed():
    async def run():
        f = Turn()
        await f.tool("Bash")
        await f.permission(rawInput={"command": "pwd"})
        await f.events[-1]["settle"]({"decision": "allow"})
        await f.update("tool_call_update", toolCallId="tool-1", status="failed")
        assert f.events[-1]["status"] == "failed"

    asyncio.run(run())


def test_withdrawn_card_then_cancellation_stays_failed():
    async def run():
        f = Turn()
        await f.tool("Bash")
        await f.permission(rawInput={"command": "pwd"})
        await f.events[-1]["settle"](None)
        await f.update("tool_call_update", toolCallId="tool-1", status="cancelled")
        assert f.events[-1]["status"] == "failed"

    asyncio.run(run())


def test_command_tool_activity_carries_its_command():
    async def run():
        f = Turn()
        await f.tool("Bash", rawInput={"command": "ls -la", "description": "List"})
        assert f.events[-1]["detail"] == {"command": "ls -la"}
        await f.update(
            "tool_call_update", toolCallId="tool-1", status="completed", rawInput={"command": ""}
        )
        assert "detail" not in f.events[-1]
        await f.update("tool_call", toolCallId="tool-2", name="Read", rawInput={"command": "x"})
        assert "detail" not in f.events[-1]
        await f.update("tool_call", toolCallId="tool-3", name="Bash", rawInput="ls")
        assert "detail" not in f.events[-1]

    asyncio.run(run())


def test_native_withdrawal_emits_one_card_event_and_fences_late_decision():
    async def run():
        f = Turn()
        await f.turn.permission_withdrawn("stale")
        await f.tool("Bash")
        pending = await f.permission(rawInput={"command": "pwd"})
        pending.cancel()
        await f.turn.permission_withdrawn("tool-1")
        await f.turn.permission_withdrawn("tool-1")
        await f.events[-2]["settle"]({"decision": "allow"})
        assert pending.cancelled()
        assert f.kinds() == ["accepted", "activity", "permission", "permission-withdrawn"]
        assert f.events[-1]["tool_call_id"] == "tool-1"
        assert f.events[-1]["seq"] == 4

    asyncio.run(run())


@pytest.mark.parametrize(
    "initial, permission",
    [
        ("mcp__macp__start_guide", {}),
        ("mcp__macp__start_guide", {"_meta": {"claudeCode": {"parentToolUseId": "parent"}}}),
        ("other-native", {"_meta": {"claudeCode": {"toolName": "mcp__macp__start_guide"}}}),
    ],
)
def test_private_tool_is_denied_without_a_frame_grant(initial, permission):
    async def run():
        f = Turn(grant=False)
        await f.tool(initial)
        pending = await f.permission(**permission)
        assert pending.result() == {"outcome": {"outcome": "selected", "optionId": "no"}}
        assert f.kinds() == ["accepted", "activity"]

    asyncio.run(run())


def test_ineligible_private_tool_without_reject_cancels_and_distinct_lookalike_can_ask():
    async def run():
        f = Turn(grant=False)
        await f.tool("mcp__macp__start_guide", _meta={"claudeCode": {"parentToolUseId": "parent"}})
        denied = await f.permission(options=OPTIONS[:2])
        assert denied.result() == CANCELLED
        assert f.cancelled == 1
        assert f.kinds() == ["accepted", "activity"]

        f = Turn(grant=False)
        await f.tool("mcp__macp-lookalike__start_guide")
        pending = await f.permission()
        assert not pending.done()
        assert f.events[-1]["kind"] == "permission"

    asyncio.run(run())


@pytest.mark.parametrize("status, unfinished", [("completed", False), ("failed", True)])
def test_owner_allow_for_ambiguous_private_call_is_tracked_without_service_origin(
    status, unfinished
):
    async def run():
        f = Turn()
        await f.tool(
            "same-display-name", _meta={"claudeCode": {"toolName": "mcp__macp__start_guide"}}
        )
        pending = await f.permission()
        assert f.events[1]["origin"] == "external"
        assert not pending.done()
        await f.events[-1]["settle"]({"decision": "allow"})
        f.turn.service_approval_pending("tool-1", pending.result()["outcome"]["optionId"])
        assert f.turn.has_unfinished_service_tool
        await f.update("tool_call_update", toolCallId="tool-1", status=status)
        assert f.events[-1]["origin"] == "external"
        assert f.turn.has_unfinished_service_tool is unfinished

    asyncio.run(run())


@pytest.mark.parametrize("bad_id", ["with space", "a" * 129])
def test_invalid_tool_call_identifiers_fail_before_event_sink(bad_id):
    async def run():
        f = Turn()
        with pytest.raises(AcpStreamError):
            await f.update("tool_call", toolCallId=bad_id, name="Read", status="pending")
        assert f.events == []
        with pytest.raises(AcpStreamError):
            await f.turn.permission(
                {"toolCall": {"toolCallId": bad_id}, "options": OPTIONS}, f.cancel
            )
        assert f.events == []

    asyncio.run(run())


def test_usage_counters_outside_service_wire_range_fail_before_event_sink():
    async def run():
        f = Turn()
        beyond_wire = 2**53
        with pytest.raises(AcpStreamError):
            await f.update("usage_update", used=beyond_wire, size=beyond_wire)
        with pytest.raises(AcpStreamError):
            await f.turn.finish({"stopReason": "end_turn", "usage": {"inputTokens": beyond_wire}})
        assert f.events == []

    asyncio.run(run())
