import json
from pathlib import Path
from runpy import run_path
from uuid import uuid4

from macp import codex_session
from macpd.adapters import ManagedBrief, SteeringManager, discover

PACKAGE = Path(__file__).resolve().parents[2] / "adapters" / "codex"


def test_scoped_codex_identity_survives_rename_and_distinguishes_same_title(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    home.mkdir()
    install = home / "codex"
    install.touch()
    (result,) = discover((PACKAGE,), {"macp.codex": (install,)})
    assert result.state == "detected"
    assert result.manifest.host_kind == "codex"
    assert "idle-activation" not in result.manifest.capabilities
    adapter = run_path(str(PACKAGE / result.manifest.entrypoint))
    monkeypatch.setenv("CODEX_HOME", str(home))
    first, second = str(uuid4()), str(uuid4())
    index = home / "session_index.jsonl"
    records = [{"id": identifier, "thread_name": "Review"} for identifier in (first, second)]
    index.write_text("\n".join(map(json.dumps, records)) + "\n")

    monkeypatch.setenv("CODEX_THREAD_ID", first)
    original = adapter["calling_identity"]()
    assert codex_session.detect() == ("Review", first)
    monkeypatch.setenv("CODEX_THREAD_ID", second)
    assert codex_session.detect() == ("Review", second)
    assert adapter["calling_identity"]() != original
    monkeypatch.setenv("CODEX_THREAD_ID", first)
    with index.open("a") as handle:
        handle.write(json.dumps({"id": first, "thread_name": "Renamed"}) + "\n")
    assert codex_session.detect() == ("Renamed", first)
    assert adapter["calling_identity"]() == original

    guidance = tmp_path / "AGENTS.md"
    guidance.write_bytes(b"User instructions")
    manager = SteeringManager(tmp_path, lambda _: True, lambda _: None)
    brief = ManagedBrief("r1", "Use the connected messaging tools.")
    preview = adapter["preview_steering"]
    draft = preview(manager, original, brief)
    assert draft.path == guidance
    assert "tracked" in draft.version_control_exposure
    assert guidance.read_bytes() == b"User instructions"
    manager.apply(draft)
    assert preview(manager, original, brief).action == "unchanged"
    manager.apply(preview(manager, original, None, previous=brief))
    assert guidance.read_bytes() == b"User instructions"
