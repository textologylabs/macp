"""The common service-side entry point for authenticated agent operations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, Protocol, TypedDict

AgentOperation = Literal["answer", "start_guide"]
Binding = Literal["manager", "mcp", "spool"]
AgentOpError = Literal[
    "unknown_request",
    "already_answered",
    "request_closed",
    "wrong_operation",
    "invalid_payload",
    "not_member",
    "unsupported",
    "stale_registration",
    "invalid_plan",
    "source_outside_folder",
]


class AnswerOptions(TypedDict, total=False):
    guide: Mapping[str, object]


class AnswerInput(AnswerOptions):
    text: str


class GuideSource(TypedDict):
    path: str
    excerpt: str


class GuideSourceOptions(TypedDict, total=False):
    sources: list[GuideSource]


class StartGuideInput(GuideSourceOptions):
    kind: Literal["drill", "walkthrough"]
    plan: Mapping[str, object]


class OperationResult(TypedDict):
    message_id: str | None


class OperationError(Exception):
    """A stable error from the agent-operation handler.

    ``detail`` says what is wrong in words the calling agent can act on. It names
    fields and positions, never paths or other content from the caller's input.
    """

    def __init__(self, code: AgentOpError, detail: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


class AgentOperationHandler(Protocol):
    """An operation handler bound to the current service store."""

    async def apply(
        self,
        session: str,
        delivery: str,
        op: AgentOperation,
        input: AnswerInput | StartGuideInput,
        key: str,
        via: Binding,
    ) -> OperationResult: ...
