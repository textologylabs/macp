"""Canonical session identity and private reservation invariants."""

import hashlib
from dataclasses import replace

import pytest

from macp import session_ids
from macp.session_ids import (
    HostBinding,
    Reservation,
    SessionIdError,
    TitleObservation,
    allocate_reservation,
    checked_address,
    find_binding,
    normalize_title,
    read_reservation,
    reservations,
    write_reservation,
)


@pytest.mark.parametrize(
    "address", ["codex", "codex:build-review", "claude:" + "A" * 32, "codex:" + "a" * 40]
)
def test_canonical_validator_distinguishes_new_routes_from_legacy_slugs(address):
    with pytest.raises(SessionIdError, match="canonical MACP session address"):
        checked_address(address)


def test_host_hash_uses_exact_bytes_and_stable_provider_domain():
    binding = HostBinding("codex", "codex", "Opaque:Nätive-Id")
    payload = "macp:session-id:v2.1\0codex\0codex\0Opaque:Nätive-Id".encode()
    expected = f"codex:{hashlib.sha256(payload).hexdigest()[:32]}"
    assert checked_address(binding.address) == expected
    assert HostBinding("codex", "codex", "opaque:nätive-id").address != expected
    assert "Nätive" not in repr(binding)
    with pytest.raises(SessionIdError, match="native session identity"):
        HostBinding("codex", "codex", "native\0id")
    with pytest.raises(SessionIdError, match="native provider"):
        HostBinding("claude", "codex", "opaque-id")
    with pytest.raises(SessionIdError, match="project locator"):
        HostBinding("claude", "claude-code", "opaque-id", "../sibling-project")


def test_title_lookup_trims_normalizes_and_casefolds_without_changing_interior_space():
    display, key = normalize_title("  STRAße  Cafe\u0301  ")
    assert display == "STRAße  Café"
    assert key == normalize_title("strasse  CAFÉ")[1] == "strasse  café"
    assert key != normalize_title("strasse café")[1]


def test_title_observation_orders_timestamps_or_verified_same_source_offsets():
    unknown = TitleObservation("Cached title", 0, 3)
    known = replace(unknown, source="a" * 64)
    appended = replace(known, title="Appended title", ordinal=5)
    replaced = replace(appended, source="b" * 64)
    assert appended.newer_than(known)
    assert not appended.newer_than(unknown)
    assert not replaced.newer_than(known)
    assert replace(replaced, updated_ns=9).newer_than(known)
    assert not unknown.newer_than(replace(known, updated_ns=9))
    assert TitleObservation.parse(appended.wire()) == appended
    assert (
        TitleObservation.parse({"title": "Cached title", "updated_ns": 0, "ordinal": 3}) == unknown
    )


@pytest.mark.parametrize(
    "title", ["", "  ", "bad\nline", "bad\rline", "\u202eTitle", "Title\u2028", "Title\0"]
)
def test_controls_or_empty_titles_never_become_lookup_keys(title):
    with pytest.raises(SessionIdError, match="title"):
        normalize_title(title)


def test_reservations_round_trip_private_evidence_and_preserve_duplicate_titles(tmp_path):
    first = HostBinding("codex", "codex", "unique-native-one")
    second = HostBinding("codex", "codex", "unique-native-two")
    saved = allocate_reservation(
        tmp_path,
        "codex",
        "Shared Title",
        binding=first,
        observation=TitleObservation("Shared Title", 9, 2),
    )
    twin = allocate_reservation(tmp_path, "codex", "Shared Title", binding=second)
    assert saved.address != twin.address
    assert Reservation.parse(saved.wire()) == saved
    write_reservation(tmp_path, saved)
    write_reservation(tmp_path, twin)
    assert set(reservations(tmp_path, agent="codex")) == {saved, twin}
    assert find_binding(tmp_path, first) == saved
    path = tmp_path / "routing" / "ids" / f"{saved.address.replace(':', '-')}.json"
    assert path.stat().st_mode & 0o077 == 0
    renamed = replace(saved, title="New Title", status="retired")
    write_reservation(tmp_path, renamed)
    assert allocate_reservation(tmp_path, "codex", "Another label", binding=first) == renamed


def test_claude_locator_is_observation_scope_and_not_part_of_permanent_id(tmp_path):
    unlocated = HostBinding("claude", "claude-code", "opaque-session")
    located = replace(unlocated, project="-scratch-project")
    assert located.same_host(unlocated)
    assert located != unlocated and located.address == unlocated.address
    first = Reservation(unlocated.address, "Native label", binding=unlocated)
    write_reservation(tmp_path, first)
    assert find_binding(tmp_path, located) == first
    second = replace(first, binding=located)
    write_reservation(tmp_path, second)
    assert read_reservation(tmp_path, located.address) == second


def test_truncated_collision_checks_full_binding_before_reuse(tmp_path, monkeypatch):
    first = HostBinding("codex", "codex", "native-one")
    second = HostBinding("codex", "codex", "native-two")
    address = first.address
    monkeypatch.setattr(session_ids, "hosted_address", lambda binding: address)
    write_reservation(tmp_path, Reservation(address, "First", binding=first))
    with pytest.raises(SessionIdError, match="collides"):
        allocate_reservation(tmp_path, "codex", "Second", binding=second)
    with pytest.raises(SessionIdError, match="collides"):
        write_reservation(tmp_path, Reservation(address, "Second", binding=second))
    assert read_reservation(tmp_path, address).binding == first


def test_generated_id_resamples_even_retired_reservations(tmp_path, monkeypatch):
    former = Reservation("claude:" + "a" * 32, "Former label", status="retired")
    write_reservation(tmp_path, former)
    values = iter(["a" * 32, "b" * 32])

    def random_bytes(length):
        assert length == 16
        return next(values)

    monkeypatch.setattr(session_ids.secrets, "token_hex", random_bytes)
    current = allocate_reservation(tmp_path, "claude", "Current label")
    assert checked_address(current.address) == "claude:" + "b" * 32
    assert read_reservation(tmp_path, former.address) == former
    assert read_reservation(tmp_path, current.address) is None


def test_malformed_reservation_does_not_block_unrelated_exact_address(tmp_path):
    good = Reservation("codex:" + "0" * 32, "Valid")
    wrong = Reservation("claude:" + "1" * 32, "Wrong address")
    write_reservation(tmp_path, good)
    path = tmp_path / "routing" / "ids" / f"claude-{'2' * 32}.json"
    path.write_bytes(wrong.wire())
    with pytest.raises(SessionIdError, match="reservation filename"):
        read_reservation(tmp_path, "claude:" + "2" * 32)
    assert read_reservation(tmp_path, good.address) == good
    assert list(reservations(tmp_path, agent="codex")) == [good]
