"""Provider-neutral adapter conformance exercised through the packaged APIs."""

from dataclasses import replace
from hashlib import sha256

import pytest

from macpd.adapters import (
    AdapterDenied,
    AdapterRuntime,
    HostAttestation,
    HostIdentity,
    ManagedBrief,
    SteeringManager,
    discover,
    inspect_manifest,
)

EXACT = HostIdentity("test-host", "install-a", "chat-1")
SIBLING = replace(EXACT, conversation="chat-2")

MANIFEST = """{
  "manifestVersion": 1,
  "id": "test.host",
  "version": "1.0.0",
  "hostKind": "test-host",
  "wire": [{"major": 3, "minMinor": 0, "maxMinor": 0}],
  "entrypoint": "bin/run",
  "capabilities": ["register", "collect", "receipt", "reply", "idle-activation"]
}"""


class TestHostSurface:
    """Opaque observation handles issued by an independent fixture authority."""

    __test__ = False

    def __init__(self):
        self.observations = {}
        self.now = 50.0

    def observe(self, purpose, subject, value, *, identity=EXACT):
        handle = str(len(self.observations)).encode()
        self.observations[handle] = HostAttestation(
            identity,
            purpose,
            subject,
            value,
            "native-test-surface",
            "1",
            "native-agent",
        )
        return handle

    def verify(self, handle):
        return self.observations.get(handle)

    def clock(self):
        return self.now


@pytest.fixture
def context(tmp_path):
    surface = TestHostSurface()
    runtime = AdapterRuntime(tmp_path / "private", surface.verify, clock=surface.clock)
    return surface, runtime


def pair(runtime, host):
    challenge = runtime.challenge(EXACT)
    proof = host.observe("pairing", challenge.challenge_id, challenge.nonce)
    return runtime.register(challenge.challenge_id, proof)


def test_discovery_is_declarative_and_checks_bounds_paths_and_compatibility(tmp_path):
    package = tmp_path / "package"
    binary = package / "bin"
    binary.mkdir(parents=True)
    marker = tmp_path / "executed"
    entry = binary / "run"
    entry.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    entry.chmod(0o700)
    manifest = package / "adapter-manifest.json"
    manifest.write_text(MANIFEST)
    discovery = discover((package,), {"test.host": (entry,)})
    assert discovery[0].state == "detected" and discovery[0].manifest.supports(3, 0)
    assert not marker.exists()
    assert discover((package,), {}, wire=(4, 0))[0].state == "incompatible"
    duplicate_range = MANIFEST.replace(
        '"maxMinor": 0}]',
        '"maxMinor": 0}, {"major": 3, "minMinor": 1, "maxMinor": 2}]',
    )
    for contents in (
        MANIFEST + " " * 65536,
        duplicate_range,
        MANIFEST.replace('"id":', '"id": 1, "id":'),
    ):
        manifest.write_text(contents)
        assert discover((package,), {})[0].state == "invalid"
    manifest.write_text(MANIFEST)
    entry.unlink()
    entry.symlink_to(tmp_path / "outside")
    (tmp_path / "outside").write_bytes(b"outside")
    with pytest.raises(ValueError, match="canonical"):
        inspect_manifest(package)


def test_exact_native_pairing_one_time_private_and_expiring(context):
    host, runtime = context
    assert runtime.active_binding(EXACT) is None
    challenge = runtime.challenge(EXACT, ttl=1)
    for wrong in (SIBLING, replace(EXACT, installation="other"), replace(EXACT, provider="other")):
        proof = host.observe("pairing", challenge.challenge_id, challenge.nonce, identity=wrong)
        with pytest.raises(AdapterDenied):
            runtime.register(challenge.challenge_id, proof)
    for proof in (
        challenge.nonce.encode(),
        host.observe("pairing", "unrelated-thread", challenge.nonce),
        host.observe("human-input", challenge.challenge_id, challenge.nonce),
    ):
        with pytest.raises(AdapterDenied):
            runtime.register(challenge.challenge_id, proof)
    proof = host.observe("pairing", challenge.challenge_id, challenge.nonce)
    host.now = challenge.expires_at
    with pytest.raises(AdapterDenied):
        runtime.register(challenge.challenge_id, proof)

    challenge = runtime.challenge(EXACT)
    proof = host.observe("pairing", challenge.challenge_id, challenge.nonce)
    binding = runtime.register(challenge.challenge_id, proof)
    assert binding.identity == EXACT
    assert challenge.nonce not in repr(challenge)
    with pytest.raises(AdapterDenied):
        runtime.register(challenge.challenge_id, proof)
    assert runtime.active_binding(EXACT) == binding
    assert runtime.active_binding(SIBLING) is None
    runtime.revoke(binding.binding_id)
    assert runtime.active_binding(EXACT) is None


