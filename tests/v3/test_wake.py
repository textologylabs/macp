"""Wake on demand, with the fake connector acting as a provider with Wake."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shlex
import sys
import tempfile
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from conformance.connectors import FAKE, fake_manifest, fake_program
from jsonschema import Draft202012Validator, FormatChecker
from test_kernel import Client
from test_kernel import workspace as workspace

from macpd.api import session_routes, start_service
from macpd.process import ProcessLimits
from macpd.registry import CapabilityAbsent, Waker
from macpd.sessions.runtime import SessionConfig

_SCHEMAS = Path(__file__).resolve().parents[2] / "contracts" / "v3" / "schemas" / "process"
_PROVIDER = "example-agent"
_WAKE = {"major": 1, "minor": 0}
_LIMITS = ProcessLimits(
    request_timeout=5.0, initialize_timeout=5.0, shutdown_timeout=2.0, idle_timeout=0.5
)


@dataclass
class FakeAttester:
    provider_id: str = _PROVIDER
    label: str = "example-tool"

    def attest(self, request):
        return {"verified": True, "evidence": {"session": request["endpoint"]["hostRef"]}}


def _package(workspace):
    """A fresh provider package folder, so each config in a test reads its own manifest."""
    return Path(tempfile.mkdtemp(prefix="provider-", dir=workspace.path)) / _PROVIDER


def _provider_program(package, *args):
    """The fake connector offering the provider, as the package's provider program."""
    (package / "bin").mkdir(parents=True)
    program = package / "bin" / "provider"
    command = [sys.executable, "-I", "-B", str(FAKE), "--interfaces", "provider", *args]
    program.write_text(f'#!/bin/sh\nexec {shlex.join(command)} "$@"\n')
    program.chmod(0o755)


def _config(workspace, serves="provider", capabilities=None):
    """Sessions through the fake connector. ``serves`` names the program that has Wake."""
    capabilities = {"wake": _WAKE} if capabilities is None else capabilities
    offered = ",".join(f"{name}=1.0" for name in capabilities)
    wake_args = ("--capabilities", offered, "--trace") if offered else ("--trace",)
    connector_args: tuple[str, ...] = ("--trace",)
    overrides: dict[str, object] = {"capabilities": capabilities}
    package = _package(workspace)
    if serves == "provider":
        _provider_program(package, *wake_args)
        overrides["command"] = {"executable": "bin/provider"}
    else:
        package.mkdir(parents=True)
        connector_args = wake_args
    (package / "provider.json").write_text(json.dumps(fake_manifest(**overrides)))
    return SessionConfig(
        workspace.path / "scratch",
        connectors={"fake": fake_program(*connector_args)},
        providers=(package,),
        limits=_LIMITS,
    )


def _trace(workspace, serves="provider"):
    key = f"provider:{_PROVIDER}" if serves == "provider" else f"connector:{_PROVIDER}:fake"
    path = workspace.path / "scratch" / hashlib.sha256(key.encode()).hexdigest() / "trace.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _requests(trace, method):
    return [message for message in trace if message.get("method") == method]


def _wait(condition, description, timeout=10):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"Timed out waiting for {description}")
        time.sleep(0.02)


def _attested(service, host_ref="host-1"):
    chat = service.register_endpoint("some-tool", "A chat", host_ref=host_ref)
    assert service.attest_endpoint(chat.endpoint_id, FakeAttester())
    return chat


def _send(service, workspace, conversation, topic, key):
    payload = dict(
        destination=dict(kind="direct", conversationId=conversation, topicId=topic),
        body={"text": "New mail"},
        intent="send",
        mentions=[],
        idempotencyKey=key,
    )
    with closing(Client(service.socket_path, workspace.human.token)) as owner:
        owner.negotiate()
        status, receipt = owner.call("POST", "/v3/messages", payload)
    assert status == 201, receipt
    return receipt["messageId"]


def _mail(service, workspace, chat, key):
    return _send(service, workspace, chat.conversation_id, chat.topic_id, key)


def _states(service):
    store = service._store
    with store.condition:
        rows = store.rows("SELECT message, state FROM wakes ORDER BY position")
    return {row["message"]: row["state"] for row in rows}


def _schema(name):
    return Draft202012Validator(
        json.loads((_SCHEMAS / f"{name}.json").read_text()), format_checker=FormatChecker()
    )


