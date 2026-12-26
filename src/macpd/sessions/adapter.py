"""Adapter API 1 for managed and attached agent sessions."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol, TypedDict, runtime_checkable

SessionState = Literal[
    "pairing",
    "ready",
    "working",
    "waiting-permission",
    "away",
    "closed",
    "blocked",
    "stopped",
    "lost",
]
ReasonCode = Literal[
    "not-installed",
    "program-changed",
    "update-needed",
    "version-check-failed",
    "untested-version",
    "sign-in-needed",
    "folder-missing",
    "folder-untrusted",
    "native-missing",
    "busy",
    "launch-failed",
    "agent-exited",
    "agent-refused",
    "stream-invalid",
    "login-mismatch",
    "model-unavailable",
    "context-limit",
    "budget",
    "timeout",
    "interrupted",
    "not-listening",
    "restart-watch",
    "later-version",
    "unsupported",
    "app-quit",
    "service-restart",
    "no-reply",
]
# The plain wording of every reason code, for a record the owner's app can show as is.
REASON_WORDING: Mapping[str, str] = {
    "not-installed": "The agent program is not installed.",
    "program-changed": "A program the agent uses has changed since it was recorded.",
    "update-needed": "The agent program needs an update before MACP can use it.",
    "version-check-failed": "The agent program did not report its version.",
    "untested-version": "This version of the agent program has not been tested with MACP.",
    "sign-in-needed": "The agent program needs you to sign in again.",
    "folder-missing": "The session folder is missing.",
    "folder-untrusted": "The session folder is not trusted.",
    "native-missing": "The agent program could not find its saved session.",
    "busy": "The agent was already working on another message.",
    "launch-failed": "The agent program could not be started.",
    "agent-exited": "The agent program stopped before it finished.",
    "agent-refused": "The agent program refused the request.",
    "stream-invalid": "The agent program sent data MACP could not read.",
    "login-mismatch": "The agent program is signed in with an account MACP cannot use.",
    "model-unavailable": "The requested model is not available.",
    "context-limit": "The conversation reached the agent's context limit.",
    "budget": "The agent reached a usage limit before it finished.",
    "timeout": "The agent did not finish in time.",
    "interrupted": "The turn was stopped.",
    "not-listening": "The agent session is not listening for messages.",
    "restart-watch": "The agent's message watch must be restarted.",
    "later-version": "This agent needs a later version of MACP.",
    "unsupported": "This is not supported for this agent session.",
    "app-quit": "The app quit before the agent finished.",
    "service-restart": "The MACP service restarted before the agent finished.",
    "no-reply": "The agent finished without a reply.",
}

Profile = Literal["neutral", "personal", "own"]
# A permission level id the session's provider pack declares.
PermissionPreset = str
PERMISSION_LEVEL = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
ActionKind = Literal["command", "edit", "other"]


def valid_level(value: object) -> bool:
    """Whether a value has the shape of a permission level id."""
    return isinstance(value, str) and len(value) <= 64 and bool(PERMISSION_LEVEL.fullmatch(value))


class AdapterError(Exception):
    """A typed failure with detail safe to show to the owner."""

    code: ReasonCode
    detail: str


class Check(TypedDict):
    state: Literal["ready", "blocked"]
    tool_version: str | None
    login: str | None
    missing: Sequence[str]
    reason: ReasonCode | None
    detail: str | None


class SessionSpec(TypedDict):
    id: str
    name: str
    folder: Path
    profile: Profile
    permissions: PermissionPreset
    model: str | None
    brief: str | None
    conversation: str | None


class Opened(TypedDict):
    native_id: str
    state: Literal["ready", "pairing"]


class Recovered(TypedDict):
    native_id: str
    state: Literal["ready", "pairing", "away", "closed"]


class Session(TypedDict):
    spec: SessionSpec
    kind: Literal["managed", "attached"]
    native_id: str
    state: SessionState
    tool_version: str | None
    has_completed_turn: bool


class Delivery(TypedDict):
    """Native submission. For managed turns, expires_at is the hard turn deadline.

    The frame's expiresAt records the original queue deadline.
    """

    id: str
    frame: Mapping[str, object]
    prompt: str
    expires_at: datetime


class OpenDelivery(TypedDict):
    delivery: Delivery
    last_sequence: int


class ManagedProcess(Protocol):
    """Host-owned child and process group. Identity includes the recorded starting time."""

    @property
    def pid(self) -> int: ...

    @property
    def started_at(self) -> datetime: ...

    async def write(self, data: bytes) -> None: ...
    async def read_stdout(self, limit: int) -> bytes: ...
    async def read_stderr(self, limit: int) -> bytes: ...
    async def wait(self) -> int: ...

    async def terminate_group(self) -> None:
        """Reap the group under host supervision."""
        ...


class StdioServer(TypedDict):
    name: str
    command: Path
    args: Sequence[str]
    env: Mapping[str, str]


class Host(Protocol):
    """Narrow service facilities for an adapter. Kernel and credentials stay private."""

    async def launch(
        self,
        session_id: str,
        executable: Path,
        args: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
    ) -> ManagedProcess:
        """Launch absolute executable directly with an explicit environment and watchdog."""
        ...

    def scratch(self, session_id: str) -> Path:
        """Return private session storage for bounded, redacted recovery evidence."""
        ...

    def agent_ops_server(self, session_id: str) -> StdioServer:
        """Return the bundled MCP descriptor. Put the session credential only in its env."""
        ...

    def now(self) -> datetime:
        """Return service UTC time."""
        ...

    def log(self, message: str, *, fields: Mapping[str, object]) -> None:
        """Record diagnostic detail through the host's redactor."""
        ...


