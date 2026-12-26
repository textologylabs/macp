"""Exercise the bundled MCP child and the Unix socket trust boundary."""

from __future__ import annotations

import http.client
import io
import json
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from zipfile import ZipFile

import pytest

from macpd.agentops import OperationError, mcp, private
from macpd.agentops.credentials import PATH, SOCKET_ENV, TOKEN_ENV
from macpd.agentops.mcp import _UnixConnection
from macpd.api import bootstrap_workspace, start_service
from macpd.api.service import _Connection
from macpd.store.wire import utc_now

_GUIDE = {"kind": "walkthrough", "plan": {"steps": []}}
_OPERATION = {"op": "start_guide", "input": _GUIDE}


@pytest.fixture
def daemon():
    # Keep the fixture socket path within Darwin's Unix-domain length bound.
    with tempfile.TemporaryDirectory(
        prefix=".mcp-", dir=Path(__file__).resolve().parents[1]
    ) as path:
        workspace = bootstrap_workspace(path)
        with start_service(workspace) as service:
            yield workspace, service


@pytest.fixture
def binding(daemon, monkeypatch):
    """Use a service with a scripted manager and a real socket and MCP child."""
    turns = {"managed-a": "delivery-a", "managed-b": "delivery-b"}
    calls = []

    def apply(store, session, delivery, op, input, key, via):
        if input["plan"].get("raise"):
            raise OperationError("invalid_plan", input["plan"].get("detail"))
        calls.append((session, delivery, op, input, via))
        return {"message_id": None}

    monkeypatch.setattr(private, "active_delivery", lambda store, session: turns.get(session))
    monkeypatch.setattr(private, "apply_to_store", apply)
    workspace, service = daemon
    yield workspace, service, turns, calls


def _rpc(id, method, params=None):
    return dict(jsonrpc="2.0", id=id, method=method, params=params or {})


def _tool(id, name="start_guide", args=None):
    return _rpc(id, "tools/call", {"name": name, "arguments": args or _GUIDE})


def _child(descriptor, *messages):
    token = descriptor["env"][TOKEN_ENV]
    socket_path = descriptor["env"][SOCKET_ENV]
    assert set(descriptor["env"]) == {SOCKET_ENV, TOKEN_ENV}
    argv = [str(descriptor["command"]), *descriptor["args"]]
    assert all(token not in arg and socket_path not in arg for arg in argv)
    initialize = _rpc(0, "initialize", {"protocolVersion": "2025-06-18"})
    notify = dict(jsonrpc="2.0", method="notifications/initialized")
    script = "".join(
        (message if isinstance(message, str) else json.dumps(message)) + "\n"
        for message in (initialize, notify, *messages)
    )
    result = subprocess.run(
        argv, env=dict(descriptor["env"]), input=script, capture_output=True, text=True, timeout=20
    )
    assert result.returncode == 0
    assert result.stderr == ""
    assert token not in result.stdout
    assert socket_path not in result.stdout
    return [json.loads(line) for line in result.stdout.splitlines()]


def _error(result, code):
    assert result["isError"] is True
    assert result["content"] == [{"type": "text", "text": code}]


def _http(service, token, payload, path=PATH, **headers):
    connection = _UnixConnection(str(service.socket_path))
    try:
        connection.request(
            "POST",
            path,
            json.dumps(payload).encode("utf-8"),
            {"Authorization": "Bearer " + token, "Content-Type": "application/json", **headers},
        )
        response = connection.getresponse()
        raw = response.read()
        assert token.encode() not in raw
        return response.status, json.loads(raw)
    finally:
        connection.close()


def test_stdio_tools_allow_only_start_guide_and_hide_credentials(binding):
    _, service, _, calls = binding
    descriptor = service.agent_ops_server("managed-a")
    token = descriptor["env"][TOKEN_ENV]
    result = _child(
        descriptor,
        _rpc(1, "tools/list"),
        _rpc(2, "ping"),
        _tool(3),
        _tool(4, "answer"),
        _tool(5, args={**_GUIDE, "session": "managed-b"}),
        _tool(6, args={**_GUIDE, "plan": {"raise": token}}),
        _rpc(token, "ping"),
        "{bad json",
        {"jsonrpc": "2.0", "method": "notifications/cancelled"},
    )
    assert [reply["id"] for reply in result] == [0, 1, 2, 3, 4, 5, 6, None, None]
    assert result[0]["result"]["protocolVersion"] == "2025-06-18"
    assert [tool["name"] for tool in result[1]["result"]["tools"]] == ["start_guide"]
    assert result[2]["result"] == {}
    assert result[3]["result"]["isError"] is False
    assert result[4]["error"]["code"] == -32602
    _error(result[5]["result"], "invalid_request")
    _error(result[6]["result"], "invalid_plan")
    assert result[7]["error"]["code"] == -32600
    assert result[8]["error"]["code"] == -32700
    assert calls == [("managed-a", "delivery-a", "start_guide", _GUIDE, "mcp")]


