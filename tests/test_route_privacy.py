"""Routing probes stay within the participant and provider bindings."""

import json
import os
import re
from datetime import timedelta

import pytest

from macp import claude_session, cli, session_ids


def run(macp, capsys, *command):
    args = cli.parser().parse_args(command)
    method = "send" if args.command == "ack" else args.command
    result = getattr(macp, method)(args)
    return result, capsys.readouterr().out


def register(macp, capsys, agent, *options):
    _, result = run(macp, capsys, "register", "--as", agent, "--json", *options)
    return json.loads(result)


def credential(registration):
    return "--as", registration["address"], "--token", registration["token"]


def test_reserved_claude_scope_rejects_same_uuid_in_a_sibling_project(
    tmp_path, monkeypatch, capsys
):
    macp = cli.Macp(tmp_path / "runtime")
    monkeypatch.chdir(tmp_path)
    identity = "97f39092-c57a-4512-aec1-17a849df76fb"
    configuration = tmp_path / "native"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(configuration))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", identity)

    def transcript(name, title, *, padding=""):
        project = tmp_path / name
        project.mkdir()
        locator = re.sub(r"[^a-zA-Z0-9]", "-", str(project.resolve()))
        scope = configuration / "projects" / locator
        scope.mkdir(parents=True)
        row = {"type": "custom-title", "sessionId": identity, "customTitle": title}
        (scope / f"{identity}.jsonl").write_text(padding + json.dumps(row) + "\n")
        return project, scope

    original, original_scope = transcript("original", "Trusted")
    sibling, decoy = transcript("sibling", "Decoy", padding='{"type":"assistant"}\n' * 30)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(original))
    first = register(macp, capsys, "claude", "--detect-host")
    address = first["address"]
    record_path = macp.record_path(address)
    record = json.loads(record_path.read_text())
    record["started"] = cli.utc(cli.now() - timedelta(hours=3))
    record["last-scan"] = cli.utc(cli.now() - timedelta(hours=2))
    record_path.write_text(json.dumps(record))
    before = record_path.read_bytes()
    reservation = session_ids.read_reservation(macp.root, address)

    observe = claude_session.metadata_snapshot
    decoy_scopes = {(decoy.stat().st_dev, decoy.stat().st_ino)}

    def refuse_decoy_read(path, *, dir_fd=None):
        native_dir = os.fstat(dir_fd)
        assert (native_dir.st_dev, native_dir.st_ino) not in decoy_scopes
        return observe(path, dir_fd=dir_fd)

    monkeypatch.setattr(claude_session, "metadata_snapshot", refuse_decoy_read)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(sibling))
    with pytest.raises(cli.Refused, match="native project differs"):
        register(macp, capsys, "claude", "--detect-host")
    assert capsys.readouterr().out == ""
    assert record_path.read_bytes() == before
    assert session_ids.read_reservation(macp.root, address) == reservation

    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(original))
    alternate = tmp_path / "unrelated-native-home"
    scope = alternate / "projects" / original_scope.name
    scope.mkdir(parents=True)
    (scope / f"{identity}.jsonl").write_text(
        json.dumps({"type": "custom-title", "sessionId": identity, "customTitle": "Different home"})
        + "\n"
    )
    decoy_scopes.add((scope.stat().st_dev, scope.stat().st_ino))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(alternate))
    assert macp.observe_recipients("claude") == []
    with pytest.raises(cli.Refused, match="native directory differs"):
        register(macp, capsys, "claude", "--detect-host")
    assert record_path.read_bytes() == before
    assert session_ids.read_reservation(macp.root, address) == reservation

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(configuration))
    returned = register(macp, capsys, "claude", "--detect-host")
    assert returned["address"] == address
    assert returned["token"] != first["token"]
    assert session_ids.read_reservation(macp.root, address).title == "Trusted"


def test_current_commands_never_read_historical_bare_claim_or_opening_body(
    tmp_path, monkeypatch, capsys
):
    macp = cli.Macp(tmp_path / "runtime")
    monkeypatch.chdir(tmp_path)
    origin = register(macp, capsys, "claude", "--title", "Current origin")
    recipient = register(macp, capsys, "codex", "--title", "Current recipient")
    stamp = "20300101T120000Z"
    thread = f"{stamp}__{origin['address']}__codex__historical-bare"
    historical = macp.inbox / thread
    historical.mkdir(parents=True)
    opening = f"{stamp}__{origin['address']}__1.md"
    (historical / opening).write_text(
        f"From: {origin['address']}\nTo: codex\nRe: —\nMACP: 2.0\n"
        "Type: request\nComplete: true\nSent: 2030-01-01T12:00:00Z\n\nLegacy body.\n"
    )
    claim = historical / "claimed-by"
    claim.write_text("codex:previous historical-fixture 2030-01-01T12:00:01Z\n")

    read_regular = cli.read_regular

    def refuse_old_body_and_claim(path):
        assert path.parent != historical
        return read_regular(path)

    monkeypatch.setattr(cli, "read_regular", refuse_old_body_and_claim)
    for session in (origin, recipient):
        result, events = run(macp, capsys, "watch", "--minutes", "0", *credential(session))
        assert result == 0
        assert thread not in events
        run(macp, capsys, "clean", *credential(session))

    with pytest.raises(cli.Refused, match="requires a 2.1 opening"):
        run(macp, capsys, "claim", thread, *credential(recipient))
    with pytest.raises(cli.Refused, match="requires a 2.1 opening"):
        run(macp, capsys, "ack", thread, "--re", opening, "--text", "ack", *credential(recipient))
    assert claim.read_text() == "codex:previous historical-fixture 2030-01-01T12:00:01Z\n"