@pytest.mark.parametrize("serves", ["provider", "connector"])
def test_new_mail_starts_the_program_with_wake_and_wakes_once(workspace, serves):
    with start_service(workspace, sessions=_config(workspace, serves)) as service:
        chat = _attested(service)
        time.sleep(0.3)
        # Nothing runs only to wait for mail.
        assert _trace(workspace, serves) == []
        first = _mail(service, workspace, chat, "mail-1")
        _wait(
            lambda: len(_requests(_trace(workspace, serves), "capability/wake/deliver")) == 1,
            "a wake",
        )
        trace = _trace(workspace, serves)
        [request] = _requests(trace, "capability/wake/deliver")
        assert request["params"] == {
            "endpoint": {"address": chat.endpoint_id, "hostRef": "host-1"},
            "messageId": first,
            "conversationId": chat.conversation_id,
        }
        _schema("capability-wake-deliver-request").validate(request)
        _wait(
            lambda: any(
                m.get("id") == request["id"] and "result" in m for m in _trace(workspace, serves)
            ),
            "the wake answer",
        )
        [answer] = [
            m for m in _trace(workspace, serves) if m.get("id") == request["id"] and "result" in m
        ]
        _schema("capability-wake-deliver-response").validate(answer)
        assert answer["result"] == {"outcome": "woken"}
        _wait(lambda: _states(service) == {first: "woken"}, "the settled wake")

        # The program stops when idle, and the next message starts it again.
        _wait(lambda: _requests(_trace(workspace, serves), "shutdown"), "the idle stop")
        second = _mail(service, workspace, chat, "mail-2")
        _wait(lambda: _states(service) == {first: "woken", second: "woken"}, "the second wake")
        time.sleep(0.3)
        trace = _trace(workspace, serves)
        assert [m["params"]["messageId"] for m in _requests(trace, "capability/wake/deliver")] == [
            first,
            second,
        ]
        assert len(_requests(trace, "initialize")) == 2


def test_a_restart_sends_no_wake_twice(workspace):
    config = _config(workspace)
    with start_service(workspace, sessions=config) as service:
        chat = _attested(service)
        first = _mail(service, workspace, chat, "mail-1")
        _wait(lambda: _states(service) == {first: "woken"}, "the first wake")
    with start_service(workspace, sessions=config) as service:
        time.sleep(0.3)
        second = _mail(service, workspace, chat, "mail-2")
        _wait(lambda: _states(service) == {first: "woken", second: "woken"}, "the second wake")
        time.sleep(0.3)
    wakes = _requests(_trace(workspace), "capability/wake/deliver")
    assert [m["params"]["messageId"] for m in wakes] == [first, second]


def test_mail_from_before_an_endpoint_was_verified_never_wakes_it(workspace):
    with start_service(workspace, sessions=_config(workspace)) as service:
        chat = service.register_endpoint("some-tool", "A chat", host_ref="host-1")
        _mail(service, workspace, chat, "mail-1")
        _mail(service, workspace, chat, "mail-2")
        time.sleep(0.3)
        assert service.attest_endpoint(chat.endpoint_id, FakeAttester())
        last = _mail(service, workspace, chat, "mail-3")
        _wait(lambda: _states(service) == {last: "woken"}, "the wake for the last message")
        time.sleep(0.3)
        wakes = _requests(_trace(workspace), "capability/wake/deliver")
        assert [m["params"]["messageId"] for m in wakes] == [last]


def test_mail_from_before_the_provider_had_wake_never_wakes(workspace):
    with start_service(workspace, sessions=_config(workspace, "connector", {})) as service:
        chat = _attested(service)
        _mail(service, workspace, chat, "mail-1")
        time.sleep(0.3)
    with start_service(workspace, sessions=_config(workspace, "connector")) as service:
        time.sleep(0.3)
        assert _states(service) == {}
        last = _mail(service, workspace, chat, "mail-2")
        _wait(lambda: _states(service) == {last: "woken"}, "the wake for the new message")
        time.sleep(0.3)
    wakes = _requests(_trace(workspace, "connector"), "capability/wake/deliver")
    assert [m["params"]["messageId"] for m in wakes] == [last]