def test_scope_rotation_and_public_authority_are_disjoint(binding):
    workspace, service, _, calls = binding
    first = service.agent_ops_server("managed-a")
    token = first["env"][TOKEN_ENV]
    other = service.agent_ops_server("managed-b")
    assert _http(service, token, _OPERATION, **{"MACP-Session": "managed-b"})[0] == 400
    assert _http(service, token, _OPERATION)[0] == 200
    for key in ("session", "delivery", "sender", "binding"):
        assert _http(service, token, {**_OPERATION, key: "managed-b"})[0] == 400
    status, result = _http(service, token, {"op": "answer", "input": {"text": "synthetic"}})
    assert status == 403
    assert result["error"]["code"] == "wrong_operation"

    public_token = workspace.human.token
    assert _http(service, public_token, _OPERATION)[0] == 401
    assert _http(service, workspace.agents[0].token, _OPERATION)[0] == 401
    offer = {"supported": [{"major": 3, "minMinor": 0, "maxMinor": 0}], "capabilities": []}
    assert _http(service, token, offer, "/v3/sessions")[0] == 401

    rotated = service.agent_ops_server("managed-a")
    _error(_child(first, _tool(1))[1]["result"], "unauthorized")
    assert not _child(rotated, _tool(1))[1]["result"]["isError"]
    service.revoke_agent_ops("managed-a")
    _error(_child(rotated, _tool(1))[1]["result"], "unauthorized")
    assert not _child(other, _tool(1))[1]["result"]["isError"]
    assert [call[:2] for call in calls] == [
        ("managed-a", "delivery-a"),
        ("managed-a", "delivery-a"),
        ("managed-b", "delivery-b"),
    ]


@pytest.mark.parametrize(
    ("method", "content_type", "session_header", "status", "code"),
    [
        ("POST", "application/json", "MACP-Session: managed-b\r\n", 400, "invalid_request"),
        ("GET", "application/json", "", 400, "invalid_request"),
        ("POST", "text/plain", "", 400, "invalid_request"),
        ("POST", "application/json", "", 409, "request_closed"),
        ("POST", "application/json", "", 503, "storage_unavailable"),
    ],
)
def test_early_rejection_drains_delayed_body(
    binding, monkeypatch, method, content_type, session_header, status, code
):
    _, service, turns, calls = binding
    token = service.agent_ops_server("managed-a")["env"][TOKEN_ENV]
    if status == 409:
        turns.clear()
    if status == 503:

        def unavailable(*args):
            raise sqlite3.OperationalError("synthetic storage failure")

        monkeypatch.setattr(private, "active_delivery", unavailable)

    draining = threading.Event()
    setup = _Connection.setup

    def signal_body_read(connection):
        setup(connection)
        read = connection.rfile.read

        def signal(size):
            draining.set()
            return read(size)

        connection.rfile.read = signal

    monkeypatch.setattr(_Connection, "setup", signal_body_read)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(service.socket_path))
        client.sendall(
            (
                f"{method} {PATH} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\n"
                f"{session_header}Content-Length: 2\r\nContent-Type: {content_type}\r\n\r\n"
            ).encode("ascii")
        )
        assert draining.wait(timeout=5)
        client.sendall(b"{}")
        with http.client.HTTPResponse(client) as response:
            response.begin()
            assert response.status == status
            assert response.getheader("Connection") == "close"
            body = response.read()
    assert token.encode() not in body
    assert json.loads(body)["error"]["code"] == code
    assert calls == []


def test_delayed_body_cannot_act_on_next_delivery(binding, monkeypatch):
    _, service, turns, calls = binding
    descriptor = service.agent_ops_server("managed-a")
    token = descriptor["env"][TOKEN_ENV]
    ingress = threading.Event()
    begin = private.begin

    def signal_begin(*args):
        pending = begin(*args)
        ingress.set()
        return pending

    monkeypatch.setattr(private, "begin", signal_begin)
    raw = json.dumps(_OPERATION).encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(service.socket_path))
        client.sendall(
            (
                f"POST {PATH} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\n"
                f"Content-Length: {len(raw)}\r\nContent-Type: application/json\r\n\r\n"
            ).encode("ascii")
        )
        assert ingress.wait(timeout=5)
        with service._store.condition:
            turns["managed-a"] = "delivery-next"
        client.sendall(raw)
        with http.client.HTTPResponse(client) as response:
            response.begin()
            assert response.status == 409
            body = response.read()
    assert token.encode() not in body
    assert json.loads(body)["error"]["code"] == "request_closed"
    assert calls == []


