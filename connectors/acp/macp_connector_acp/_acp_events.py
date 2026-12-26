"""Translate an ACP v1 session stream into serial managed-turn evidence."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePath
from typing import Any, Literal, TypedDict

from macpd.sessions.adapter import (
    Accepted,
    ActionDetail,
    ActionKind,
    Activity,
    Delivery,
    Ended,
    EventEnvelope,
    EventSink,
    Permission,
    PermissionDecision,
    PermissionWithdrawn,
    RawUsage,
    ReasonCode,
    Text,
    Usage,
)
from macpd.sessions.limits import PERMISSION_TIMEOUT
from macpd.store.wire import IDENTIFIER, MAX_INTEGER

from .settings import AcpSettings, ActionRule, ToolMeta


class AcpStreamError(ValueError):
    """A native frame cannot safely be interpreted."""


class AcpIgnoredUpdate(Exception):
    """A well-formed update of a kind this connector does not know. It carries no
    authority, so the turn goes on without it."""


class PermissionOutcome(TypedDict):
    outcome: Literal["selected", "cancelled"]


class SelectedOption(PermissionOutcome):
    optionId: str


class PermissionResult(TypedDict):
    outcome: PermissionOutcome


_SETUP = {
    "available_commands_update": ("availableCommands", list),
    "config_option_update": ("configOptions", list),
    "current_mode_update": ("currentModeId", str),
    "session_info_update": ("title", str),
    "plan": ("entries", list),
    "notice": ("title", str),
    "compaction": ("status", str),
}
_CHUNKS = {
    "agent_message_chunk",
    "agent_thought_chunk",
    "user_message_chunk",
    "compaction_summary_chunk",
}
_TOOL_KINDS = {
    "read",
    "edit",
    "delete",
    "move",
    "search",
    "execute",
    "think",
    "fetch",
    "switch_mode",
    "other",
}
_TOOL_STATUS: dict[str, Literal["started", "completed", "failed", "denied"]] = {
    "pending": "started",
    "in_progress": "started",
    "completed": "completed",
    "failed": "failed",
    "cancelled": "failed",
}
_OPTIONS = {"allow_once", "reject_once", "allow_always", "reject_always"}
UsageScope = Literal["turn", "snapshot", "cumulative"]
_STOP: dict[str, tuple[Literal["completed", "failed", "interrupted"], ReasonCode | None]] = {
    "end_turn": ("completed", None),
    "max_tokens": ("failed", "context-limit"),
    "max_turn_requests": ("failed", "budget"),
    "refusal": ("failed", "no-reply"),
    "cancelled": ("interrupted", "interrupted"),
}


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AcpStreamError("Expected an ACP object")
    return value


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or any(ord(char) < 32 for char in value):
        raise AcpStreamError("Expected an ACP identifier")
    return value


def _tool_call_id(value: object) -> str:
    if not isinstance(value, str) or IDENTIFIER.fullmatch(value) is None:
        raise AcpStreamError("Invalid ACP tool call identifier")
    return value


def _counter(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= MAX_INTEGER:
        raise AcpStreamError("Invalid ACP usage counter")
    return value


def _money(value: object) -> float | None:
    if value is None:
        return None
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not 0 <= value < float("inf")
    ):
        raise AcpStreamError("Invalid ACP usage cost")
    return float(value)


def _figures(**values: Any) -> RawUsage:
    return {
        "input_tokens": values.get("input_tokens"),
        "output_tokens": values.get("output_tokens"),
        "cache_read_tokens": values.get("cache_read_tokens"),
        "cache_write_tokens": values.get("cache_write_tokens"),
        "context_tokens": values.get("context_tokens"),
        "cost_usd": values.get("cost_usd"),
    }


def _tool_meta(frame: dict[str, Any], tool_meta: ToolMeta | None) -> dict[str, Any]:
    meta = frame.get("_meta")
    if meta is None or tool_meta is None:
        return {}
    native = _object(meta).get(tool_meta.key)
    return {} if native is None else _object(native)


def _tool_identity(frame: dict[str, Any], settings: AcpSettings) -> tuple[str | None, bool, bool]:
    meta = _tool_meta(frame, settings.tool_meta)
    name, alternate = frame.get("name"), meta.get("toolName")
    if name is not None:
        name = _identifier(name)
    if alternate is not None:
        alternate = _identifier(alternate)
    conflict = name is not None and alternate is not None and name != alternate
    service = settings.service_tool
    return name or alternate, conflict, service is not None and service in (name, alternate)


def _mcp_binding(frame: dict[str, Any], tool_meta: ToolMeta | None) -> bool:
    meta = _tool_meta(frame, tool_meta)
    if any(
        meta.get(key) is not None or frame.get(key) is not None
        for key in ("parentToolUseId", "subagentId", "agentId")
    ):
        return False
    server = meta.get("mcpServer")
    if server is None:
        return True
    server = _object(server)
    # The configured source marks servers supplied by the session/new descriptor.
    assert tool_meta is not None
    return server.get("name") == "macp" and server.get("source") == tool_meta.server_source


def _once_options(value: object) -> tuple[str | None, str | None]:
    if not isinstance(value, list):
        raise AcpStreamError("Invalid ACP permission options")
    options: list[tuple[str, str]] = []
    for item in value:
        option = _object(item)
        kind = _identifier(option.get("kind"))
        if kind not in _OPTIONS or not isinstance(option.get("name"), str):
            raise AcpStreamError("Invalid ACP permission option")
        options.append((kind, _identifier(option.get("optionId"))))

    def unique(kind: str) -> str | None:
        matches = [value for option_kind, value in options if option_kind == kind]
        if len(matches) == 1 and sum(value == matches[0] for _, value in options) == 1:
            return matches[0]
        return None

    return unique("allow_once"), unique("reject_once")


def _selected(option_id: str) -> PermissionResult:
    selection: SelectedOption = {"outcome": "selected", "optionId": option_id}
    return {"outcome": selection}


def _cancelled() -> PermissionResult:
    return {"outcome": {"outcome": "cancelled"}}


def _text(value: str) -> bool:
    return bool(value.strip()) and "\0" not in value


def _extra(value: object) -> bool:
    return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def _classify(
    tool: str,
    value: dict[str, Any],
    actions: Mapping[str, ActionRule],
    folder: Path | None = None,
) -> tuple[ActionKind, ActionDetail]:
    rule = actions.get(tool)
    # The shell can change directories across calls; the session folder
    # stands in for a missing native working directory only when the rule
    # says the agent returns there after each command.
    if rule is not None and rule.action == "command":
        assert rule.command is not None and rule.cwd is not None
        extras = set(rule.extras)
        if set(value) <= {rule.command, rule.cwd} | extras and all(
            _extra(value[name]) for name in extras & set(value)
        ):
            command = value.get(rule.command)
            directory = value.get(rule.cwd)
            if (
                rule.cwd not in value
                and rule.cwd_fallback == "session"
                and folder is not None
                and folder.is_absolute()
            ):
                directory = str(folder)
            if (
                isinstance(command, str)
                and _text(command)
                and isinstance(directory, str)
                and _text(directory)
                and PurePath(directory).is_absolute()
            ):
                return "command", {"command": command, "cwd": directory}
    if rule is not None and rule.action == "edit":
        assert rule.path is not None
        required, optional = set(rule.strings), set(rule.flags)
        path = value.get(rule.path)
        if (
            isinstance(path, str)
            and _text(path)
            and PurePath(path).is_absolute()
            and set(value) <= required | optional | {rule.path}
            and all(isinstance(value.get(field), str) for field in required)
            and all(flag not in value or isinstance(value[flag], bool) for flag in optional)
        ):
            return "edit", {"path": path}
    return "other", {}


@dataclass
class _ToolCall:
    name: str | None
    origin: Literal["service", "external"]
    title: str | None
    tool_kind: str | None
    status: str | None
    trusted: bool
    possibly_service: bool


class AcpTurn:
    """A single correlated prompt. The reader serializes updates and settlement."""

    def __init__(
        self,
        delivery: Delivery,
        sink: EventSink,
        now: Callable[[], datetime],
        *,
        service_enabled: bool,
        settings: AcpSettings,
        folder: Path | None = None,
    ) -> None:
        self.delivery = delivery
        self.sink = sink
        self.now = now
        self.service_enabled = service_enabled
        self.settings = settings
        self.folder = folder
        allowed = delivery["frame"].get("allowed")
        self._guide_granted = isinstance(allowed, (list, tuple)) and "start_guide" in allowed
        self.sequence = 0
        self.ended = False
        self._withdrawn = False
        self._tools: dict[str, _ToolCall] = {}
        self._permission_ids: set[str] = set()
        self._service_approvals: dict[str, str] = {}
        self._unfinished_service_tools: set[str] = set()
        self._pending: set[asyncio.Future[PermissionResult]] = set()
        self._external_cards: set[str] = set()
        # Calls whose card ended in reject because the owner denied it or it expired.
        self._denied: set[str] = set()
        self._early_usage: dict[UsageScope, RawUsage] = {}

    def _envelope(self) -> EventEnvelope:
        self.sequence += 1
        return {"delivery_id": self.delivery["id"], "seq": self.sequence, "at": self.now()}

    async def _accept(self) -> None:
        if self.sequence:
            return
        envelope = self._envelope()
        event = Accepted(**envelope, kind="accepted", evidence="delivered")
        await self.sink(event)
        for scope, figures in self._early_usage.items():
            await self._usage(scope, figures)
        self._early_usage.clear()

    async def _usage(self, scope: UsageScope, figures: RawUsage) -> None:
        if not self.sequence:
            self._early_usage[scope] = figures
            return
        event: Usage = {
            **self._envelope(),
            "kind": "usage",
            "figures": figures,
            "source": self.settings.usage_source,
            "scope": scope,
        }
        await self.sink(event)

    async def update(self, params: object) -> None:
        if self.ended:
            raise AcpStreamError("ACP update after prompt settlement")
        update = _object(_object(params).get("update"))
        kind = _identifier(update.get("sessionUpdate"))
        if kind in _SETUP:
            name, shape = _SETUP[kind]
            if update.get(name) is not None and not isinstance(update[name], shape):
                raise AcpStreamError("Invalid ACP setup update")
        elif kind in _CHUNKS:
            content = _object(update.get("content"))
            content_type = _identifier(content.get("type"))
            if content_type == "text":
                block = content.get("text")
                if not isinstance(block, str):
                    raise AcpStreamError("Invalid ACP text chunk")
                if kind == "agent_message_chunk" and block:
                    await self._accept()
                    event: Text = {**self._envelope(), "kind": "text", "block": block}
                    await self.sink(event)
            elif content_type not in {"image", "audio", "resource", "resource_link"}:
                raise AcpIgnoredUpdate("Unknown ACP content block")
        elif kind in {"tool_call", "tool_call_update"}:
            await self._tool_update(update, initial=kind == "tool_call")
        elif kind == "usage_update":
            await self._usage_update(update)
        else:
            raise AcpIgnoredUpdate("Unknown ACP session update")

    async def _tool_update(self, update: dict[str, Any], *, initial: bool) -> None:
        call_id = _tool_call_id(update.get("toolCallId"))
        previous = self._tools.get(call_id)
        if initial == (previous is not None):
            raise AcpStreamError("Unmatched ACP tool call")
        title, tool_kind, status = update.get("title"), update.get("kind"), update.get("status")
        if title is not None and not isinstance(title, str):
            raise AcpStreamError("Invalid ACP tool title")
        if tool_kind is not None and _identifier(tool_kind) not in _TOOL_KINDS:
            raise AcpStreamError("Invalid ACP tool kind")
        if status is not None and _identifier(status) not in _TOOL_STATUS:
            raise AcpStreamError("Invalid ACP tool status")
        name, conflict, possibly_service = _tool_identity(update, self.settings)
        trusted = not conflict and _mcp_binding(update, self.settings.tool_meta)
        origin: Literal["service", "external"]
        if previous is None:
            service = self.settings.service_tool
            origin = (
                "service"
                if self.service_enabled and trusted and service is not None and name == service
                else "external"
            )
        else:
            origin = previous.origin
            if name is not None and previous.name is not None and name != previous.name:
                trusted = False
            if origin == "service" and not trusted:
                raise AcpStreamError("Conflicting ACP service tool identity")
            trusted = previous.trusted and trusted
            possibly_service = possibly_service or previous.possibly_service
        self._tools[call_id] = _ToolCall(
            name or (previous.name if previous else None),
            origin,
            title if title is not None else previous.title if previous else None,
            tool_kind or (previous.tool_kind if previous else None),
            status or (previous.status if previous else None),
            trusted,
            possibly_service,
        )
        if status == "completed":
            self._unfinished_service_tools.discard(call_id)
        if not initial and title is None and tool_kind is None and status is None:
            return
        await self._accept()
        envelope = self._envelope()
        event: Activity = {
            "delivery_id": envelope["delivery_id"],
            "seq": envelope["seq"],
            "at": envelope["at"],
            "kind": "activity",
            "id": call_id,
            "origin": origin,
        }
        if title is not None:
            event["title"] = title
        if tool_kind is not None:
            event["tool_kind"] = tool_kind
        rule = self.settings.actions.get(self._tools[call_id].name or "")
        raw = update.get("rawInput")
        if rule is not None and rule.action == "command" and isinstance(raw, dict):
            assert rule.command is not None
            command = raw.get(rule.command)
            if isinstance(command, str) and _text(command):
                event["detail"] = {"command": command}
        if status is not None:
            event["status"] = _TOOL_STATUS[status]
            if status in {"failed", "cancelled"} and call_id in self._denied:
                event["status"] = "denied"
        await self.sink(event)

    async def _usage_update(self, update: dict[str, Any]) -> None:
        context = _counter(update.get("used"))
        _counter(update.get("size"))
        raw_cost = update.get("cost")
        usage_cost = None
        if raw_cost is not None:
            cost = _object(raw_cost)
            currency = _identifier(cost.get("currency"))
            usage_cost = _money(cost.get("amount"))
            if currency != "USD":
                usage_cost = None
        if "used" in update:
            await self._usage("snapshot", _figures(context_tokens=context))
        if "cost" in update:
            await self._usage("cumulative", _figures(cost_usd=usage_cost))

    async def permission(
        self,
        params: object,
        cancel: Callable[[], Awaitable[object]],
    ) -> asyncio.Future[PermissionResult]:
        result: asyncio.Future[PermissionResult] = asyncio.get_running_loop().create_future()
        if self.ended or self._withdrawn:
            result.set_result(_cancelled())
            return result
        request = _object(params)
        frame = _object(request.get("toolCall"))
        call_id = _tool_call_id(frame.get("toolCallId"))
        allow, reject = _once_options(request.get("options"))
        previous = self._tools.get(call_id)
        if (
            previous is None
            or call_id in self._permission_ids
            or previous.status
            in {
                "completed",
                "failed",
                "cancelled",
            }
        ):
            # The agent emits the tool call before asking. Unbound or
            # repeated requests cannot reuse an earlier prompt's authority.
            if reject is not None:
                result.set_result(_selected(reject))
            else:
                self.withdraw()
                await cancel()
                result.set_result(_cancelled())
            return result
        self._permission_ids.add(call_id)
        name, conflict, possibly_service = _tool_identity(frame, self.settings)
        bundled = self.service_enabled and (possibly_service or previous.possibly_service)
        blocked_service = bundled and not self._guide_granted
        valid = (
            previous.trusted
            and not conflict
            and _mcp_binding(frame, self.settings.tool_meta)
            and (name is None or name == previous.name)
        )
        expires_at = min(self.delivery["expires_at"], self.now() + PERMISSION_TIMEOUT)
        if (
            previous.origin == "service"
            and valid
            and not blocked_service
            and allow is not None
            and self.now() < expires_at
        ):
            self._service_approvals[call_id] = allow
            result.set_result(_selected(allow))
            return result
        if reject is None:
            self.withdraw()
            await cancel()
            result.set_result(_cancelled())
            return result
        if (
            blocked_service
            or previous.origin == "service"
            or allow is None
            or self.now() >= expires_at
        ):
            result.set_result(_selected(reject))
            return result

        # A bundled call implies a configured service tool name.
        tool = (self.settings.service_tool or "other") if bundled else previous.name or "other"
        raw = frame.get("rawInput")
        tool_input = raw if isinstance(raw, dict) else {}
        actions = self.settings.actions
        action, detail = (
            _classify(tool, tool_input, actions, self.folder) if valid else ("other", {})
        )
        title = frame.get("title")
        if title is not None and not isinstance(title, str):
            raise AcpStreamError("Invalid ACP permission title")
        self._pending.add(result)
        self._external_cards.add(call_id)
        result.add_done_callback(self._pending.discard)

        async def settle(decision: PermissionDecision | None) -> None:
            if result.done():
                return
            if decision is None:
                result.set_result(_cancelled())
                return
            approved = self.now() < expires_at and decision["decision"] == "allow"
            if approved and bundled:
                self._service_approvals[call_id] = allow
            if not approved:
                self._denied.add(call_id)
            result.set_result(_selected(allow if approved else reject))

        envelope = self._envelope()
        summary = title or previous.title or tool
        rule = actions.get(tool)
        if valid and rule is not None and rule.action == "command":
            assert rule.command is not None
            command = tool_input.get(rule.command)
            if isinstance(command, str) and _text(command):
                summary = command
        event: Permission = {
            "delivery_id": envelope["delivery_id"],
            "seq": envelope["seq"],
            "at": envelope["at"],
            "kind": "permission",
            "id": call_id,
            "tool_call_id": call_id,
            "tool": tool,
            "summary": summary,
            "action": action,
            "detail": detail,
            "expires_at": expires_at,
            "settle": settle,
        }
        if action == "command" and rule is not None:
            # Only the mapped values, so native field names stay in the connector.
            assert rule.cwd is not None
            normalised: dict[str, object] = {"command": detail["command"]}
            if rule.cwd in tool_input:
                normalised["cwd"] = tool_input[rule.cwd]
            event["tool_input"] = normalised
        elif isinstance(raw, dict):
            event["tool_input"] = raw
        await self.sink(event)
        return result

    async def permission_withdrawn(self, call_id: str) -> None:
        if self.ended or call_id not in self._external_cards:
            return
        self._external_cards.remove(call_id)
        event: PermissionWithdrawn = {
            **self._envelope(),
            "kind": "permission-withdrawn",
            "tool_call_id": call_id,
        }
        await self.sink(event)

    def service_approval_pending(self, tool_call_id: str, option_id: str) -> None:
        """Remember a trusted allow_once crossing the native write boundary."""
        if self._service_approvals.get(tool_call_id) == option_id:
            del self._service_approvals[tool_call_id]
            self._unfinished_service_tools.add(tool_call_id)

    @property
    def has_unfinished_service_tool(self) -> bool:
        """A permitted service call may still hold an unread request in a child."""
        return bool(self._unfinished_service_tools)

    def withdraw(self) -> None:
        """Fence new decisions and settle outstanding permission RPCs."""
        self._withdrawn = True
        for future in self._pending:
            if not future.done():
                future.set_result(_cancelled())

    async def finish(self, result: object) -> None:
        if self.ended:
            return
        response = _object(result)
        stop_reason = _identifier(response.get("stopReason"))
        if stop_reason not in _STOP:
            raise AcpStreamError("Unknown ACP prompt stop reason")
        outcome, reason = _STOP[stop_reason]
        raw_usage = response.get("usage")
        usage = {} if raw_usage is None else _object(raw_usage)
        figures = _figures(
            input_tokens=_counter(usage.get("inputTokens")),
            output_tokens=_counter(usage.get("outputTokens")),
            cache_read_tokens=_counter(usage.get("cachedReadTokens")),
            cache_write_tokens=_counter(usage.get("cachedWriteTokens")),
        )
        _counter(usage.get("totalTokens"))
        # The successful correlated RPC proves acceptance even without text.
        # A bare cancellation can settle before the adapter starts the prompt.
        if outcome != "interrupted":
            await self._accept()
            await self._usage("turn", figures)
        elif self.sequence:
            await self._usage("turn", _figures())
        await self.end(outcome, reason=reason, stop_reason=stop_reason)

    async def end(
        self,
        outcome: Literal["completed", "failed", "interrupted"],
        *,
        reason: ReasonCode | None = None,
        stop_reason: str | None = None,
    ) -> None:
        if self.ended:
            return
        self.ended = True
        self.withdraw()
        envelope = self._envelope()
        event: Ended = {
            "delivery_id": envelope["delivery_id"],
            "seq": envelope["seq"],
            "at": envelope["at"],
            "kind": "ended",
            "outcome": outcome,
        }
        if reason is not None:
            event["reason"] = reason
        if stop_reason is not None:
            event["stop_reason"] = stop_reason
        await self.sink(event)