def test_lost_ack_restart_deduplication_handoff_and_verified_rotation(context, tmp_path):
    host, runtime = context
    binding = pair(runtime, host)
    scopes = frozenset({"collect", "receipt"})

    def entitled(identity, delivery):
        return (identity, delivery) == (EXACT, "d1")

    lease = runtime.lease(binding.binding_id, scopes, expected_epoch=0)
    receipt = runtime.store(lease, "d1", b"one")
    host.now += 10
    assert runtime.store(lease, "d1", b"one") == receipt
    with pytest.raises(ValueError, match="different bytes"):
        runtime.store(lease, "d1", b"substitution")
    with pytest.raises(AdapterDenied):
        runtime.authorize(lease, "reply")

    restarted = AdapterRuntime(tmp_path / "private", host.verify, clock=host.clock)
    assert restarted.pending_receipts(lease) == (receipt,)
    assert restarted.pending_deliveries(lease, authorize_delivery=entitled) == (("d1", b"one"),)

    rotation = restarted.prepare_rotation(binding.binding_id, scopes, expected_epoch=lease.epoch)
    with pytest.raises(AdapterDenied):
        restarted.pending_receipts(rotation.lease)
    wrong = host.observe("rotation", rotation.rotation_id, binding.binding_id, identity=SIBLING)
    with pytest.raises(AdapterDenied):
        restarted.activate_rotation(rotation, wrong)
    assert restarted.pending_receipts(lease) == (receipt,)
    proof = host.observe("rotation", rotation.rotation_id, binding.binding_id)
    successor = restarted.activate_rotation(rotation, proof)
    assert restarted.activate_rotation(rotation, proof) == successor
    for stale in (lease, replace(successor, token=lease.token)):
        with pytest.raises(AdapterDenied):
            restarted.acknowledge(stale, "d1")
        with pytest.raises(AdapterDenied):
            restarted.store(stale, "d2", b"old adapter")
    assert restarted.pending_receipts(successor) == (receipt,)
    restarted.acknowledge(successor, "d1")
    assert restarted.pending_deliveries(successor, authorize_delivery=entitled) == (("d1", b"one"),)
    restarted.hand_off(successor, "d1")
    assert restarted.pending_deliveries(successor, authorize_delivery=entitled) == ()
    assert restarted.store(successor, "d1", b"one") == receipt
    assert restarted.pending_receipts(successor) == ()
    restarted.store(successor, "revoked-room-delivery", b"restricted context")
    assert restarted.pending_deliveries(successor, authorize_delivery=entitled) == ()
    assert restarted.pending_deliveries(successor, authorize_delivery=lambda *_: True) == ()
    restarted.revoke(binding.binding_id)
    with pytest.raises(AdapterDenied):
        restarted.pending_deliveries(successor, authorize_delivery=entitled)
    repaired = pair(restarted, host)
    assert repaired.binding_id != binding.binding_id