def test_stdio_stages_one_guide_on_the_real_handler_and_leaves_request_open(daemon):
    workspace, service = daemon
    store = service._store
    endpoint = workspace.agents[0].endpoint_id
    now = utc_now()
    expires = "2099-12-04T16:48:00.000Z"
    with store.condition:
        status, receipt = store.post(
            store.authenticate(workspace.human.token),
            {
                "destination": {
                    "kind": "room",
                    "conversationId": workspace.room_id,
                    "topicId": workspace.topic_id,
                },
                "body": {"text": "Walk me through the synthetic steps."},
                "intent": "ask",
                "mentions": [endpoint],
                "idempotencyKey": "scratch-guide-request",
            },
            frozenset({"guided-conversation"}),
        )
        assert status == 201
        message_id = receipt["messageId"]
        request = store.row("SELECT id FROM request_details WHERE message = ?", message_id)
        assert request is not None
        epoch = store.member(endpoint, workspace.room_id)["epoch"]
        with store.write():
            store.run(
                """INSERT INTO sessions(id, connector, adapter, kind, endpoint, conversation,
                                        name, folder, profile, permissions, state, state_at, created,
                                        owner)
                   VALUES ('managed', 'test', 'acp', 'managed', ?, ?, 'Agent', ?, 'neutral',
                           'ask', 'working', ?, ?, ?)""",
                endpoint,
                workspace.room_id,
                str(workspace.path),
                now,
                now,
                workspace.human.endpoint_id,
            )
            store.run(
                """INSERT INTO deliveries(id, session, kind, state, created, expires, started, allowed_ops)
                   VALUES ('delivery', 'managed', 'request', 'read', ?, ?, ?, '["start_guide"]')""",
                now,
                expires,
                now,
            )
            store.run("UPDATE sessions SET active_delivery = 'delivery' WHERE id = 'managed'")
            store.run(
                """INSERT INTO delivery_items(delivery, ordinal, request, message, recipient_epoch,
                                              message_revision)
                   VALUES ('delivery', 1, ?, ?, ?, 1)""",
                request["id"],
                message_id,
                epoch,
            )
    excerpt = "Check the example output."
    (workspace.path / "guide.txt").write_text(excerpt, encoding="utf-8")
    guide = {
        "kind": "walkthrough",
        "plan": {
            "kind": "start",
            "mode": "walkthrough",
            "planId": "synthetic-guide",
            "revision": 1,
            "source": {"file": "guide.txt"},
            "fallback": excerpt,
            "steps": [{"stepId": "first", "text": excerpt}],
        },
        "sources": [{"path": "guide.txt", "excerpt": excerpt}],
    }
    result = _child(
        service.agent_ops_server("managed"),
        _tool(1, args=guide),
        _tool(2, args=guide),
    )
    assert all(not reply["result"]["isError"] for reply in result[1:])
    with store.condition:
        staged = store.rows("SELECT delivery, operation, guide FROM agent_operation_receipts")
        assert len(staged) == 1
        assert (staged[0]["delivery"], staged[0]["operation"]) == ("delivery", "start_guide")
        assert json.loads(staged[0]["guide"])["guided"]["answersMessageId"] == message_id
        assert [row["text"] for row in store.rows("SELECT text FROM external_sources")] == [excerpt]
        messages = store.rows("SELECT id FROM messages")
        assert [row["id"] for row in messages] == [message_id]
        obligation = store.row("SELECT state FROM obligations WHERE message = ?", message_id)
        assert obligation is not None and obligation["state"] == "pending"


