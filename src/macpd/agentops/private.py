"""Private HTTP binding for a managed session's bundled stdio MCP child."""

from __future__ import annotations

from dataclasses import dataclass

from macpd.agentops import OperationError, StartGuideInput
from macpd.agentops.credentials import SessionCredentials
from macpd.agentops.handler import active_delivery, apply_to_store
from macpd.api.validation import body
from macpd.store.kernel import Object, Store
from macpd.store.wire import WireError, invalid, unauthorized

_ERROR_STATUS = {
    "unknown_request": 404,
    "already_answered": 409,
    "request_closed": 409,
    "wrong_operation": 403,
    "invalid_payload": 400,
    "invalid_plan": 400,
    "source_outside_folder": 403,
    "not_member": 403,
    "unsupported": 409,
    "stale_registration": 401,
}
_MAX_DETAIL = 512


@dataclass(frozen=True)
class PendingCall:
    session: str
    delivery: str


def begin(store: Store, credentials: SessionCredentials, token: str) -> PendingCall:
    """Capture the authenticated delivery before reading the request body."""
    session = credentials.resolve(token)
    if session is None:
        raise unauthorized()
    delivery = active_delivery(store, session)
    if delivery is None:
        raise WireError(409, "request_closed", "The agent operation is unavailable.")
    return PendingCall(session, delivery)


def finish(
    store: Store,
    credentials: SessionCredentials,
    token: str,
    pending: PendingCall,
    raw: bytes,
) -> Object:
    """Recheck authority and apply under the same store condition as turn settlement."""
    if credentials.resolve(token) != pending.session:
        raise unauthorized()
    if active_delivery(store, pending.session) != pending.delivery:
        raise WireError(409, "request_closed", "The agent operation is unavailable.")
    payload = body("agent-op", raw)
    if set(payload) != {"op", "input"}:
        raise invalid()
    if payload["op"] != "start_guide":
        raise WireError(403, "wrong_operation", "The agent operation is unavailable.")
    input: StartGuideInput = payload["input"]
    if input.keys() - {"kind", "plan", "sources"}:
        raise invalid()
    try:
        return dict(
            apply_to_store(
                store, pending.session, pending.delivery, "start_guide", input, "", "mcp"
            )
        )
    except OperationError as error:
        details = {} if error.detail is None else {"detail": error.detail[:_MAX_DETAIL]}
        raise WireError(
            _ERROR_STATUS[error.code], error.code, "The agent operation is unavailable.", **details
        ) from None