class EventEnvelope(TypedDict):
    delivery_id: str
    seq: int
    at: datetime


class AcceptanceEvidence(TypedDict, total=False):
    evidence: Literal["delivered", "read"]


class Accepted(EventEnvelope, AcceptanceEvidence):
    """Correlated receipt. The default is delivered. Attached can attest read explicitly."""

    kind: Literal["accepted"]


class Text(EventEnvelope):
    """Append model-derived text in order, including streamed chunks."""

    kind: Literal["text"]
    block: str


class ActivityPatch(TypedDict, total=False):
    tool_kind: str
    title: str
    detail: Mapping[str, object]
    status: Literal["started", "completed", "failed", "denied"]


class Activity(EventEnvelope, ActivityPatch):
    """Merge tool patches by call id. Origin stays fixed across updates.

    Tool status describes the native result. The manager records independently
    verified effects and permission decisions as separate evidence.
    """

    kind: Literal["activity"]
    id: str
    origin: Literal["external", "service"]


class ActionDetail(TypedDict, total=False):
    command: str
    path: str
    cwd: str


class DecisionOptions(TypedDict, total=False):
    remember: bool
    message: str


class PermissionDecision(DecisionOptions):
    """The owner's service-validated decision. The driver returns a native one-shot option."""

    decision: Literal["allow", "deny"]


class SettlePermission(Protocol):
    async def __call__(self, decision: PermissionDecision | None, /) -> None:
        """Settle the pending call once. None means withdrawn, expiry is a denial.

        Resolve the offered one-shot option in the driver. A missing safe deny option
        requires cancelling the native prompt.
        """
        ...


class PermissionCall(TypedDict, total=False):
    tool_call_id: str
    # This evidence comes from the native tool call, never the card's display fields.
    # A call classified as a command carries only its command and, when the native
    # call named one, its working directory.
    tool_input: Mapping[str, object]


class Permission(EventEnvelope, PermissionCall):
    """A native permission RPC held pending without blocking the serial sink.

    Classify path-based operations with multiple targets or ambiguous paths as
    other. They are ineligible for remembered rules and automatic allowance.
    Recognized Write/Edit calls supply their original input as transient evidence.
    The manager validates its shape and retains only the corroborated target.
    """

    kind: Literal["permission"]
    id: str
    tool: str
    summary: str
    action: ActionKind
    detail: ActionDetail
    expires_at: datetime
    settle: SettlePermission


