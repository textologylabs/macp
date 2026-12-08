"""Private POSIX supervisor, launched in its own session by ManagedHost."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import select
import selectors
import signal
import socket
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

POLL = 0.05
TERM_GRACE = 0.25
LOCK_NAME = "process.lock"


def open_lock(scratch: Path) -> int:
    fd = os.open(scratch / LOCK_NAME, os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        os.close(fd)
        raise PermissionError("The managed session lock must be private")
    return fd


def try_lock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


class _ExitWatch:
    """Observe exit without reaping, so the kernel cannot reuse the group ID."""

    def __init__(self) -> None:
        self._waitid = getattr(os, "waitid", None)
        self._queue = None
        self._exited = False
        self.pid = 0
        if not hasattr(os, "WNOWAIT"):
            self._waitid = None
        if self._waitid is not None:
            try:
                # The watchdog cannot be its own child. ECHILD confirms the
                # syscall and flags work before we need them to pin a new PID.
                self._waitid(os.P_PID, os.getpid(), os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                pass
            except OSError as error:
                if error.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EINVAL, errno.EPERM):
                    raise
                self._waitid = None
        if self._waitid is None:
            kqueue = getattr(select, "kqueue", None)
            if kqueue is None or not hasattr(select, "KQ_NOTE_EXIT"):
                raise OSError(errno.ENOTSUP, "Process identity monitoring is unavailable")
            self._queue = kqueue()

    def arm(self, pid: int) -> None:
        self.pid = pid
        if self._queue is not None:
            try:
                event = getattr(select, "kevent")(
                    pid,
                    filter=getattr(select, "KQ_FILTER_PROC"),
                    flags=getattr(select, "KQ_EV_ADD") | getattr(select, "KQ_EV_ONESHOT"),
                    fflags=getattr(select, "KQ_NOTE_EXIT"),
                )
                self._queue.control([event], 0, 0)
            except ProcessLookupError:
                # The kernel no longer exposes this child to kqueue. We still own
                # its wait status, so the PID cannot refer to a different process.
                self._exited = True

    def exited(self) -> bool:
        if not self._exited:
            if self._queue is None:
                assert self._waitid is not None
                self._exited = bool(
                    self._waitid(
                        os.P_PID,
                        self.pid,
                        os.WEXITED | os.WNOHANG | os.WNOWAIT,
                    )
                )
            else:
                self._exited = bool(self._queue.control(None, 1, 0))
        return self._exited

    def close(self) -> None:
        if self._queue is not None:
            self._queue.close()


def _signal_group(watch: _ExitWatch, signum: int) -> bool:
    deadline = time.monotonic() + TERM_GRACE
    while True:
        try:
            os.killpg(watch.pid, signum)
        except ProcessLookupError:
            return False
        except PermissionError:
            if sys.platform != "darwin":
                raise
            # Darwin can report EPERM once the last group member starts exiting,
            # before waitid or kqueue publishes the leader's exit status.
            if watch.exited():
                return False
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.005)
        else:
            return True


def _finish(child: subprocess.Popen[bytes], watch: _ExitWatch) -> int:
    try:
        if _signal_group(watch, signal.SIGTERM):
            deadline = time.monotonic() + TERM_GRACE
            while time.monotonic() < deadline and _signal_group(watch, 0):
                time.sleep(POLL)
    except OSError:
        # A failed graceful stop can still be recovered by the final kill.
        pass
    finally:
        # No signal is sent after wait releases the PID.
        _signal_group(watch, signal.SIGKILL)
        returncode = child.wait()
    return returncode


def _send(control: socket.socket, **record: object) -> None:
    control.sendall(json.dumps(record).encode("ascii") + b"\n")


def _supervise(control: socket.socket, scratch: Path) -> None:
    with control.makefile("rb") as request:
        line = request.readline()
    if not line:
        return
    executable, args, cwd, env = json.loads(line)
    # Once the launch request is read, control readability means service EOF.
    # The provider never gets this descriptor. A selector also accepts high-numbered fds.
    with selectors.DefaultSelector() as selector:
        selector.register(control, selectors.EVENT_READ)
        lock = open_lock(scratch)
        try:
            while not try_lock(lock):
                if selector.select(POLL):
                    return
            if selector.select(0):
                return
            returncode = _run_child(control, selector, executable, args, cwd, env)
        finally:
            os.close(lock)
    _send(control, returncode=returncode)


def _run_child(
    control: socket.socket,
    selector: selectors.BaseSelector,
    executable: str,
    args: list[str],
    cwd: str,
    env: dict[str, str],
) -> int:
    watch = _ExitWatch()
    try:
        started_at = datetime.now(timezone.utc)
        child = subprocess.Popen([executable, *args], cwd=cwd, env=env, start_new_session=True)
        try:
            watch.arm(child.pid)
            # Only the provider and its group should hold these pipes open.
            for fd in (0, 1, 2):
                os.close(fd)
            _send(control, pid=child.pid, started_at=started_at.isoformat())
            while not watch.exited() and not selector.select(POLL):
                pass
        finally:
            returncode = _finish(child, watch)
    finally:
        watch.close()
    return returncode


def main() -> None:
    with socket.socket(fileno=int(sys.argv[1])) as control:
        os.set_inheritable(control.fileno(), False)
        try:
            _supervise(control, Path(sys.argv[2]))
        except (OSError, ValueError) as exc:
            # Provider paths and arguments can contain private data.
            try:
                _send(control, error=getattr(exc, "errno", None) or errno.EIO)
            except OSError:
                pass


if __name__ == "__main__":
    main()
