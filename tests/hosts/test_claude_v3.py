from pathlib import Path
from runpy import run_path
from uuid import uuid4

import pytest

from macpd.adapters import AdapterDenied, ManagedBrief, SteeringManager, inspect_manifest

PACKAGE = Path(__file__).resolve().parents[2] / "adapters" / "claude"


def test_claude_import_reinstall_declined_reload_and_edited_recovery(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = tmp_path / "config"
    locator = "".join(char if char.isascii() and char.isalnum() else "-" for char in str(workspace))
    transcripts = config / "projects" / locator
    transcripts.mkdir(parents=True)
    identifier = str(uuid4())
    (transcripts / f"{identifier}.jsonl").touch()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", identifier)
    manifest = inspect_manifest(PACKAGE)
    adapter = run_path(str(PACKAGE / manifest.entrypoint))
    identity = adapter["calling_identity"](workspace)
    assert identity.conversation == identifier
    assert identity.provider == manifest.host_kind

    original = b"Preserve this instruction.\n"
    guidance = workspace / "CLAUDE.md"
    guidance.write_bytes(original)
    brief = ManagedBrief("r1", "Collect addressed requests.")
    manager = SteeringManager(workspace, lambda _: True, lambda _: None)
    preview = adapter["preview_steering"]
    content, entry = preview(manager, identity, brief)
    assert "@.claude/macp-brief.md" in entry.diff
    assert "Collect addressed requests." in content.diff
    manager.apply(content)
    challenge = manager.apply(entry)
    manager.decline_reload(challenge.challenge_id)
    with pytest.raises(AdapterDenied, match="Live steering reload challenge"):
        manager.confirm_reload(challenge.challenge_id, b"later")
    assert [draft.action for draft in preview(manager, identity, brief)] == ["unchanged"] * 2
    installed = guidance.read_bytes()
    edited = installed.replace(b"@.claude/macp-brief.md", b"@my-notes.md")
    guidance.write_bytes(edited)
    unlink, _ = preview(manager, identity, None, previous=brief)
    assert unlink.action == "manual"
    assert "@my-notes.md" in unlink.recovery_diffs[0]
    assert guidance.read_bytes() == edited
    assert content.path.is_file()

    guidance.write_bytes(installed)
    for draft in preview(manager, identity, None, previous=brief):
        manager.apply(draft)
    assert guidance.read_bytes() == original
    assert not content.path.exists()
