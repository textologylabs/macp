"""Read the start identity of a same-user host process."""

from __future__ import annotations

import ctypes
import os
import struct
import sys
from functools import lru_cache

_PROC_PIDTBSDINFO = 3
_BSD_INFO = struct.Struct("=12I48s5IiQQ")  # Darwin's struct proc_bsdinfo.
_DARWIN_LIVE = {1, 2, 3, 4}  # SIDL, SRUN, SSLEEP, SSTOP.


@lru_cache(maxsize=1)
def _libproc() -> ctypes.CDLL:
    library = ctypes.CDLL("/usr/lib/libproc.dylib")
    library.proc_pidinfo.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    library.proc_pidinfo.restype = ctypes.c_int
    return library


def _darwin_identity(pid: int, uid: int) -> tuple[int, int] | None:
    buffer = ctypes.create_string_buffer(_BSD_INFO.size)
    written = _libproc().proc_pidinfo(pid, _PROC_PIDTBSDINFO, 0, buffer, len(buffer))
    if written != len(buffer):
        return None
    _, status, _, actual_pid, _, effective_uid, *_, seconds, micros = _BSD_INFO.unpack(buffer)
    if (
        actual_pid != pid
        or effective_uid != uid
        or status not in _DARWIN_LIVE
        or seconds <= 0
        or not 0 <= micros < 1_000_000
    ):
        return None
    return seconds, micros


def _linux_identity(pid: int, uid: int) -> tuple[int] | None:
    # Read both files through one proc directory, which cannot address a recycled PID.
    directory = os.open(f"/proc/{pid}", os.O_RDONLY | os.O_DIRECTORY)
    try:
        with os.fdopen(os.open("status", os.O_RDONLY, dir_fd=directory), "rb") as status:
            ids = next((line.split()[1:] for line in status if line.startswith(b"Uid:")), [])
            if len(ids) != 4 or int(ids[1]) != uid:
                return None
        with os.fdopen(os.open("stat", os.O_RDONLY, dir_fd=directory), "rb") as stat:
            # The process name can contain spaces and parentheses.
            name, end, rest = stat.read().rpartition(b")")
            fields = rest.split()
            if (
                not end
                or not name.startswith(f"{pid} (".encode())
                or len(fields) <= 19
                or len(fields[0]) != 1
                or fields[0] in {b"Z", b"X", b"x"}
            ):
                return None
            started = int(fields[19])  # Field 22, counted from the start of the line.
            return (started,) if started >= 0 else None
    finally:
        os.close(directory)


def host_identity(pid: int) -> tuple[int, ...] | None:
    """Return the native start timestamp for a live, accessible, same-user process."""
    try:
        os.kill(pid, 0)
        uid = os.geteuid()
        if sys.platform == "darwin":
            return _darwin_identity(pid, uid)
        if sys.platform == "linux":
            return _linux_identity(pid, uid)
    except (OSError, ValueError):
        pass
    return None
