"""Exercise native identity parsing on both supported operating systems."""

import os
import struct
from types import SimpleNamespace

import pytest

from macp import host, session_ids


@pytest.mark.parametrize(
    ("process_pid", "state", "effective_uid", "ticks", "expected"),
    [
        (204, "S", 501, 72684, (72684,)),
        (204, "Z", 501, 72684, None),
        (205, "R", 501, 72684, None),
        (204, "R", 502, 72684, None),
        (204, "R", 501, -1, None),
    ],
)
def test_linux_process_identity_from_proc(
    tmp_path, monkeypatch, process_pid, state, effective_uid, ticks, expected
):
    pid = 204
    (tmp_path / "status").write_text(f"Name:\tfake\nUid:\t500\t{effective_uid}\t500\t500\n")
    after_name = " ".join([state, *["0"] * 18, str(ticks), "0"])
    (tmp_path / "stat").write_text(f"{process_pid} (host (with) spaces) {after_name}\n")
    original_open = os.open

    def open_process(path, flags, *args, **kwargs):
        if path == f"/proc/{pid}":
            path = tmp_path
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(host.os, "open", open_process)
    assert host._linux_identity(pid, 501) == expected


@pytest.mark.parametrize(
    ("status", "actual_pid", "uid", "seconds", "micros", "size_delta", "expected"),
    [
        (3, 204, 501, 99, 300, 0, (99, 300)),
        (5, 204, 501, 99, 300, 0, None),
        (3, 205, 501, 99, 300, 0, None),
        (3, 204, 502, 99, 300, 0, None),
        (3, 204, 501, 0, 300, 0, None),
        (3, 204, 501, 99, 1_000_000, 0, None),
        (3, 204, 501, 99, 300, -1, None),
    ],
)
def test_darwin_process_identity_from_proc_bsdinfo(
    monkeypatch, status, actual_pid, uid, seconds, micros, size_delta, expected
):
    def pidinfo(pid, flavor, argument, buffer, length):
        assert (pid, flavor, argument) == (204, 3, 0)
        data = [0, status, 0, actual_pid, 0, uid, *[0] * 6, b"", *[0] * 6, seconds, micros]
        host._BSD_INFO.pack_into(buffer, 0, *data)
        return length + size_delta

    monkeypatch.setattr(host, "_libproc", lambda: SimpleNamespace(proc_pidinfo=pidinfo))
    assert host._darwin_identity(204, 501) == expected


@pytest.mark.parametrize(
    ("flags", "inode", "major", "return_code", "expected"),
    [
        (0x900, 17, 2, 0, 114_000_000_962),
        (0x100, 17, 2, 0, None),
        (0x900, 18, 2, 0, None),
        (0x900, 17, 5, 0, None),
        (0x900, 17, 2, -1, None),
    ],
)
def test_linux_birth_time_requires_matching_identity(
    tmp_path, monkeypatch, flags, inode, major, return_code, expected
):
    common = tmp_path / ".git"
    info = SimpleNamespace(st_dev=os.makedev(2, 3), st_ino=17)

    def statx(dir_fd, path, options, mask, buffer):
        assert (dir_fd, path, options, mask) == (-100, os.fsencode(common), 0, 0x900)
        struct.pack_into("=I", buffer, 0, flags)
        struct.pack_into("=Q", buffer, 32, inode)
        struct.pack_into("=qI", buffer, 80, 114, 962)
        struct.pack_into("=2I", buffer, 136, major, 3)
        return return_code

    with monkeypatch.context() as patch:
        patch.setattr(session_ids.sys, "platform", "linux")
        patch.setattr(session_ids, "_libc", lambda: SimpleNamespace(statx=statx))
        assert session_ids._birth_ns(common, info) == expected