_ARCHIVE_DRIVER = """\
import json
import subprocess
import sys

root, workspace_path = sys.argv[1:]
sys.path.insert(0, root)
from macpd.api import bootstrap_workspace, start_service
from macpd.api.service import _Connection

with start_service(bootstrap_workspace(workspace_path)) as service:
    server = service.agent_ops_server("managed-from-archive")
    assert set(server["env"]) == {"MACPD_AGENT_OPS_SOCKET", "MACPD_AGENT_OPS_TOKEN"}
    result = subprocess.run(
        [str(server["command"]), *server["args"]],
        env=server["env"], input=sys.stdin.read(), text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 0 and not result.stderr
    assert server["env"]["MACPD_AGENT_OPS_TOKEN"] not in result.stdout
    assert server["env"]["MACPD_AGENT_OPS_SOCKET"] not in result.stdout
    print(json.loads(result.stdout)["result"]["serverInfo"]["version"])
"""


@pytest.mark.parametrize("prefix", ["", "packaged/"])
def test_zip_only_service_runs_the_mcp_child_from_its_exact_archive(prefix):
    repository = Path(__file__).resolve().parents[1]
    source = repository / "src"
    with tempfile.TemporaryDirectory(prefix=".mcp-", dir=repository) as path:
        archive = Path(path) / "service version.zip"
        workspace = Path(path) / "workspace"
        with ZipFile(archive, "w") as package:
            for file in (source / "macpd").rglob("*"):
                if file.suffix not in {".py", ".json"} or not file.is_file():
                    continue
                name = prefix + file.relative_to(source).as_posix()
                if name.endswith("macpd/agentops/mcp.py"):
                    code = file.read_text()
                    assert '"version": "1"' in code
                    package.writestr(name, code.replace('"version": "1"', '"version": "archive"'))
                else:
                    package.write(file, name)

        # The embedded service and its child run without site packages. The marker also
        # catches accidental selection of the ordinary editable installation.
        packet = _rpc(0, "initialize", {"protocolVersion": "2025-06-18"})
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-c",
                _ARCHIVE_DRIVER,
                str(archive / prefix),
                str(workspace),
            ],
            env={},
            input=json.dumps(packet) + "\n",
            capture_output=True,
            text=True,
            timeout=20,
        )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout == "archive\n"


# The child above runs with only its two credentials in the environment, so coverage
# cannot follow it. The tests below drive the same server in-process.

_UNREACHABLE = "/nonexistent/macp-agent-ops.sock"
_INITIALIZE = _rpc(0, "initialize", {"protocolVersion": "2025-06-18"})
_INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def _serve(*messages, path=_UNREACHABLE, token="synthetic-agent-token"):
    lines = (
        message if isinstance(message, bytes) else json.dumps(message).encode("utf-8")
        for message in messages
    )
    writer = io.BytesIO()
    mcp._run(io.BytesIO(b"".join(line + b"\n" for line in lines)), writer, mcp._Server(path, token))
    return [json.loads(line) for line in writer.getvalue().splitlines()]


def test_tools_wait_for_the_full_initialize_handshake():
    early_ready = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    replies = _serve(
        _rpc(1, "ping"),
        _rpc(2, "tools/list"),
        early_ready,
        _rpc(3, "tools/list"),
        _rpc(4, "initialize", {"protocolVersion": "1999-01-01"}),
        _rpc(5, "tools/list"),
        _rpc(6, "initialize", {"protocolVersion": "2025-06-18"}),
        _INITIALIZED,
        _rpc(7, "tools/list"),
        _rpc(8, "resources/list"),
    )
    assert [reply["id"] for reply in replies] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert replies[0]["result"] == {}
    # A notification before initialize does not make the server ready.
    assert [replies[i]["error"]["code"] for i in (1, 2, 4)] == [-32000, -32000, -32000]
    # An unknown protocol version falls back to the newest supported one.
    assert replies[3]["result"] == {
        "protocolVersion": "2025-11-25",
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "macp", "version": "1"},
    }
    assert replies[5]["error"] == {"code": -32602, "message": "Invalid params"}
    assert [tool["name"] for tool in replies[6]["result"]["tools"]] == ["start_guide"]
    assert replies[7]["error"] == {"code": -32601, "message": "Method not found"}


def test_initialize_without_a_protocol_version_leaves_the_server_uninitialized():
    replies = _serve(_rpc(1, "initialize", {"protocolVersion": 20250618}), _INITIALIZE)
    assert replies[0]["error"]["code"] == -32602
    assert replies[1]["result"]["protocolVersion"] == "2025-06-18"