class PermissionWithdrawn(EventEnvelope):
    """The native peer withdrew one permission request while the turn continues."""

    kind: Literal["permission-withdrawn"]
    tool_call_id: str


class RawUsage(TypedDict):
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    context_tokens: int | None
    cost_usd: float | None


class Usage(EventEnvelope):
    """Raw native counters with provenance. A stopped turn reports no figures."""

    kind: Literal["usage"]
    figures: RawUsage
    source: str
    scope: Literal["turn", "snapshot", "cumulative"]


class EndDetail(TypedDict, total=False):
    reason: ReasonCode
    stop_reason: str


class Ended(EventEnvelope, EndDetail):
    """Native prompt settlement. Only the manager classifies the durable outcome."""

    kind: Literal["ended"]
    outcome: Literal["completed", "failed", "interrupted"]


TurnEvent = Accepted | Text | Activity | Permission | Usage | Ended
# Withdrawals project the existing public cancelled-card event.
AdapterEvent = TurnEvent | PermissionWithdrawn


class EventSink(Protocol):
    async def __call__(self, event: AdapterEvent, /) -> None:
        """Accept all events through one serialized path, in strictly increasing seq order.

        Sequence starts at 1 per delivery and recovery preserves journaled sequence
        numbers. One terminal event ends the delivery's stream. Acceptance precedes
        model evidence. Transport writes and setup updates attest neither acceptance
        nor consumption. First model-derived text or tool activity attests consumption
        for a managed turn.
        At settlement the manager derives the reply from text after the last external
        action, ignoring the service's own tools. Empty or whitespace-only closing
        text on native completion fails the delivery with no-reply. Keep the request
        available for manual retry and retain side-effect evidence. The sink never
        waits for a person.
        """
        ...


class SessionAdapter(Protocol):
    """Seven asynchronous verbs. The manager supplies a Host when creating the adapter."""

    async def check(self) -> Check:
        """Check local binary, version and account without prompting or spending."""
        ...

    async def open(self, spec: SessionSpec) -> Opened:
        """Allocate a native id without a turn. ACP initializes and calls session/new.

        A checked managed session is ready. An attached route begins by pairing.
        """
        ...

    async def deliver(self, session: Session, delivery: Delivery, sink: EventSink) -> None:
        """Hand one frame to its route and return without waiting for turn settlement.

        ACP starts session/prompt. Correlated updates and its terminal response go
        through the sink. A pending permission RPC is settled through its callback.
        """
        ...

    async def interrupt(self, session: Session, delivery_id: str) -> bool:
        """Request session/cancel. True acknowledges forwarding, not prompt settlement."""
        ...

    async def recover(
        self,
        session: Session,
        open_deliveries: Sequence[OpenDelivery],
        sink: EventSink,
    ) -> Recovered:
        """Reap before relaunch, load native history and fence replay from live events.

        Emit journaled evidence through the same sink. Incomplete turns are failed
        without automatic retry. Lost completed history raises native-missing, while
        an unused session may return a replacement id for an atomic manager rebind.
        """
        ...

    async def close(self, session: Session, *, forget: bool = False) -> None:
        """Detach or shut down host-owned processes, retaining native conversation data."""
        ...

    async def set_permissions(self, session: Session, permissions: str) -> None:
        """Apply a new permission level to a live session, during a turn or between turns.

        The session's spec already names the new level. A level with no native mapping
        needs no native change. A failure leaves the session at its recorded level.
        """
        ...


Liveness = Literal["alive", "gone"]


@runtime_checkable
class KeepaliveCheck(Protocol):
    """An adapter that can tell whether a session's agent session is still alive."""

    async def check_alive(self, session: Session) -> Liveness | None:
        """Answer alive or gone without prompting the agent or starting a turn.

        None when the connector offers no keepalive or holds no program for the session.
        """
        ...
