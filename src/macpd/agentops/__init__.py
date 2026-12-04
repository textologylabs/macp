"""The common service-side entry point for authenticated agent operations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, TypedDict

AgentOperation = Literal["answer", "start_guide"]
Binding = Literal["manager", "mcp", "spool"]
AgentOpError = Literal[
    "unknown_request", "already_answered", "request_closed", "wrong_operation",
    "invalid_payload", "not_member", "unsupported", "stale_registration",
]


class AnswerOptions(TypedDict, total=False):
    guide: Mapping[str, object]


class AnswerInput(AnswerOptions):
    text: str


class StartGuideInput(TypedDict):
    kind: Literal["drill", "walkthrough"]
    plan: Mapping[str, object]


class OperationResult(TypedDict):
    message_id: str | None


class OperationError(Exception):
    """A stable error from the agent-operation handler."""

    code: AgentOpError


async def apply(  # type: ignore[empty-body]  # Interface stub.
    session: str, delivery: str, op: AgentOperation, input: AnswerInput | StartGuideInput,
    key: str, via: Binding,
) -> OperationResult:
    """Apply one validated operation to its authenticated session and active delivery.

    The managed binding resolves the current delivery server-side. The manager alone
    files managed answers. The spool binding is reserved for attached sessions.
    The operation name selects its input shape. The service scopes replay to delivery
    and input digest, with the operation included in the digest. User-supplied ids
    confer no authority.
    """
    ...
