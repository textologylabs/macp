"""Launch one opt-in Claude ACP case under a Darwin filesystem write fence."""

import argparse
import ctypes
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
TREE = HERE.parents[2]
ARTIFACTS = HERE / ".artifacts"
SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")
CASE_BUDGETS = {
    "full": 5,
    "guide": 1,
    "deny": 1,
    "cancel": 1,
    "allow": 1,
    "recover": 2,
    "timeout": 1,
}
PERSISTENT_CASES = {"full", "recover"}
PACKAGE = HERE / "node_modules" / "@agentclientprotocol" / "claude-agent-acp"
TRANSCRIPT_NAME = "01234567-89ab-cdef-0123-456789abcdef.jsonl"


def _home() -> Path:
    return Path(pwd.getpwuid(os.geteuid()).pw_dir).resolve(strict=True)


def _project_component(root: Path) -> str:
    canonical = unicodedata.normalize("NFC", str(root / "project"))
    # JavaScript's non-Unicode replacement sees a surrogate pair as two units.
    return re.sub("[^A-Za-z0-9]", lambda match: "-" * (1 + (ord(match[0]) > 0xFFFF)), canonical)


def _bucket(root: Path) -> Path:
    projects = _home() / ".claude" / "projects"
    if not projects.is_dir() or projects.resolve(strict=True) != projects:
        raise ValueError("Claude projects must be a canonical directory")
    encoded = _project_component(root)
    if len(encoded) > 200:
        raise ValueError(
            "The canonical project path exceeds the supported transcript encoding length"
        )
    return projects / encoded


def _literal(kind: str, path: Path) -> str:
    if not str(path).isprintable():
        raise ValueError("The sandbox path contains nonprinting characters")
    return f"({kind} {json.dumps(str(path), ensure_ascii=False)})"


def _transcript_filter(bucket: Path) -> str:
    # SBPL regex literals preserve backslashes. Quote only regex syntax and
    # the literal delimiter, then match an immediate child with a UUID name.
    prefix = "".join("\\" + char if char in '\\.^$|?*+()[]{}"' else char for char in str(bucket))
    digit = "[0-9A-Fa-f]"
    identifier = "-".join(digit * count for count in (8, 4, 4, 4, 12))
    return f'(regex #"^{prefix}/{identifier}\\.jsonl$")'


def _profile(root: Path, results: Path, bucket: Path | None) -> str:
    result_filter = _literal("literal", results)
    rules = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        f"(allow file-write* {_literal('subpath', root)})",
        f"(allow file-write-create (require-all (vnode-type REGULAR-FILE) {result_filter}))",
        f"(allow file-write-data {result_filter})",
        '(allow file-write-data (literal "/dev/null"))',
    ]
    if bucket is not None:
        bucket_filter = _literal("literal", bucket)
        transcript_filter = _transcript_filter(bucket)
        rules.extend(
            [
                f"(allow file-write-create (require-all (vnode-type DIRECTORY) {bucket_filter}))",
                f"(allow file-write-create (require-all (vnode-type REGULAR-FILE) {transcript_filter}))",
                f"(allow file-write-data {transcript_filter})",
            ]
        )
    return "\n".join(rules)


def _check_operation():
    library = ctypes.CDLL("/usr/lib/libsandbox.1.dylib")
    check = library.sandbox_check
    check.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int)
    check.restype = ctypes.c_int

    def operation(name: str, path: Path) -> bool:
        # SANDBOX_FILTER_PATH | SANDBOX_CHECK_NO_REPORT
        result = check(
            os.getpid(), name.encode("ascii"), 0x40000001, ctypes.c_char_p(os.fsencode(path))
        )
        if result not in (0, 1):
            raise RuntimeError("Darwin sandbox_check could not verify the live write fence")
        return result == 0

    return operation


def require_fence(run_root: Path, results: Path, persist: bool) -> None:
    """Fail closed before the fixture creates a result, store, or vendor process."""
    if sys.platform != "darwin" or os.environ.get("MACP_ACP_LIVE_FENCED") != "1":
        raise RuntimeError("The ACP live test requires the Darwin fenced launcher")
    if (
        run_root.parent != TREE
        or not run_root.name.startswith(".live-")
        or not run_root.is_dir()
        or run_root.resolve(strict=True) != run_root
        or results.parent != ARTIFACTS
        or results.suffix != ".jsonl"
        or results.resolve() != results
        or results.exists()
    ):
        raise RuntimeError("The ACP live paths are outside the launcher layout")

    # The path filter checks existing vnodes. Missing paths report denial even
    # outside the sandbox, so probe existing parents as well as sensitive files.
    check = _check_operation()
    if not check("file-write-data", run_root / "project"):
        raise RuntimeError("Darwin sandbox did not grant the live project its write path")
    home = _home()
    denied_paths = [
        results.parent,
        home,
        home / ".claude.json",
        home / ".claude",
        home / ".claude" / "projects",
        home / "Library" / "Keychains",
        home / "Library" / "Keychains" / "login.keychain-db",
        TREE,
        TREE / ".git",
        Path("/private/tmp"),
    ]
    if persist:
        bucket = _bucket(run_root)
        if os.path.lexists(bucket):
            raise RuntimeError("The fresh Claude transcript bucket already exists")
        denied_paths.extend([bucket / "settings.json", bucket / "wrong.jsonl"])
    else:
        bucket = home / ".claude" / "projects" / _project_component(run_root)
        denied_paths.extend([bucket, bucket / TRANSCRIPT_NAME])
    operations = ("file-write-create", "file-write-data", "file-write-unlink")
    if any(check(op, path) for path in denied_paths for op in operations):
        raise RuntimeError("Darwin sandbox allows writes outside the live run's designated paths")


