"""Private filesystem and writer ownership primitives."""

from __future__ import annotations

import fcntl
import os
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path


def private_directory(path: str | Path) -> Path:
    result = Path(path).absolute()
    result.mkdir(mode=0o700, parents=True, exist_ok=True)
    verify_path(result, 0o700, stat.S_ISDIR)
    return result.resolve()


def verify_path(path: Path, mode: int, kind: Callable[[int], bool]) -> None:
    status = path.lstat()
    if (
        not kind(status.st_mode)
        or status.st_uid != os.getuid()
        or stat.S_IMODE(status.st_mode) != mode
    ):
        raise PermissionError(f"Unsafe private workspace path: {path.name}")


def private_open(path: Path, flags: int) -> int:
    fd = os.open(path, flags | os.O_NOFOLLOW, 0o600)
    status = os.fstat(fd)
    if (
        not stat.S_ISREG(status.st_mode)
        or status.st_uid != os.getuid()
        or stat.S_IMODE(status.st_mode) != 0o600
        or status.st_nlink != 1
    ):
        os.close(fd)
        raise PermissionError(f"Unsafe private workspace file: {path.name}")
    return fd


@contextmanager
def writer_lock(home: Path) -> Iterator[None]:
    fd = private_open(home / "writer.lock", os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def read_private(path: Path) -> bytes:
    with os.fdopen(private_open(path, os.O_RDONLY), "rb") as file:
        return file.read()


def replace_private(path: Path, payload: bytes) -> None:
    fd, name = tempfile.mkstemp(prefix=".credentials-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)
