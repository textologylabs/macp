"""Capability routing and the answer to what an endpoint can do."""

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field

import pytest
from test_kernel import workspace as workspace

from macpd import registry
from macpd.api import session_routes, start_service
from macpd.registry import CapabilityAbsent, CapabilityRouter, ProgramError
from macpd.store.wire import WireError

_MODES = {"major": 1, "minor": 2}


@dataclass
class FakeProgram:
    capabilities: dict
    answers: dict = field(default_factory=dict)
    calls: list = field(default_factory=list)

    async def request(self, method, params):
        self.calls.append((method, params))
        answer = self.answers.get(method, {"ok": True})
        if isinstance(answer, Exception):
            raise answer
        return answer


@dataclass
class FakePrograms:
    provider_program: FakeProgram | None = None
    connector_program: FakeProgram = field(default_factory=lambda: FakeProgram({}))
    asked: list = field(default_factory=list)

    async def provider(self, manifest):
        self.asked.append(("provider", manifest["id"]))
        assert self.provider_program is not None
        return self.provider_program

    async def connector(self, manifest, session):
        self.asked.append(("connector", manifest["id"], session))
        return self.connector_program


def _manifest(**capabilities):
    manifest = deepcopy(registry.provider("macp.claude-code"))
    manifest["capabilities"] = capabilities
    return manifest


def _started(service, workspace, key="start-1", provider=None):
    store = service._store
    actor = store.authenticate(workspace.human.token)
    with store.condition:
        provider = provider or registry.provider("macp.claude-code")
        return session_routes._reserve(store, actor, key, "digest", provider)["endpoint"]


def _route(service, manifest, programs):
    return CapabilityRouter(service._store, programs, lambda provider_id: manifest)


def test_builtin_provider_endpoint_reports_its_provider_and_capabilities(workspace):
    with start_service(workspace) as service:
        endpoint = _started(service, workspace)
        assert service.endpoint_capabilities(endpoint) == {
            "endpointId": endpoint,
            "provider": "macp.claude-code",
            "capabilities": {"keepalive": {"major": 1, "minor": 0}},
        }


def test_declared_capabilities_are_answered_with_their_versions(workspace):
    with start_service(workspace) as service:
        endpoint = _started(service, workspace)
        manifest = _manifest(modes=_MODES, wake={"major": 1, "minor": 0})
        store = service._store
        with store.condition:
            answer = registry.endpoint_capabilities(store, endpoint, lambda _: manifest)
        assert answer["capabilities"] == {
            "modes": {"major": 1, "minor": 2},
            "wake": {"major": 1, "minor": 0},
        }
        router = _route(service, manifest, FakePrograms())
        assert router.has(endpoint, "modes") == _MODES
        assert router.has(endpoint, "discovery") is None


def test_endpoints_without_a_provider_have_no_capabilities(workspace):
    with start_service(workspace) as service:
        guest = service.register_endpoint("some-tool", "A chat")
        assert service.endpoint_capabilities(guest.endpoint_id) == {
            "endpointId": guest.endpoint_id,
            "capabilities": {},
        }
        owner = workspace.human.endpoint_id
        assert service.endpoint_capabilities(owner)["capabilities"] == {}
        endpoint = _started(service, workspace)
        store = service._store
        with store.condition:
            gone = registry.endpoint_capabilities(store, endpoint, lambda _: None)
        assert gone == {"endpointId": endpoint, "capabilities": {}}
        with pytest.raises(WireError):
            service.endpoint_capabilities("agent_missing")


def test_router_sends_a_connector_capability_to_the_connector(workspace):
    with start_service(workspace) as service:
        endpoint = _started(service, workspace)
        connector = FakeProgram({"modes": _MODES}, {"capability/modes/list": {"modes": []}})
        programs = FakePrograms(connector_program=connector)
        router = _route(service, _manifest(modes=_MODES), programs)
        result = asyncio.run(router.call(endpoint, "modes", "list", {"sessionId": "ses_1"}))
        assert result == {"modes": []}
        assert connector.calls == [("capability/modes/list", {"sessionId": "ses_1"})]
        assert programs.asked == [("connector", "macp.claude-code", None)]


def test_router_prefers_the_provider_program_and_falls_back_to_the_connector(workspace):
    with start_service(workspace) as service:
        endpoint = _started(service, workspace)
        manifest = _manifest(modes=_MODES, wake={"major": 1, "minor": 0})
        manifest["command"] = {"executable": "bin/provider"}
        provider = FakeProgram({"wake": {"major": 1, "minor": 0}})
        connector = FakeProgram({"modes": _MODES})
        programs = FakePrograms(provider_program=provider, connector_program=connector)
        router = _route(service, manifest, programs)
        asyncio.run(router.call(endpoint, "wake", "deliver", {"messageId": "msg_1"}))
        asyncio.run(router.call(endpoint, "modes", "set", {"modeId": "plan"}))
        assert provider.calls == [("capability/wake/deliver", {"messageId": "msg_1"})]
        assert connector.calls == [("capability/modes/set", {"modeId": "plan"})]


def test_a_new_capability_needs_only_generic_routing(workspace):
    with start_service(workspace) as service:
        endpoint = _started(service, workspace)
        version = {"major": 1, "minor": 0}
        connector = FakeProgram({"attachments": version})
        router = _route(
            service, _manifest(attachments=version), FakePrograms(connector_program=connector)
        )
        asyncio.run(router.call(endpoint, "attachments", "list_kinds", {}))
        assert connector.calls == [("capability/attachments/list_kinds", {})]


def test_absent_capabilities_are_reported_as_absent(workspace):
    with start_service(workspace) as service:
        endpoint = _started(service, workspace)
        guest = service.register_endpoint("some-tool", "A chat").endpoint_id
        programs = FakePrograms(connector_program=FakeProgram({"modes": _MODES}))
        router = _route(service, _manifest(modes=_MODES), programs)
        for target, capability, verb in [
            (endpoint, "wake", "deliver"),  # not declared
            (guest, "modes", "list"),  # no provider
            (endpoint, "Modes", "list"),  # not a capability name
            (endpoint, "modes", "list/other"),  # not a verb
        ]:
            with pytest.raises(CapabilityAbsent):
                asyncio.run(router.call(target, capability, verb, {}))
        assert programs.asked == []
        # Declared but not implemented by the running connector.
        programs.connector_program = FakeProgram({})
        with pytest.raises(CapabilityAbsent):
            asyncio.run(router.call(endpoint, "modes", "list", {}))
        # The connector answers method not found.
        programs.connector_program = FakeProgram(
            {"modes": _MODES}, {"capability/modes/list": ProgramError(-32601, "Method not found")}
        )
        with pytest.raises(CapabilityAbsent):
            asyncio.run(router.call(endpoint, "modes", "list", {}))


def test_other_program_errors_are_not_absence(workspace):
    with start_service(workspace) as service:
        endpoint = _started(service, workspace)
        failure = ProgramError(-32000, "Session failed")
        connector = FakeProgram({"modes": _MODES}, {"capability/modes/set": failure})
        router = _route(service, _manifest(modes=_MODES), FakePrograms(connector_program=connector))
        with pytest.raises(ProgramError) as raised:
            asyncio.run(router.call(endpoint, "modes", "set", {}))
        assert raised.value.code == -32000