def _executable(path: Path) -> Path:
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("Node and Claude must be supplied as absolute executable files")
    return path.resolve(strict=True)


def _entry() -> Path:
    entry = PACKAGE / "dist" / "index.js"
    metadata = PACKAGE / "package.json"
    if not entry.is_file() or entry.resolve() != entry or metadata.resolve() != metadata:
        raise ValueError("Install the pinned ACP adapter into the worktree with npm ci")
    package = json.loads(metadata.read_text(encoding="utf-8"))
    if (
        package.get("name") != "@agentclientprotocol/claude-agent-acp"
        or package.get("version") != "0.109.0"
        or package.get("bin") != {"claude-agent-acp": "dist/index.js"}
    ):
        raise ValueError("The installed ACP adapter does not match the pinned package and entry")
    return entry


def _parse(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=CASE_BUDGETS)
    parser.add_argument("--budget", required=True, type=int)
    parser.add_argument("--node", required=True, type=Path)
    parser.add_argument("--claude", required=True, type=Path)
    parser.add_argument("--no-persist", action="store_true")
    args = parser.parse_args(argv)
    if args.budget != CASE_BUDGETS[args.case]:
        parser.error(f"{args.case} requires --budget {CASE_BUDGETS[args.case]}")
    if args.no_persist and args.case in PERSISTENT_CASES:
        parser.error("full and recover require persistence")
    return args


def _child_environment(root, results, node, entry, claude):
    home = _home()
    name = pwd.getpwuid(os.geteuid()).pw_name
    return {
        "HOME": str(home),
        "USER": name,
        "LOGNAME": name,
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "TMPDIR": str(root),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "MACP_ACP_LIVE_TMP": str(root),
        "MACP_ACP_LIVE_RESULTS": str(results),
        "MACP_ACP_LIVE_FENCED": "1",
        "MACP_ACP_LIVE_NODE": str(node),
        "MACP_ACP_LIVE_ENTRY": str(entry),
        "MACP_ACP_LIVE_CLAUDE": str(claude),
    }


def main(argv=None) -> int:
    args = _parse(argv)
    try:
        if sys.platform != "darwin" or not SANDBOX_EXEC.is_file():
            raise ValueError("The ACP live launcher requires Darwin sandbox-exec")
        node, claude = _executable(args.node), _executable(args.claude)
        entry = _entry()
        python = TREE / ".venv" / "bin" / "python"
        if not python.is_file() or not os.access(python, os.X_OK):
            raise ValueError("Install the project virtual environment first")

        ARTIFACTS.mkdir(mode=0o700, exist_ok=True)
        if not ARTIFACTS.is_dir() or ARTIFACTS.resolve(strict=True) != ARTIFACTS:
            raise ValueError("The live artifact directory must be canonical")
        results = ARTIFACTS / f"{args.case}-{uuid.uuid4().hex}.jsonl"
        if os.path.lexists(results):
            raise ValueError("The live result path already exists")

        root = Path(tempfile.mkdtemp(prefix=".live-", dir=TREE))
        try:
            (root / "project").mkdir(mode=0o700)
            bucket = _bucket(root) if args.case in PERSISTENT_CASES else None
            if bucket is not None and os.path.lexists(bucket):
                raise ValueError("The fresh Claude transcript bucket already exists")
            command = [
                str(SANDBOX_EXEC),
                "-p",
                _profile(root, results, bucket),
                str(python),
                "-B",
                "-m",
                "pytest",
                "-q",
                "-m",
                "live",
                "-o",
                f"cache_dir={root / 'cache'}",
                str(HERE / "test_live.py"),
                "--acp-live",
                "--acp-live-case",
                args.case,
                "--acp-live-budget",
                str(args.budget),
            ]
            if args.no_persist:
                command.append("--no-persist")
            status = subprocess.run(
                command,
                cwd=TREE,
                env=_child_environment(root, results, node, entry, claude),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                umask=0o077,
            )
        finally:
            shutil.rmtree(root)
    except (OSError, ValueError) as error:
        print(f"ACP live launcher: {error}", file=sys.stderr)
        return 2

    if results.is_file():
        print(f"ACP live result file: {results.relative_to(TREE)}")
    result_status = status.returncode if status.returncode >= 0 else 128 - status.returncode
    print(f"ACP live pytest exited with status {result_status}")
    return result_status


if __name__ == "__main__":
    raise SystemExit(main())