@pytest.mark.parametrize(
    "message",
    [
        [_rpc(1, "ping")],
        {"jsonrpc": "1.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "id": 1},
        {"jsonrpc": "2.0", "id": 1, "method": 7},
        {"jsonrpc": "2.0", "id": True, "method": "ping"},
        {"jsonrpc": "2.0", "id": 1.5, "method": "ping"},
        {"jsonrpc": "2.0", "id": None, "method": "ping"},
        {"jsonrpc": "2.0", "id": "x" * 257, "method": "ping"},
        {"jsonrpc": "2.0", "id": "\ud800", "method": "ping"},
    ],
)
def test_invalid_envelopes_are_rejected_without_echoing_the_id(message):
    assert _serve(message) == [
        {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    ]


def test_longest_string_id_and_non_object_params():
    longest = "x" * 256
    replies = _serve(
        _rpc(longest, "ping"), {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": []}
    )
    assert replies[0] == {"jsonrpc": "2.0", "id": longest, "result": {}}
    assert replies[1]["error"] == {"code": -32602, "message": "Invalid params"}


def test_parse_errors_answer_once_per_line_and_keep_serving():
    replies = _serve(
        b'{"jsonrpc": "2.0", "id": 1, "id": 2, "method": "ping"}',
        b'{"jsonrpc": "2.0", "id": NaN, "method": "ping"}',
        b'{"jsonrpc": "2.0", "id": Infinity, "method": "ping"}',
        b"\xff\xfe",
        b"[" * 100_000,
        _rpc(9, "ping"),
    )
    assert [reply.get("error", {}).get("code") for reply in replies] == [-32700] * 5 + [None]
    assert replies[-1] == {"jsonrpc": "2.0", "id": 9, "result": {}}


def test_an_oversized_line_ends_the_session():
    replies = _serve(b'"' + b"x" * (mcp._MAX_LINE + 1) + b'"', _rpc(1, "ping"))
    assert replies == [
        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
    ]


@pytest.mark.parametrize("arguments", [None, [], "plan"])
def test_tool_arguments_must_be_an_object(arguments):
    call = _rpc(1, "tools/call", {"name": "start_guide", "arguments": arguments})
    if arguments is None:
        del call["params"]["arguments"]
    [*_, reply] = _serve(_INITIALIZE, _INITIALIZED, call)
    assert reply["error"] == {"code": -32602, "message": "Invalid params"}


def test_unreachable_service_and_oversized_guide_fail_closed():
    oversized = {**_GUIDE, "plan": {"text": "x" * mcp._MAX_BODY}}
    replies = _serve(_INITIALIZE, _INITIALIZED, _tool(1), _tool(2, args=oversized))
    _error(replies[1]["result"], "service_unavailable")
    # The size check happens before any connection, so the unreachable socket is not reported.
    _error(replies[2]["result"], "invalid_payload")


def _call(descriptor, args=_GUIDE):
    env = descriptor["env"]
    [*_, reply] = _serve(
        _INITIALIZE, _INITIALIZED, _tool(1, args=args), path=env[SOCKET_ENV], token=env[TOKEN_ENV]
    )
    return reply["result"]


def test_in_process_calls_reach_the_real_socket_and_map_service_errors(binding, monkeypatch):
    _, service, turns, calls = binding
    descriptor = service.agent_ops_server("managed-a")
    assert _call(descriptor) == mcp._tool_result("Guide staged. Give a readable reply.")
    _error(_call(descriptor, {**_GUIDE, "plan": {"raise": True}}), "invalid_plan")
    # The service's statement of the problem reaches the agent after the code.
    detail = "plan.steps[0] needs a quote: every drill step quotes its source."
    _error(
        _call(descriptor, {**_GUIDE, "plan": {"raise": True, "detail": detail}}),
        f"invalid_plan: {detail}",
    )
    # A statement that would repeat the child's credential is dropped.
    token = descriptor["env"][TOKEN_ENV]
    leaking = {"raise": True, "detail": f"plan.planId {token} is invalid."}
    _error(_call(descriptor, {**_GUIDE, "plan": leaking}), "invalid_plan")
    turns.clear()
    _error(_call(descriptor), "request_closed")

    def unavailable(*args):
        raise sqlite3.OperationalError("synthetic storage failure")

    # A service error outside the operation vocabulary is not passed to the agent.
    monkeypatch.setattr(private, "active_delivery", unavailable)
    _error(_call(descriptor), "service_unavailable")
    service.revoke_agent_ops("managed-a")
    _error(_call(descriptor), "unauthorized")
    assert calls == [("managed-a", "delivery-a", "start_guide", _GUIDE, "mcp")]


@pytest.fixture
def scripted_socket():
    """A Unix socket that answers each connection with one scripted HTTP response."""
    with tempfile.TemporaryDirectory(
        prefix=".mcp-", dir=Path(__file__).resolve().parents[1]
    ) as path:
        address = str(Path(path) / "agent-ops.sock")
        responses = []
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(address)
            listener.listen()

            def answer():
                while responses:
                    connection, _ = listener.accept()
                    # Read the whole request first: closing a Unix socket with unread
                    # data can reset the peer before it reads the answer.
                    with connection, connection.makefile("rb") as request:
                        headers = dict(
                            line.decode("ascii").rstrip("\r\n").split(": ", 1)
                            for line in iter(request.readline, b"\r\n")
                            if b": " in line
                        )
                        request.read(int(headers["Content-Length"]))
                        connection.sendall(responses.pop(0))

            def start(*raw):
                responses.extend(raw)
                worker = threading.Thread(target=answer, daemon=True)
                worker.start()
                return worker

            yield address, start


def _response(status, body):
    return (
        f"HTTP/1.1 {status} Scripted\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode("ascii") + body


def test_malformed_or_oversized_service_answers_are_service_unavailable(scripted_socket):
    address, start = scripted_socket
    worker = start(
        _response(200, b"x" * (mcp._MAX_BODY + 1)),
        _response(400, b"not json"),
        _response(400, b'["invalid_plan"]'),
        _response(400, b'{"error": {"code": "storage_unavailable"}}'),
        _response(400, b'{"error": {"code": "not_member"}}'),
        _response(
            400, b'{"error": {"code": "invalid_plan", "detail": "plan.kind must be start."}}'
        ),
        _response(400, b'{"error": {"code": "invalid_plan", "detail": ""}}'),
        _response(
            400, json.dumps({"error": {"code": "invalid_plan", "detail": "x" * 513}}).encode()
        ),
        _response(400, b'{"error": {"code": "invalid_plan", "detail": ["list"]}}'),
    )
    calls = [_tool(index) for index in range(1, 10)]
    replies = _serve(_INITIALIZE, _INITIALIZED, *calls, path=address)
    worker.join(timeout=5)
    assert not worker.is_alive()
    for reply in replies[1:5]:
        _error(reply["result"], "service_unavailable")
    _error(replies[5]["result"], "not_member")
    _error(replies[6]["result"], "invalid_plan: plan.kind must be start.")
    for reply in replies[7:10]:
        _error(reply["result"], "invalid_plan")


class _Stream:
    def __init__(self, buffer):
        self.buffer = buffer


class _ClosedPipe(io.BytesIO):
    def write(self, data):
        raise BrokenPipeError


@pytest.mark.parametrize("missing", [SOCKET_ENV, TOKEN_ENV])
def test_main_requires_both_credentials(monkeypatch, missing):
    monkeypatch.setenv(SOCKET_ENV, _UNREACHABLE)
    monkeypatch.setenv(TOKEN_ENV, "synthetic-agent-token")
    monkeypatch.delenv(missing)
    assert mcp.main() == 1


@pytest.mark.parametrize(("stdout", "status"), [(io.BytesIO(), 0), (_ClosedPipe(), 1)])
def test_main_serves_stdio_and_exits_nonzero_when_the_host_hangs_up(monkeypatch, stdout, status):
    monkeypatch.setenv(SOCKET_ENV, _UNREACHABLE)
    monkeypatch.setenv(TOKEN_ENV, "synthetic-agent-token")
    monkeypatch.setattr(sys, "stdin", _Stream(io.BytesIO(json.dumps(_INITIALIZE).encode() + b"\n")))
    monkeypatch.setattr(sys, "stdout", _Stream(stdout))
    assert mcp.main() == status
    if status == 0:
        assert json.loads(stdout.getvalue())["result"]["serverInfo"] == {
            "name": "macp",
            "version": "1",
        }


def test_tool_description_states_the_accepted_plan_shape():
    [*_, reply] = _serve(_INITIALIZE, _INITIALIZED, _rpc(1, "tools/list"))
    (tool,) = reply["result"]["tools"]
    description = tool["description"]
    for phrase in (
        'kind: "start"',
        "planId",
        "revision",
        "fallback",
        '{"request": true}',
        '{"url": "<URL from the message>"}',
        '{"file": "<file in the session folder>"}',
        "{path, excerpt}",
        "A folder cannot be a source",
        "one plain-text step per folder",
    ):
        assert phrase in description
    plan = tool["inputSchema"]["properties"]["plan"]
    assert plan["required"] == ["kind", "mode", "planId", "revision", "fallback", "source", "steps"]
    assert plan["properties"]["steps"]["items"]["required"] == ["stepId", "text"]
