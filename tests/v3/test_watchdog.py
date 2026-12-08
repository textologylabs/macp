"""Exercise the supervisor's launch handshake in-process.

ManagedHost starts the supervisor with `-I -S -B` and an empty environment, so
coverage cannot follow it there. `_run_child` closes the standard descriptors,
so these tests replace it and check every path that decides whether to launch.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import socket
import sys
import threading

import pytest

from macpd.sessions import _watchdog
from macpd.sessions._watchdog import LOCK_NAME

_REQUEST = json.dumps(["/synthetic/agent", ["--flag"], "/synthetic/cwd", {"HOME": "/h"}])


@pytest.fixture
def control():
    service, supervisor = socket.socketpair()
    with service, supervisor:
        yield service, supervisor


@pytest.fixture
def launches(monkeypatch):
    calls = []

    def run_child(control, selector, executable, args, cwd, env):
        calls.append((executable, args, cwd, env))
        return 7

    monkeypatch.setattr(_watchdog, "_run_child", run_child)
    return calls


def _records(service):
    service.settimeout(5)
    with service.makefile("rb") as stream:
        return [json.loads(line) for line in stream]


def test_launches_once_and_reports_the_return_code(tmp_path, control, launches):
    service, supervisor = control
    service.sendall(_REQUEST.encode("ascii") + b"\n")
    _watchdog._supervise(supervisor, tmp_path)
    supervisor.close()
    assert launches == [("/synthetic/agent", ["--flag"], "/synthetic/cwd", {"HOME": "/h"})]
    assert _records(service) == [{"returncode": 7}]
    # The lock is released after the child finishes.
    with (tmp_path / LOCK_NAME).open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_service_gone_before_the_request_launches_nothing(tmp_path, control, launches):
    service, supervisor = control
    service.shutdown(socket.SHUT_WR)
    _watchdog._supervise(supervisor, tmp_path)
    assert launches == []
    assert not (tmp_path / LOCK_NAME).exists()


def test_service_gone_after_the_request_launches_nothing(tmp_path, control, launches):
    service, supervisor = control
    service.sendall(_REQUEST.encode("ascii") + b"\n")
    service.shutdown(socket.SHUT_WR)
    _watchdog._supervise(supervisor, tmp_path)
    supervisor.close()
    assert launches == []
    assert _records(service) == []


def test_waiting_for_an_earlier_lock_holder_stops_when_the_service_goes(
    tmp_path, control, launches
):
    service, supervisor = control
    lock = tmp_path / LOCK_NAME
    lock.touch(mode=0o600)
    # An earlier supervisor for the same session still holds the lock.
    with lock.open("r+") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        service.sendall(_REQUEST.encode("ascii") + b"\n")
        hang_up = threading.Timer(0.2, service.shutdown, (socket.SHUT_WR,))
        hang_up.start()
        try:
            _watchdog._supervise(supervisor, tmp_path)
        finally:
            hang_up.join()
    supervisor.close()
    assert launches == []
    assert _records(service) == []


def test_lock_must_be_a_private_regular_file(tmp_path):
    lock = tmp_path / LOCK_NAME
    lock.touch(mode=0o644)
    lock.chmod(0o644)
    with pytest.raises(PermissionError, match="private"):
        _watchdog.open_lock(tmp_path)
    lock.unlink()
    target = tmp_path / "elsewhere"
    target.touch(mode=0o600)
    lock.symlink_to(target)
    with pytest.raises(OSError) as refused:
        _watchdog.open_lock(tmp_path)
    assert refused.value.errno == errno.ELOOP


@pytest.mark.parametrize(
    ("request_line", "prepare", "code"),
    [
        (b"{not json\n", None, errno.EIO),
        (_REQUEST.encode("ascii") + b"\n", "symlink", errno.ELOOP),
        (_REQUEST.encode("ascii") + b"\n", "shared", errno.EIO),
    ],
)
def test_main_reports_only_an_error_number(
    tmp_path, control, launches, monkeypatch, request_line, prepare, code
):
    service, supervisor = control
    lock = tmp_path / LOCK_NAME
    if prepare == "symlink":
        lock.symlink_to(tmp_path / "elsewhere")
    elif prepare == "shared":
        lock.touch(mode=0o600)
        lock.chmod(0o660)
    service.sendall(request_line)
    monkeypatch.setattr(sys, "argv", ["watchdog", str(supervisor.detach()), str(tmp_path)])
    _watchdog.main()
    assert launches == []
    [record] = _records(service)
    assert record == {"error": code}
    assert str(tmp_path) not in json.dumps(record)


def test_main_survives_a_service_that_already_closed(tmp_path, control, monkeypatch):
    service, supervisor = control
    service.sendall(b"{not json\n")
    service.close()
    descriptor = supervisor.detach()
    monkeypatch.setattr(sys, "argv", ["watchdog", str(descriptor), str(tmp_path)])
    _watchdog.main()
    with pytest.raises(OSError):
        os.fstat(descriptor)