def test_wake_consent_evidence_and_unknown_result_survive_restart(context, tmp_path):
    host, runtime = context
    binding = pair(runtime, host)
    lease = runtime.lease(
        binding.binding_id, frozenset({"collect", "idle-activation"}), expected_epoch=0
    )
    runtime.store(lease, "d1", b"request")
    calls = []

    def authorize(identity, delivery, key):
        calls.append((identity, delivery, key))
        return delivery != "d2"

    def begin(instance, delivery, key):
        return instance.begin_wake(lease, delivery, key, authorize_activation=authorize)

    assert begin(runtime, "d1", "wake-key")[0].outcome == "pull-on-resume"
    assert not calls
    probe = runtime.capability_challenge(binding.binding_id, "idle-activation")
    capability = host.observe("capability", probe.challenge_id, probe.expected_value)
    runtime.record_capability(probe, capability)
    with pytest.raises(AdapterDenied):
        runtime.record_capability(probe, capability)
    assert runtime.capability_evidence(binding.binding_id)[0].attribution == "native-agent"
    runtime.store(lease, "d2", b"request outside opt-in")
    assert begin(runtime, "d2", "other-key")[0].outcome == "pull-on-resume"
    runtime.observe_host(binding.binding_id, surface=binding.surface, version="1", connected=False)
    assert not runtime.capability_evidence(binding.binding_id)[0].connected
    assert begin(runtime, "d1", "wake-key")[0].outcome == "pull-on-resume"
    runtime.observe_host(binding.binding_id, surface=binding.surface, version="1", connected=True)
    wake, invoke = begin(runtime, "d1", "wake-key")
    assert wake.outcome == "unknown" and invoke

    restarted = AdapterRuntime(tmp_path / "private", host.verify)
    assert begin(restarted, "d1", "wake-key") == (wake, False)
    assert calls == [(EXACT, "d2", "other-key"), (EXACT, "d1", "wake-key")]
    with pytest.raises(ValueError, match="already used"):
        begin(restarted, "d1", "new-key")
    with pytest.raises(AdapterDenied):
        restarted.confirm_wake(
            lease, "wake-key", host.observe("wake", "wake-key", "turn", identity=SIBLING)
        )
    confirmed = restarted.confirm_wake(lease, "wake-key", host.observe("wake", "wake-key", "turn"))
    assert confirmed.host_turn_id == "turn" and confirmed.outcome == "confirmed"
    assert begin(restarted, "d1", "wake-key") == (confirmed, False)
    runtime.observe_host(binding.binding_id, surface=binding.surface, version="2", connected=True)
    runtime.store(lease, "d3", b"request after upgrade")
    assert runtime.capability_evidence(binding.binding_id) == ()
    assert begin(runtime, "d3", "upgrade-key")[0].outcome == "pull-on-resume"


def test_publish_requires_native_provenance_payload_binding_and_reply_scope(context):
    host, runtime = context
    binding = pair(runtime, host)
    lease = runtime.lease(binding.binding_id, frozenset({"reply"}), expected_epoch=0)
    published = []
    payload = b"verified answer"
    key = "stable-host-operation"

    def publish(identity, operation, body):
        published.append((identity, operation, body))
        return "broker-id"

    for purpose, identity, body in (
        ("human-input", EXACT, payload),
        ("reply", SIBLING, payload),
        ("reply", EXACT, b"modified answer"),
    ):
        proof = host.observe(purpose, key, sha256(payload).hexdigest(), identity=identity)
        with pytest.raises(AdapterDenied):
            runtime.publish_reply(lease, key, body, proof, publish=publish)
    assert published == []
    proof = host.observe("reply", key, sha256(payload).hexdigest())
    assert runtime.publish_reply(lease, key, payload, proof, publish=publish) == "broker-id"
    assert published == [(EXACT, key, payload)]


def make_preview(manager, desired, *, previous=None, relative="instructions.md"):
    return manager.preview(
        EXACT,
        relative,
        desired,
        previous=previous,
        scope="workspace",
        version_control_exposure="shared file",
        reload_instructions="reload exact session",
    )