def test_only_endpoints_of_a_provider_with_wake_are_woken(workspace):
    with start_service(workspace, sessions=_config(workspace)) as service:
        guest = service.register_endpoint("some-tool", "A guest", host_ref="host-2")
        actor = service._store.authenticate(workspace.human.token)
        started = session_routes._reserve(
            service._store, actor, "start-1", "digest", fake_manifest()
        )
        _mail(service, workspace, guest, "mail-guest")
        _send(service, workspace, started["conversation"], _topic(service, started), "mail-managed")
        time.sleep(0.5)
        assert _trace(workspace) == []
        assert _states(service) == {}


def test_a_provider_without_wake_is_never_started_for_mail(workspace):
    with start_service(workspace, sessions=_config(workspace, capabilities={})) as service:
        chat = _attested(service)
        _mail(service, workspace, chat, "mail-1")
        time.sleep(0.5)
        assert _trace(workspace) == []
        assert _states(service) == {}


def _topic(service, started):
    store = service._store
    with store.condition:
        row = store.row("SELECT id FROM topics WHERE conversation = ?", started["conversation"])
    return row["id"]


@dataclass
class FakeRouter:
    answers: dict = field(default_factory=dict)
    calls: list = field(default_factory=list)
    gate: asyncio.Event | None = None

    async def call(self, endpoint, capability, verb, params):
        self.calls.append((endpoint, capability, verb, params["messageId"]))
        if self.gate is not None:
            await self.gate.wait()
        answer = self.answers.get(params["messageId"], {"outcome": "woken"})
        if isinstance(answer, BaseException):
            raise answer
        return answer


async def _settle(waker, service, count):
    for _ in range(200):
        waker.pulse()
        await asyncio.sleep(0.01)
        states = _states(service)
        if (
            len(states) == count
            and "pending" not in states.values()
            and "sending" not in states.values()
        ):
            return states
    raise AssertionError("Timed out waiting for the wakes to settle")


def test_each_wake_is_sent_once_and_settled_with_its_outcome(workspace):
    with start_service(workspace) as service:
        chat = _attested(service)
        other = _attested(service, "host-2")
        messages = [_mail(service, workspace, chat, f"mail-{n}") for n in range(6)]
        elsewhere = _mail(service, workspace, other, "mail-other")
        router = FakeRouter(
            {
                messages[1]: {"outcome": "awake"},
                messages[2]: {"outcome": "unreachable"},
                messages[3]: CapabilityAbsent("wake"),
                messages[4]: RuntimeError("program stopped"),
                messages[5]: {"outcome": "something else"},
            }
        )

        async def run():
            waker = Waker(service._store, router, [_PROVIDER])
            router.gate = asyncio.Event()
            waker.pulse()
            waker.pulse()
            await asyncio.sleep(0.05)
            # One wake in flight per endpoint; the next waits for its answer.
            assert sorted(call[3] for call in router.calls) == sorted([messages[0], elsewhere])
            router.gate.set()
            states = await _settle(waker, service, 7)
            for _ in range(5):
                waker.pulse()
                await asyncio.sleep(0.01)
            await waker.close()
            return states

        states = asyncio.run(run())
        assert states == {
            messages[0]: "woken",
            messages[1]: "awake",
            messages[2]: "unreachable",
            messages[3]: "absent",
            messages[4]: "failed",
            messages[5]: "failed",
            elsewhere: "woken",
        }
        assert sorted(call[3] for call in router.calls) == sorted([*messages, elsewhere])
        assert {call[:3] for call in router.calls} == {
            (chat.endpoint_id, "wake", "deliver"),
            (other.endpoint_id, "wake", "deliver"),
        }


def test_a_wake_in_flight_at_a_stop_is_not_resent(workspace):
    with start_service(workspace) as service:
        chat = _attested(service)
        message = _mail(service, workspace, chat, "mail-1")
        router = FakeRouter(gate=None)

        async def cut_off():
            router.gate = asyncio.Event()
            waker = Waker(service._store, router, [_PROVIDER])
            waker.pulse()
            await asyncio.sleep(0.05)
            await waker.close()

        asyncio.run(cut_off())
        assert _states(service) == {message: "sending"}

        async def restart():
            waker = Waker(service._store, router, [_PROVIDER])
            waker.recover()
            for _ in range(5):
                waker.pulse()
                await asyncio.sleep(0.01)
            await waker.close()

        asyncio.run(restart())
        assert _states(service) == {message: "unknown"}
        assert [call[3] for call in router.calls] == [message]
