"""Exercise the real host using only test-owned process groups."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import logging
import os
import select
import signal
import stat
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from macpd.agentops.credentials import TOKEN_ENV
from macpd.sessions import _watchdog
from macpd.sessions._watchdog import LOCK_NAME, _ExitWatch, _signal_group
from macpd.sessions.host import ManagedHost

# The descendant persists until its group is reaped, even if SIGTERM arrives.
# Taking the lock confirms that it no longer has a live file handle.
_DESCENDANT = """
import fcntl, signal, sys
with open(sys.argv[1], "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    print("locked", flush=True)
    signal.pause()
"""
_LEADER = """
import subprocess, sys, time
worker = subprocess.Popen(
    [sys.executable, "-B", "-c", sys.argv[1], sys.argv[2]], stdout=subprocess.PIPE,
)
print(worker.stdout.readline().decode().strip(), flush=True)
if sys.argv[3] == "live":
    time.sleep(15)
"""


def _host(root):
    return ManagedHost(root, lambda sid: {"env": {TOKEN_ENV: "descriptor"}}, lambda sid: None)


@asynccontextmanager
async def _running(host):
    try:
        yield host
    finally:
        await host.close()


async def _verify_unlocked(path):
    with path.open() as lock:
        for _ in range(60):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                await asyncio.sleep(0.05)
    pytest.fail("The owned descendant still holds its lock")


def test_direct_launch_uses_exact_environment_and_cwd(tmp_path):
    async def exercise():
        async with _running(_host(tmp_path / "scratch")) as host:
            proc = await host.launch(
                "test",
                Path(sys.executable),
                [
                    "-B",
                    "-c",
                    "import os, sys; print(os.getcwd()); print(os.getenv('PROBE'));"
                    "print(os.getenv('HOME')); print(input()); print('err', file=sys.stderr);"
                    "print(sys.argv[1])",
                    "; literal",
                ],
                cwd=tmp_path,
                env={"PROBE": "exact"},
            )
            assert proc.pid > 0
            assert abs((host.now() - proc.started_at).total_seconds()) < 5
            await proc.write(b"from stdin\n")
            assert await proc.wait() == 0
            assert (await proc.read_stdout(4096)).decode().splitlines() == [
                str(tmp_path.resolve()),
                "exact",
                "None",
                "from stdin",
                "; literal",
            ]
            assert await proc.read_stderr(4096) == b"err\n"
            assert await proc.read_stdout(4096) == b""

    asyncio.run(exercise())


@pytest.mark.parametrize("leader", ["exit", "live"])
def test_group_cleanup_with_or_without_live_leader(tmp_path, leader):
    async def exercise():
        host = _host(tmp_path / "scratch")
        lock = tmp_path / "descendant"
        try:
            proc = await host.launch(
                "test",
                Path(sys.executable),
                ["-B", "-c", _LEADER, _DESCENDANT, str(lock), leader],
                cwd=tmp_path,
                env={},
            )
            assert await asyncio.wait_for(proc.read_stdout(128), 5) == b"locked\n"
            if leader == "exit":
                assert await asyncio.wait_for(proc.wait(), 5) == 0
            else:
                await asyncio.wait_for(proc.terminate_group(), 5)
                assert await proc.wait() == -signal.SIGTERM
            await _verify_unlocked(lock)
        finally:
            await host.close()

    asyncio.run(exercise())


def test_watchdog_reaps_when_its_service_parent_dies(tmp_path):
    service = """
import asyncio, sys
from pathlib import Path
from macpd.sessions.host import ManagedHost

async def launch():
    root = Path(sys.argv[1])
    host = ManagedHost(root / "scratch", lambda sid: {}, lambda sid: None)
    child = await host.launch("test", Path(sys.executable),
        ["-B", "-c", sys.argv[2], sys.argv[3], str(root / "descendant"), "live"],
        cwd=root, env={})
    print((await child.read_stdout(128)).decode().strip(), flush=True)
    await asyncio.Event().wait()

asyncio.run(launch())
"""

    async def exercise():
        parent = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-c",
            service,
            str(tmp_path),
            _LEADER,
            _DESCENDANT,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            assert await asyncio.wait_for(parent.stdout.readline(), 5) == b"locked\n"
            parent.kill()
            assert await asyncio.wait_for(parent.wait(), 5) == -signal.SIGKILL
            # A replacement host can acquire the same session only after the old watchdog.
            replacement = _host(tmp_path / "scratch")
            await replacement.reap_session("test")
            await _verify_unlocked(tmp_path / "descendant")
        finally:
            if parent.returncode is None:
                parent.kill()
                await parent.wait()

    asyncio.run(exercise())


def test_private_scratch_and_redacted_logs(tmp_path, caplog):
    revoked = []
    token = "macpd-agent-" + "z" * 43
    descriptor = {"env": {TOKEN_ENV: token}}
    host = ManagedHost(tmp_path / "scratch", lambda sid: descriptor, revoked.append)
    scratch = host.scratch("../nested")
    assert scratch.parent == tmp_path / "scratch"
    assert stat.S_IMODE(scratch.stat().st_mode) == 0o700
    assert host.agent_ops_server("../nested") is descriptor
    with caplog.at_level(logging.INFO, logger="macpd.sessions.host"):
        host.log(
            "MCP access for somebody@example.test",
            fields={
                "nested": [{"name": token}, {b"contact": b"somebody@example.test"}],
                "authorization": "private",
                "status": "launching",
            },
        )
    assert "launching" in caplog.text
    assert "somebody@example.test" not in caplog.text
    assert token not in caplog.text
    assert "private" not in caplog.text
    asyncio.run(host.close())
    assert revoked == ["../nested"]


def test_rejects_relative_execution_and_credentials(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def exercise():
        host = _host(tmp_path / "scratch")
        with pytest.raises(OSError, match="must be absolute"):
            await host.launch("test", Path("bin/test"), [], cwd=tmp_path, env={})
        with pytest.raises(OSError, match="MCP child"):
            await host.launch(
                "test",
                Path(sys.executable),
                [],
                cwd=tmp_path,
                env={TOKEN_ENV: "test"},
            )
        link = tmp_path / "scratch"
        link.symlink_to(tmp_path / "target", target_is_directory=True)
        os.mkdir(tmp_path / "target", 0o700)
        with pytest.raises(PermissionError, match="private directory"):
            host.scratch("test")
        await host.close()

    asyncio.run(exercise())


def test_natural_exit_revokes_and_preserves_a_new_binding(tmp_path):
    revoked = []
    host = ManagedHost(tmp_path / "scratch", lambda sid: {"env": {}}, revoked.append)

    async def exercise():
        async with _running(host):
            host.agent_ops_server("test")
            proc = await host.launch(
                "test",
                Path(sys.executable),
                ["-B", "-c", "pass"],
                cwd=tmp_path,
                env={},
            )
            assert await proc.wait() == 0
            assert revoked == ["test"]
            host.agent_ops_server("test")
            await proc.terminate_group()
            assert revoked == ["test"]
        assert revoked == ["test", "test"]

    asyncio.run(exercise())


def test_stop_is_bounded_with_unread_provider_output(tmp_path):
    async def exercise():
        errors = []
        asyncio.get_running_loop().set_exception_handler(lambda _, context: errors.append(context))
        async with _running(_host(tmp_path / "scratch")) as host:
            proc = await host.launch(
                "test",
                Path(sys.executable),
                ["-B", "-c", "import os; print('ready', flush=True); os.write(1, b'x' * 1000000)"],
                cwd=tmp_path,
                env={},
            )
            assert (await asyncio.wait_for(proc.read_stdout(6), 3)) == b"ready\n"
            await asyncio.sleep(0.1)
            await asyncio.wait_for(proc.terminate_group(), 3)
        await asyncio.sleep(0)
        assert not errors

    asyncio.run(exercise())


def test_monitor_arms_after_its_child_has_already_exited():
    child = subprocess.Popen(
        [sys.executable, "-B", "-c", "pass"],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    watch = _ExitWatch()
    try:
        assert child.stdout.read() == b""
        time.sleep(0.05)
        watch.arm(child.pid)
        assert watch.exited()
    finally:
        watch.close()
        child.wait()
        child.stdout.close()


def test_no_supported_exit_monitor_fails_closed(monkeypatch):
    monkeypatch.delattr(os, "waitid", raising=False)
    monkeypatch.delattr(select, "kqueue", raising=False)
    with pytest.raises(OSError) as failure:
        _ExitWatch()
    assert failure.value.errno == errno.ENOTSUP


def test_cancelled_launch_does_not_run_after_old_lock_clears(tmp_path):
    async def exercise():
        async with _running(_host(tmp_path / "scratch")) as host:
            lock = host.scratch("test") / LOCK_NAME
            marker = tmp_path / "launched"
            lock.touch(mode=0o600)
            with lock.open("r+") as acquire:
                fcntl.flock(acquire, fcntl.LOCK_EX)
                launch = asyncio.create_task(
                    host.launch(
                        "test",
                        Path(sys.executable),
                        ["-B", "-c", "from pathlib import Path; Path('launched').touch()"],
                        cwd=tmp_path,
                        env={},
                    )
                )
                await asyncio.sleep(0.1)
                launch.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(launch, 3)
            await host.reap_session("test")
            assert not marker.exists()

    asyncio.run(exercise())


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin reports EPERM during group exit")
def test_signal_waits_for_exit_notification_after_darwin_eperm(monkeypatch):
    def group_is_exiting(pid, signum):
        raise PermissionError(errno.EPERM, "group is exiting")

    monkeypatch.setattr(os, "killpg", group_is_exiting)
    exit_states = iter((False, True))
    watch = SimpleNamespace(pid=1, exited=lambda: next(exit_states))
    assert not _signal_group(watch, signal.SIGKILL)


def test_final_kill_reaps_child_after_graceful_signal_fails(monkeypatch):
    calls = []

    def signal_group(watch, signum):
        calls.append(signum)
        if signum == signal.SIGTERM:
            raise PermissionError(errno.EPERM, "could not stop group gracefully")
        return True

    def wait_for_child():
        calls.append("wait")
        return -signal.SIGKILL

    monkeypatch.setattr(_watchdog, "_signal_group", signal_group)
    assert _watchdog._finish(SimpleNamespace(wait=wait_for_child), object()) == -signal.SIGKILL
    assert calls == [signal.SIGTERM, signal.SIGKILL, "wait"]
