"""Launch one opt-in ACP live case under a Darwin filesystem write fence.

The Codex case alone can run outside the fence with --outside-fence, off by default, to tell a
fence problem from an adapter problem.
"""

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
    "kiro": 1,
    "codex": 1,
}
CASE_PROVIDERS = {case: "claude" for case in CASE_BUDGETS} | {"kiro": "kiro", "codex": "codex"}
# The executables each provider's launch needs, as launcher options.
PROVIDER_TOOLS = {"claude": ("node", "claude"), "kiro": ("kiro",), "codex": ("node", "codex")}
PERSISTENT_CASES = {"full", "recover"}
PACKAGE = HERE / "node_modules" / "@agentclientprotocol" / "claude-agent-acp"
CODEX_PACKAGE = HERE / "node_modules" / "@agentclientprotocol" / "codex-acp"
CODEX_VERSION = "2.18.0"
TRANSCRIPT_NAME = "01234567-89ab-cdef-0123-456789abcdef.jsonl"


def _home() -> Path:
    return Path(pwd.getpwuid(os.geteuid()).pw_dir).resolve(strict=True)


def home_grants(provider: str) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """Home folders the provider's agent tool writes its own state to, and files kept out.

    Claude's transcript bucket is granted separately, per run. Kiro keeps its sessions,
    session leases, session index and logs, and its CLI database, including the login it
    refreshes, in these folders; session/new fails when any of them is unwritable. Codex keeps
    sessions, logs, state databases and its refreshed login in its home folder, and its
    configuration stays read-only.
    """
    home = _home()
    if provider == "kiro":
        return (
            home / ".kiro" / "sessions",
            home / ".kiro" / "session-leases",
            home / ".kiro" / "session-index",
            home / ".kiro" / "logs",
            home / "Library" / "Application Support" / "kiro-cli",
        ), ()
    if provider == "codex":
        codex = home / ".codex"
        return (codex,), (codex / "config.toml", codex / "AGENTS.md")
    return (), ()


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


def _profile(root: Path, results: Path, bucket: Path | None, provider: str = "claude") -> str:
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
    grants, kept = home_grants(provider)
    rules.extend(f"(allow file-write* {_literal('subpath', path)})" for path in grants)
    # Later rules take precedence, so these files stay unwritable inside a granted folder.
    rules.extend(f"(deny file-write* {_literal('literal', path)})" for path in kept)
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


def require_fence(
    run_root: Path, results: Path, persist: bool, provider: str = "claude", outside: bool = False
) -> None:
    """Fail closed before the fixture creates a result, store, or vendor process.

    Outside the fence, only the Codex case runs, and only the layout is checked.
    """
    if sys.platform != "darwin" or (not outside and os.environ.get("MACP_ACP_LIVE_FENCED") != "1"):
        raise RuntimeError("The ACP live test requires the Darwin fenced launcher")
    if outside and (provider != "codex" or os.environ.get("MACP_ACP_LIVE_OUTSIDE_FENCE") != "1"):
        raise RuntimeError("Only the launcher's Codex case runs outside the write fence")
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
    if outside:
        return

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
        home / ".kiro" / "settings",
        home / ".kiro" / "steering",
        home / ".codex" / "config.toml",
        TREE,
        TREE / ".git",
        Path("/private/tmp"),
    ]
    grants, kept = home_grants(provider)
    denied_paths.extend(kept)
    if provider != "codex":
        denied_paths.extend([home / ".codex", home / ".codex" / "auth.json"])
    if provider != "kiro":
        denied_paths.append(home / ".kiro" / "sessions")
    if any(path.is_dir() and not check("file-write-data", path) for path in grants):
        raise RuntimeError("Darwin sandbox did not grant the agent tool its state folders")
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
        raise ValueError("Agent tools must be supplied as absolute executable files")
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


def _codex_entry() -> Path:
    entry = CODEX_PACKAGE / "dist" / "index.js"
    metadata = CODEX_PACKAGE / "package.json"
    if not entry.is_file() or entry.resolve() != entry or metadata.resolve() != metadata:
        raise ValueError("Install the pinned Codex ACP adapter into the worktree with npm ci")
    package = json.loads(metadata.read_text(encoding="utf-8"))
    if (
        package.get("name") != "@agentclientprotocol/codex-acp"
        or package.get("version") != CODEX_VERSION
        or package.get("bin") != {"codex-acp": "dist/index.js"}
    ):
        raise ValueError("The installed Codex ACP adapter does not match the pinned package")
    return entry


def _parse(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=CASE_BUDGETS)
    parser.add_argument("--budget", required=True, type=int)
    parser.add_argument("--node", type=Path)
    parser.add_argument("--claude", type=Path)
    parser.add_argument("--kiro", type=Path)
    parser.add_argument("--codex", type=Path)
    parser.add_argument("--no-persist", action="store_true")
    parser.add_argument("--outside-fence", action="store_true")
    args = parser.parse_args(argv)
    if args.budget != CASE_BUDGETS[args.case]:
        parser.error(f"{args.case} requires --budget {CASE_BUDGETS[args.case]}")
    if args.no_persist and args.case in PERSISTENT_CASES:
        parser.error("full and recover require persistence")
    provider = CASE_PROVIDERS[args.case]
    if args.no_persist and provider != "claude":
        parser.error("--no-persist applies to the Claude cases only")
    if args.outside_fence and args.case != "codex":
        parser.error("--outside-fence applies to the codex case only")
    tools = PROVIDER_TOOLS[provider]
    for tool in ("node", "claude", "kiro", "codex"):
        given = getattr(args, tool) is not None
        if given != (tool in tools):
            needed = " ".join(f"--{name}" for name in tools)
            parser.error(f"{args.case} takes exactly {needed}")
    return args


def _child_environment(root, results, provider, tools, outside=False):
    home = _home()
    name = pwd.getpwuid(os.geteuid()).pw_name
    fence = {"MACP_ACP_LIVE_FENCED": "0", "MACP_ACP_LIVE_OUTSIDE_FENCE": "1"} if outside else {}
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
        "MACP_ACP_LIVE_PROVIDER": provider,
        **{f"MACP_ACP_LIVE_{name.upper()}": str(path) for name, path in tools.items()},
        **fence,
    }


def main(argv=None) -> int:
    args = _parse(argv)
    try:
        if sys.platform != "darwin" or not SANDBOX_EXEC.is_file():
            raise ValueError("The ACP live launcher requires Darwin sandbox-exec")
        provider = CASE_PROVIDERS[args.case]
        tools = {name: _executable(getattr(args, name)) for name in PROVIDER_TOOLS[provider]}
        if provider == "claude":
            tools["entry"] = _entry()
        elif provider == "codex":
            tools["entry"] = _codex_entry()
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
            # Outside the fence, only the Codex case runs, without sandbox-exec.
            fence = []
            if not args.outside_fence:
                fence = [str(SANDBOX_EXEC), "-p", _profile(root, results, bucket, provider)]
            command = [
                *fence,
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
                env=_child_environment(root, results, provider, tools, args.outside_fence),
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