def test_steering_requires_approval_preserves_bytes_and_verifies_actual_reload(tmp_path):
    target = tmp_path / "instructions.md"
    target.write_bytes(b"User text\r\nMore user text")
    host = TestHostSurface()
    brief = ManagedBrief("r1", "Shared brief")
    assert not list(tmp_path.glob(".macp-*"))
    declined = SteeringManager(tmp_path, lambda _: False, host.verify, clock=host.clock)
    no = make_preview(declined, brief)
    assert "Shared brief" in no.diff
    with pytest.raises(AdapterDenied):
        declined.apply(no)
    before = target.read_bytes()

    manager = SteeringManager(tmp_path, lambda _: True, host.verify, clock=host.clock)
    preview = make_preview(manager, brief)
    with pytest.raises(AdapterDenied):
        manager.apply(replace(preview))
    assert target.read_bytes() == before
    challenge = manager.apply(make_preview(manager, brief))
    installed = target.read_bytes()
    assert make_preview(manager, brief).action == "unchanged"
    wrong = host.observe(
        "reload", challenge.challenge_id, challenge.expected_value, identity=SIBLING
    )
    with pytest.raises(AdapterDenied):
        manager.confirm_reload(challenge.challenge_id, wrong)
    manager.decline_reload(challenge.challenge_id)
    proof = host.observe("reload", challenge.challenge_id, challenge.expected_value)
    with pytest.raises(AdapterDenied):
        manager.confirm_reload(challenge.challenge_id, proof)
    assert target.read_bytes() == installed

    reopened = SteeringManager(tmp_path, lambda _: True, host.verify, clock=host.clock)
    retry = reopened.retry_reload(make_preview(reopened, brief))
    proof = host.observe("reload", retry.challenge_id, retry.expected_value)
    assert reopened.confirm_reload(retry.challenge_id, proof)
    with pytest.raises(AdapterDenied):
        reopened.confirm_reload(retry.challenge_id, proof)
    reopened.apply(make_preview(reopened, None, previous=brief))
    assert target.read_bytes() == before


def test_steering_preserves_edited_blocks_and_disallows_stale_readonly_previews(tmp_path):
    host = TestHostSurface()
    manager = SteeringManager(tmp_path, lambda _: True, host.verify)
    base = ManagedBrief("r1", "Base text")
    new = ManagedBrief("r2", "New text")
    relative = "nested/brief.md"
    target = tmp_path / relative
    manager.apply(make_preview(manager, base, relative=relative))
    unmodified = target.read_bytes()
    edited = unmodified.replace(b"Base text", b"My edited managed content")
    target.write_bytes(edited)
    recovery = make_preview(manager, new, previous=base, relative=relative)
    assert recovery.action == "manual"
    assert "My edited managed content" in recovery.recovery_diffs[0]
    assert "New text" in recovery.recovery_diffs[1]
    disconnection = make_preview(manager, None, previous=base, relative=relative)
    assert disconnection.action == "manual"
    with pytest.raises(AdapterDenied):
        manager.apply(disconnection)
    assert target.read_bytes() == edited

    target.write_bytes(unmodified)
    stale = make_preview(manager, new, previous=base, relative=relative)
    target.write_bytes(edited)
    with pytest.raises(AdapterDenied, match="changed after preview"):
        manager.apply(stale)
    target.write_bytes(unmodified)
    target.chmod(0o400)
    with pytest.raises(PermissionError, match="read-only"):
        manager.apply(make_preview(manager, None, previous=base, relative=relative))
    assert target.read_bytes() == unmodified
    target.chmod(0o600)
    manager.apply(make_preview(manager, None, previous=base, relative=relative))
    assert not target.exists()


def test_steering_preserves_an_edited_padding_marker(tmp_path):
    manager = SteeringManager(tmp_path, lambda _: True, lambda _: None)
    target = tmp_path / "instructions.md"
    target.write_bytes(b"User text without newline")
    brief = ManagedBrief("r1", "Shared brief")
    manager.apply(make_preview(manager, brief))
    moved_block = b"<!--" + target.read_bytes().split(b"<!--", 1)[1] + b"More user text"
    target.write_bytes(moved_block)

    removal = make_preview(manager, None, previous=brief)
    assert removal.action == "manual"
    assert target.read_bytes() == moved_block
