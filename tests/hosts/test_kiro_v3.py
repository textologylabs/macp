from pathlib import Path
from runpy import run_path

import pytest

from macpd.adapters import HostIdentity, ManagedBrief, SteeringManager, discover

PACKAGE = Path(__file__).resolve().parents[2] / "adapters" / "kiro"


def test_kiro_detection_and_read_only_steering_repair_then_remove(tmp_path):
    candidate = tmp_path / "bin" / "kiro-cli"
    evidence = {"macp.kiro": (candidate,)}
    (result,) = discover((PACKAGE,), evidence)
    assert result.state == "available"
    candidate.parent.mkdir()
    candidate.touch()
    (result,) = discover((PACKAGE,), evidence)
    assert result.state == "detected"
    assert result.manifest.host_kind == "kiro"
    assert result.manifest.capabilities == {"register", "collect", "receipt", "reply"}
    adapter = run_path(str(PACKAGE / result.manifest.entrypoint))

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    identity = HostIdentity("kiro", "fixture-installation", "fixture-session")
    manager = SteeringManager(workspace, lambda _: True, lambda _: None)
    preview = adapter["preview_steering"]
    brief = ManagedBrief("r1", "Collect only requests addressed to this session.")
    draft = preview(manager, identity, brief)
    assert draft.path == workspace / ".kiro" / "steering" / "agent-crowd.md"
    manager.apply(draft)
    installed = draft.path.read_bytes()
    draft.path.chmod(0o400)
    with pytest.raises(PermissionError, match="read-only"):
        manager.apply(preview(manager, identity, None, previous=brief))
    assert draft.path.read_bytes() == installed
    draft.path.chmod(0o600)
    manager.apply(preview(manager, identity, None, previous=brief))
    assert not draft.path.exists()
