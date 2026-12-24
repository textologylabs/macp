"""Exercise authenticated managed writes over the actual local HTTP socket."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from secrets import token_urlsafe

import pytest
from jsonschema import Draft202012Validator
from test_kernel import Client
from test_ledger_routes import _OFFER, _valid

from macpd.api import DropResponse, bootstrap_workspace, start_service
from macpd.sessions.drivers.fake import FakeAdapter
from macpd.sessions.runtime import SessionConfig
from macpd.store.workspace import verifier

_ROOT = Path(__file__).resolve().parents[2]
_START = "/v3/sessions"


class RouteDriver(FakeAdapter):
    def __init__(self, host):
        super().__init__(host)
        self.checks = 0
        self.opening = threading.Event()
        self.resume = threading.Event()
        self.resume.set()
        self.checking = threading.Event()
        self.resume_check = threading.Event()
        self.resume_check.set()

    async def check(self):
        self.checks += 1
        self.checking.set()
        assert await asyncio.to_thread(self.resume_check.wait, 1)
        return await super().check()

    async def open(self, spec):
        self.opening.set()
        assert await asyncio.to_thread(self.resume.wait, 1)
        return await super().open(spec)


@pytest.fixture
def workspace():
    with tempfile.TemporaryDirectory(prefix=".sr-", dir=_ROOT) as temporary:
        root = Path(temporary)
        assert len(os.fsencode(root / "macpd.sock")) <= 103
        yield bootstrap_workspace(root)


@pytest.fixture
def setup(workspace):
    drivers = []

    def driver(host):
        if not drivers:
            drivers.append(RouteDriver(host))
        return drivers[0]

    config = SessionConfig(workspace.path / "scratch", driver, tick_seconds=1)
    folder = workspace.path / "project"
    folder.mkdir()
    request = {
        "connector": "macp.claude-code",
        "adapter": "start",
        "name": "Route agent",
        "folder": str(folder),
        "profile": "neutral",
        "permissions": "ask",
        "idempotencyKey": "managed-start",
    }
    return config, drivers, request


def _socket_client(service, token):
    return Client(service.socket_path, token)


def _human(service, workspace):
    client = _socket_client(service, workspace.human.token)
    result = client.negotiate(_OFFER)
    assert result["version"] == {"major": 3, "minor": 1}
    return client


def _error(response, status, code):
    actual, payload = response
    assert actual == status, payload
    assert payload["error"]["code"] == code
    _valid("error", payload)


def _success(response, status, schema):
    actual, payload = response
    assert actual == status, payload
    _valid(schema, payload)
    return payload


def _runtime(service, callback):
    return service._server.sessions.call(callback)


def _counts(service):
    store = service._store
    with store.condition:
        tables = ("managed_session_starts", "sessions", "endpoints", "conversations", "topics")
        return tuple(store.row(f"SELECT COUNT(*) AS n FROM {table}")["n"] for table in tables)


def _outsider(service):
    token = token_urlsafe(24)
    with service._store.condition, service._store.write():
        service._store.run(
            "INSERT INTO endpoints(id, label, trust, guided) VALUES ('other-human', 'person', 'owner', 0)"
        )
        service._store.run(
            "INSERT INTO credential_grants VALUES ('other-human', 1, ?)", verifier(token)
        )
    return token


def _validate_shape(value, properties):
    Draft202012Validator(
        {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        }
    ).validate(value)


def test_managed_start_gating_dry_run_and_private_scope(workspace, setup):
    config, drivers, request = setup
    settings = Path(request["folder"]) / ".claude"
    settings.mkdir()
    (settings / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {"SessionStart": [{"command": "private-hook"}]},
                "permissions": {"allow": ["Bash(private-command)"]},
            }
        )
    )
    (settings.parent / ".mcp.json").write_text('{"mcpServers":{"private-server":{}}}')
    with start_service(workspace, sessions=config) as service:
        assert service.socket_path == workspace.path / "macpd.sock"
        baseline = _counts(service)
        with closing(_socket_client(service, workspace.human.token)) as client:
            _error(client.call("POST", _START, request), 401, "unauthorized")
            client.negotiate()
            _error(client.call("POST", _START, request), 409, "unsupported_capability")
            client.negotiate(_OFFER)  # The header from the older negotiation is present.
            _error(client.call("POST", _START, {**_OFFER, **request}), 400, "invalid_request")
            client.negotiate(_OFFER)
            _error(
                client.call("POST", _START, request, **{"MACP-Session": "invalid"}),
                401,
                "unauthorized",
            )
            status, warnings = client.call("POST", _START, dict(request, dryRun=True))
            assert status == 200
            _validate_shape(
                warnings,
                {
                    "warnings": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"code": {"type": "string"}, "text": {"type": "string"}},
                            "required": ["code", "text"],
                            "additionalProperties": False,
                        },
                    }
                },
            )
            labels = {item["code"] for item in warnings["warnings"]}
            assert labels == {"permission-preset", "project-mcp"}
            assert "private-" not in json.dumps(warnings)
            missing = dict(request, folder=str(settings.parent / "missing"), dryRun=True)
            status, warnings = client.call("POST", _START, missing)
            assert status == 200
            assert "folder-missing" in {item["code"] for item in warnings["warnings"]}
        assert _counts(service) == baseline
        assert drivers == []
        with closing(_socket_client(service, workspace.agents[0].token)) as agent:
            agent.negotiate(_OFFER)
            _error(agent.call("POST", _START, request), 403, "forbidden")
        with closing(_human(service, workspace)) as client:
            created = _success(client.call("POST", _START, request), 201, "session")
            direct, endpoint = created["conversation"], created["endpointId"]
            assert created["state"] == "ready"
            assert created["ownerEndpointId"] == workspace.human.endpoint_id
            store = service._store
            with store.condition:
                assert (
                    store.row("SELECT kind FROM conversations WHERE id = ?", direct)["kind"]
                    == "direct"
                )
                members = store.rows(
                    "SELECT endpoint FROM membership WHERE conversation = ?", direct
                )
                assert {row["endpoint"] for row in members} == {
                    created["ownerEndpointId"],
                    endpoint,
                }
                assert (
                    store.row("SELECT 1 FROM credential_grants WHERE endpoint = ?", endpoint)
                    is None
                )
            assert drivers[0].deliveries == []


def test_simultaneous_session_start_and_replay_after_restart(workspace, setup):
    config, drivers, request = setup

    def send(service, payload):
        with closing(_human(service, workspace)) as client:
            return client.call("POST", _START, payload)

    with start_service(workspace, sessions=config) as service:

        async def prewarm(manager):
            # Construct the injected driver without checking or opening it.
            _ = manager._provider({"id": "ignored"}, "macp.claude-code")

        _runtime(service, prewarm)
        driver = drivers[0]
        driver.resume.clear()
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(send, service, request)
            assert driver.opening.wait(1)
            second = executor.submit(send, service, dict(request, dryRun=False))

            async def wait_for_replay(manager):
                gate = manager.start_locks[(workspace.human.endpoint_id, request["idempotencyKey"])]

                async def wait_for_waiter():
                    while not gate._waiters:
                        await asyncio.sleep(0.001)

                await asyncio.wait_for(wait_for_waiter(), 0.5)

            try:
                _runtime(service, wait_for_replay)
            finally:
                driver.resume.set()
            created = _success(first.result(timeout=2), 201, "session")
            replay = _success(second.result(timeout=2), 200, "session")
        assert created == replay
        assert len(driver.opened) == 1
        _error(send(service, dict(request, name="Different")), 409, "idempotency_conflict")
        assert _counts(service)[:2] == (1, 1)
    with start_service(workspace, sessions=config) as service:
        replay = _success(send(service, request), 200, "session")
        assert replay["id"] == created["id"]
        assert len(driver.opened) == 1


def test_lost_creation_response_does_not_open_twice(workspace, setup):
    config, drivers, request = setup
    drop = False

    def fault(phase):
        nonlocal drop
        if phase == "managed_start_after_commit" and drop:
            drop = False
            raise DropResponse()

    with start_service(workspace, sessions=config, fault=fault) as service:
        with closing(_human(service, workspace)) as client:
            drop = True
            with pytest.raises(ConnectionError):
                client.call("POST", _START, request)
        with closing(_human(service, workspace)) as client:
            _success(client.call("POST", _START, request), 200, "session")
        assert len(drivers[0].opened) == 1


def test_session_start_takes_only_a_level_the_provider_declares(workspace, setup):
    config, drivers, request = setup
    with start_service(workspace, sessions=config) as service:
        baseline = _counts(service)
        with closing(_human(service, workspace)) as client:
            for connector, level in (
                ("macp.codex", "bypass"),
                ("macp.codex", "allow-edits"),
                ("macp.codex", "ask"),
                ("macp.kiro", "allow-edits"),
                ("macp.claude-code", "plan"),
            ):
                for dry in (False, True):
                    _error(
                        client.call(
                            "POST",
                            _START,
                            dict(request, connector=connector, permissions=level, dryRun=dry),
                        ),
                        400,
                        "invalid_request",
                    )
            status, result = client.call(
                "POST", _START, dict(request, permissions="bypass", dryRun=True)
            )
            assert status == 200
            codes = {item["code"]: item["text"] for item in result["warnings"]}
            assert set(codes) == {"permission-preset", "runs-commands"}
            assert codes["permission-preset"] == (
                "Claude Code runs every tool, including commands, without asking."
            )
            status, result = client.call(
                "POST",
                _START,
                dict(request, connector="macp.codex", permissions="read-only", dryRun=True),
            )
            assert status == 200
            # Codex runs commands in its read-only sandbox without asking.
            assert {item["code"] for item in result["warnings"]} == {
                "permission-preset",
                "runs-commands",
            }
            status, result = client.call(
                "POST",
                _START,
                dict(request, connector="macp.kiro", permissions="trust-all", dryRun=True),
            )
            assert status == 200
            assert "runs-commands" in {item["code"] for item in result["warnings"]}
        assert _counts(service) == baseline
        assert drivers == []
        with closing(_human(service, workspace)) as client:
            created = _success(
                client.call("POST", _START, dict(request, permissions="bypass")), 201, "session"
            )
            assert created["permissions"] == "bypass"
            assert drivers[0].opened[-1]["permissions"] == "bypass"


def test_session_patch_check_stop_remove_and_retry(workspace, setup):
    config, drivers, request = setup
    with (
        start_service(workspace, sessions=config) as service,
        closing(_human(service, workspace)) as client,
    ):
        created = _success(client.call("POST", _START, request), 201, "session")
        path = f"{_START}/{created['id']}"
        actions = path + "/actions"
        _error(client.call("PATCH", path, {"name": ""}), 400, "invalid_request")
        _error(client.call("PATCH", path, {"model": "unproven"}), 409, "unsupported_capability")
        patched = _success(
            client.call(
                "PATCH",
                path,
                {
                    "name": "Renamed",
                    "permissions": "allow-edits",
                },
            ),
            200,
            "session",
        )
        assert (patched["name"], patched["permissions"]) == ("Renamed", "allow-edits")
        assert drivers[0].levels == [(created["id"], "allow-edits")]
        _success(client.call("POST", actions, {"action": "check"}), 200, "session")
        driver = drivers[0]
        assert (driver.checks, len(driver.opened), driver.deliveries) == (2, 1, [])
        with closing(_socket_client(service, _outsider(service))) as outsider:
            outsider.negotiate(_OFFER)
            _error(outsider.call("PATCH", path, {"name": "Intrusion"}), 403, "forbidden")
            _error(outsider.call("POST", actions, {"action": "remove"}), 403, "forbidden")
        _error(client.call("POST", actions, {"action": "stop-turn"}), 409, "ledger_conflict")

        message_id = _ask(service, client, created, "retry-target")
        delivery = _delivery(service, client, message_id)

        async def fail(manager):
            await driver.emit(delivery["id"], "accepted")
            await driver.die(delivery["id"])

        _runtime(service, fail)

        retry_path = f"/v3/deliveries/{delivery['id']}/retry"
        status, retry = client.call("POST", retry_path)
        assert status == 201, retry
        _valid("delivery-page", {"deliveries": [retry]})
        assert retry["attempt"] == 2
        _error(client.call("POST", retry_path, {}), 409, "ledger_conflict")
        page = _success(
            client.call("GET", f"/v3/messages/{message_id}/deliveries"), 200, "delivery-page"
        )
        by_id = {item["id"]: item for item in page["deliveries"]}
        assert by_id[delivery["id"]]["state"] == "failed"
        assert by_id[retry["id"]]["attempt"] == 2

        async def begin(manager):
            await manager.pump()
            await driver.emit(retry["id"], "accepted")

        _runtime(service, begin)
        _success(client.call("POST", actions, {"action": "stop-turn"}), 200, "session")
        assert driver.interrupts == [retry["id"]]

        async def end(manager):
            await driver.emit(retry["id"], "ended", outcome="interrupted")

        _runtime(service, end)
        stopped = _success(client.call("POST", actions, {"action": "remove"}), 200, "session")
        assert stopped["state"] == "stopped"
        assert driver.closed == [created["id"]]


def _ask(service, client, session, key):
    with service._store.condition:
        topic = service._store.row(
            "SELECT id FROM topics WHERE conversation = ?",
            session["conversation"],
        )["id"]
    result = _success(
        client.call(
            "POST",
            "/v3/messages",
            {
                "destination": {
                    "kind": "direct",
                    "conversationId": session["conversation"],
                    "topicId": topic,
                },
                "body": {"text": "Please work on this."},
                "intent": "ask",
                "mentions": [session["endpointId"]],
                "idempotencyKey": key,
            },
        ),
        201,
        "message-accepted",
    )
    return result["messageId"]


def _delivery(service, client, message_id):
    async def pump(manager):
        await manager.pump()

    _runtime(service, pump)
    return _success(
        client.call("GET", f"/v3/messages/{message_id}/deliveries"), 200, "delivery-page"
    )["deliveries"][0]


def test_permission_decision_and_revoke_are_owner_only(workspace, setup):
    config, drivers, request = setup
    with (
        start_service(workspace, sessions=config) as service,
        closing(_human(service, workspace)) as client,
    ):
        session = _success(client.call("POST", _START, request), 201, "session")
        message = _ask(service, client, session, "permission-target")
        delivery = _delivery(service, client, message)
        driver = drivers[0]

        async def card(manager):
            await driver.emit(delivery["id"], "accepted")
            await driver.permission(
                delivery["id"],
                "native-card",
                tool="Bash",
                summary="Print hello",
                action="command",
                detail={"command": "echo hello", "cwd": request["folder"]},
                expires_at=driver.host.now() + timedelta(minutes=1),
            )

        _runtime(service, card)
        status, pending = client.call("GET", "/v3/permission-requests?state=pending")
        assert status == 200
        assert len(pending["requests"]) == 1
        permission = pending["requests"][0]
        _valid("permission-request", permission)
        decision = f"/v3/permission-requests/{permission['id']}/decision"
        with closing(_socket_client(service, _outsider(service))) as outsider:
            outsider.negotiate(_OFFER)
            _error(outsider.call("POST", decision, {"decision": "allow"}), 403, "forbidden")
            _error(
                client.call("POST", decision, {"decision": "deny", "remember": True}),
                400,
                "invalid_request",
            )
            _error(
                client.call("POST", decision, {"decision": "allow", "actor": "human"}),
                400,
                "invalid_request",
            )
            settled = _success(
                client.call("POST", decision, {"decision": "allow", "remember": True}),
                200,
                "permission-request",
            )
            assert settled["state"] == "allowed"
            assert driver.turns[delivery["id"]].permission_settlements == {
                "native-card": {"decision": "allow", "remember": True},
            }
            _error(client.call("POST", decision, {"decision": "deny"}), 409, "ledger_conflict")
            rules = f"{_START}/{session['id']}/rules"
            status, listing = client.call("GET", rules)
            assert status == 200
            assert len(listing["rules"]) == 1
            revoke = f"/v3/permission-rules/{listing['rules'][0]['id']}"
            _error(outsider.call("DELETE", revoke), 403, "forbidden")
            status, result = client.call("DELETE", revoke)
            assert status == 200
            _validate_shape(result, {"revoked": {"const": True}})
            assert client.call("GET", rules) == (200, {"rules": []})
            _error(client.call("DELETE", revoke), 404, "not_found")

        async def close_turn(manager):
            await driver.die(delivery["id"])

        _runtime(service, close_turn)


def _card(driver, delivery_id, card_id, folder):
    async def emit(manager):
        await driver.permission(
            delivery_id,
            card_id,
            tool="shell",
            summary="Print hello",
            action="command",
            detail={"command": "echo hello", "cwd": folder},
            expires_at=driver.host.now() + timedelta(minutes=1),
        )

    return emit


def _card_states(service, delivery_id):
    with service._store.condition:
        return [
            row["state"]
            for row in service._store.rows(
                "SELECT state FROM permission_requests WHERE delivery = ? ORDER BY created, rowid",
                delivery_id,
            )
        ]


def test_set_permissions_changes_the_level_during_a_turn(workspace, setup):
    config, drivers, request = setup
    with (
        start_service(workspace, sessions=config) as service,
        closing(_human(service, workspace)) as client,
    ):
        session = _success(
            client.call("POST", _START, dict(request, connector="macp.kiro")), 201, "session"
        )
        path = f"{_START}/{session['id']}"
        actions = path + "/actions"
        driver = drivers[0]
        delivery = _delivery(service, client, _ask(service, client, session, "level-turn"))

        async def accepted(manager):
            await driver.emit(delivery["id"], "accepted")

        _runtime(service, accepted)
        _runtime(service, _card(driver, delivery["id"], "first", request["folder"]))
        assert _card_states(service, delivery["id"]) == ["pending"]

        for level in ("allow-edits", "Trust-all"):
            _error(
                client.call("POST", actions, {"action": "set-permissions", "permissions": level}),
                400,
                "invalid_request",
            )
        _error(client.call("POST", actions, {"action": "set-permissions"}), 400, "invalid_request")
        _error(
            client.call("POST", actions, {"action": "check", "permissions": "ask"}),
            400,
            "invalid_request",
        )
        # PATCH keeps refusing a level change during an open turn.
        _error(client.call("PATCH", path, {"permissions": "trust-all"}), 409, "ledger_conflict")
        renamed = _success(
            client.call("PATCH", path, {"name": "Same level", "permissions": "ask"}), 200, "session"
        )
        assert (renamed["name"], renamed["permissions"]) == ("Same level", "ask")
        assert driver.levels == []

        changed = _success(
            client.call("POST", actions, {"action": "set-permissions", "permissions": "trust-all"}),
            200,
            "session",
        )
        assert changed["permissions"] == "trust-all"
        assert driver.levels == [(session["id"], "trust-all")]
        _success(
            client.call("POST", actions, {"action": "set-permissions", "permissions": "trust-all"}),
            200,
            "session",
        )
        assert len(driver.levels) == 1
        _runtime(service, _card(driver, delivery["id"], "second", request["folder"]))
        assert _card_states(service, delivery["id"]) == ["pending", "allowed"]
        assert driver.turns[delivery["id"]].permission_settlements == {
            "second": {"decision": "allow"}
        }

        async def end(manager):
            await driver.die(delivery["id"])

        _runtime(service, end)
        stopped = _success(client.call("POST", actions, {"action": "remove"}), 200, "session")
        assert stopped["state"] == "stopped"
        _error(
            client.call("POST", actions, {"action": "set-permissions", "permissions": "ask"}),
            409,
            "ledger_conflict",
        )
        assert len(driver.levels) == 1


def test_set_permissions_refusals_keep_the_recorded_level(workspace, setup):
    from macpd import registry
    from macpd.process.host import ProgramError

    config, drivers, request = setup
    locked = {
        "id": "locked",
        "label": "Locked",
        "description": "Chosen at start only.",
        "approves": [],
        "changeable": False,
        "runsCommandsWithoutAsking": False,
    }
    with (
        start_service(workspace, sessions=config) as service,
        closing(_human(service, workspace)) as client,
    ):
        session = _success(client.call("POST", _START, request), 201, "session")
        actions = f"{_START}/{session['id']}/actions"
        driver = drivers[0]

        def change(level):
            return client.call("POST", actions, {"action": "set-permissions", "permissions": level})

        async def lock(manager):
            manager._levels = lambda _provider: (*registry.FALLBACK_LEVELS, locked)

        _runtime(service, lock)
        _error(change("locked"), 409, "unsupported_capability")
        with service._store.condition, service._store.write():
            service._store.run(
                "UPDATE sessions SET permissions = 'locked' WHERE id = ?", session["id"]
            )
        _error(change("ask"), 409, "unsupported_capability")
        with service._store.condition, service._store.write():
            service._store.run(
                "UPDATE sessions SET permissions = 'ask' WHERE id = ?", session["id"]
            )
        for code, status, error in (
            ("busy", 409, "ledger_conflict"),
            ("unsupported", 409, "unsupported_capability"),
        ):
            driver.permissions_error = ProgramError(code)
            _error(change("allow-edits"), status, error)
            _error(
                client.call("PATCH", f"{_START}/{session['id']}", {"permissions": "allow-edits"}),
                status,
                error,
            )
        assert driver.levels == []
        status, current = client.call("GET", f"{_START}/{session['id']}")
        assert (status, current["permissions"]) == (200, "ask")
        driver.permissions_error = None
        assert _success(change("allow-edits"), 200, "session")["permissions"] == "allow-edits"


def test_default_service_still_only_negotiates_on_session_post(workspace, setup):
    _, _, request = setup
    with start_service(workspace) as service, closing(_human(service, workspace)) as client:
        session_id = "ses_" + "1" * 32
        _error(client.call("PATCH", f"{_START}/{session_id}", {"name": "New"}), 404, "not_found")
        _error(client.call("POST", _START, request), 400, "invalid_request")
        client.negotiate(_OFFER)
        _error(client.call("DELETE", "/v3/permission-rules/rule"), 400, "invalid_request")


def test_rotated_credential_cannot_commit_awaited_check(workspace, setup):
    config, drivers, request = setup
    with start_service(workspace, sessions=config) as service:
        with closing(_human(service, workspace)) as client:
            created = _success(client.call("POST", _START, request), 201, "session")
        path = f"{_START}/{created['id']}"
        driver = drivers[0]
        driver.check_result.update(tool_version="2.0.0")
        driver.checking.clear()
        driver.resume_check.clear()

        def check():
            with closing(_human(service, workspace)) as client:
                return client.call("POST", f"{path}/actions", {"action": "check"})

        with ThreadPoolExecutor(max_workers=1) as executor:
            result = executor.submit(check)
            try:
                assert driver.checking.wait(0.5)
                replacement = service.rotate_credential(workspace.human.endpoint_id)
            finally:
                driver.resume_check.set()
            _error(result.result(timeout=2), 401, "unauthorized")
        with closing(_socket_client(service, replacement)) as client:
            client.negotiate(_OFFER)
            unchanged = _success(client.call("GET", path), 200, "session")
            assert unchanged["toolVersion"] == created["toolVersion"]
            checked = _success(
                client.call("POST", f"{path}/actions", {"action": "check"}), 200, "session"
            )
            assert checked["toolVersion"] == "2.0.0"
        assert len(driver.opened) == 1
        assert not driver.deliveries
