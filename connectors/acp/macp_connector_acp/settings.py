"""Parse the connector settings that describe one ACP agent installation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Literal

from macpd.agentops.credentials import SOCKET_ENV, TOKEN_ENV

SCRATCH = "{scratch}"
_MAX_TEXT = 4096
_MAX_ARGUMENTS = 64
# The process schemas cap login at 256 characters and detail at 512.
_MAX_LOGIN = 256
_MAX_DETAIL = 512
# missing allows 32 names: the requirements plus the launch components.
_MAX_MISSING = 32
_MAX_REQUIRES = 31
_MAX_PROGRAMS = 16
_PROGRAM = "{program:"
_PROGRAM_NAME = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
_MAX_PROGRAM_NAME = 64
_MAX_MODES = 64
_MAX_MODE_ID = 128
_MAX_LEVELS = 16
_LEVEL = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
_MAX_LEVEL = 64
_ENVIRONMENT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_RESERVED_ENVIRONMENT = frozenset(
    {"HOME", "USER", "LOGNAME", "PATH", "TMPDIR", TOKEN_ENV, SOCKET_ENV}
)
_RESERVED_CAPABILITIES = frozenset({"fs", "terminal"})
VERSION = re.compile(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}")


class SettingsError(ValueError):
    """A connector setting is malformed. The message names the field, never its value."""

    def __init__(self, name: str) -> None:
        self.field = name
        super().__init__(f"Invalid connector setting: {name}")


@dataclass(frozen=True)
class Requirement:
    name: str
    path: PurePath
    access: Literal["execute", "read"]


@dataclass(frozen=True)
class ToolVersion:
    command: tuple[str, ...]
    pattern: re.Pattern[str]
    minimum: tuple[int, int, int] | None
    environment: Mapping[str, str]


@dataclass(frozen=True)
class AgentVersion:
    """The tested range of versions the agent may report at initialize, both ends included."""

    minimum: tuple[int, int, int]
    maximum: tuple[int, int, int]


@dataclass(frozen=True)
class AuthSettings:
    method: str
    status_update: str | None
    kind_update: str | None
    meta_key: str
    accepted_kind: str
    accepted_plans: re.Pattern[str]
    mismatch_kinds: tuple[str, ...]
    login: str
    sign_in_detail: str | None
    mismatch_detail: str | None


@dataclass(frozen=True)
class ToolMeta:
    key: str
    server_source: str


@dataclass(frozen=True)
class ActionRule:
    action: Literal["command", "edit"]
    command: str | None = None
    cwd: str | None = None
    path: str | None = None
    strings: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()
    # Command fields that may carry a string or number and do not change what runs.
    extras: tuple[str, ...] = ()
    # Where a command without the cwd field runs: the session folder, or unknown.
    cwd_fallback: Literal["session"] | None = None


@dataclass(frozen=True)
class AcpSettings:
    command: tuple[str, ...] = ()
    environment: Mapping[str, str] = field(default_factory=dict)
    requires: tuple[Requirement, ...] = ()
    tool_version: ToolVersion | None = None
    # A tested range, or an exact version that is not a plain release.
    agent_version: AgentVersion | str | None = None
    client_capabilities: Mapping[str, Any] = field(default_factory=dict)
    auth: AuthSettings | None = None
    tool_meta: ToolMeta | None = None
    session_meta: Mapping[str, Any] | None = None
    config_options: tuple[tuple[str, str], ...] = ()
    initial_mode: str | None = None
    selectable_modes: frozenset[str] | None = None
    # The ACP session mode each permission level runs in, by level id.
    level_modes: Mapping[str, str] = field(default_factory=dict)
    native_id_pattern: re.Pattern[str] | None = None
    service_tool: str | None = None
    actions: Mapping[str, ActionRule] = field(default_factory=dict)
    usage_source: str = "acp"
    label: str = "ACP"
    tool: str = "The agent tool"
    # The provider's recorded programs by bare name, from initialize.params.programs.
    programs: Mapping[str, Path] = field(default_factory=dict)

    def references(self) -> tuple[str, ...]:
        """The bare program names these settings start or pass on, distinct, in order."""
        names = []
        for command in (
            self.command,
            () if self.tool_version is None else self.tool_version.command,
        ):
            if command and not PurePath(command[0]).is_absolute():
                names.append(command[0])
            names.extend(program_name(item) for item in command[1:] if is_program(item))
        environments = [self.environment]
        if self.tool_version is not None:
            environments.append(self.tool_version.environment)
        for environment in environments:
            names.extend(program_name(value) for value in environment.values() if is_program(value))
        return tuple(dict.fromkeys(names))


def is_program(value: str) -> bool:
    """Whether an environment value is a ``{program:<name>}`` placeholder."""
    return value.startswith(_PROGRAM)


def program_name(value: str) -> str:
    """The program name in a ``{program:<name>}`` placeholder."""
    return value[len(_PROGRAM) : -1]


def _is_program_name(value: str) -> bool:
    """Whether ``value`` is a name the core can record: the manifest's program-name rule."""
    return len(value) <= _MAX_PROGRAM_NAME and _PROGRAM_NAME.fullmatch(value) is not None


def _bad_placeholder(value: str) -> bool:
    """Whether a value starts like ``{program:<name>}`` but is not exactly one."""
    return is_program(value) and (
        not value.endswith("}") or not _is_program_name(program_name(value))
    )


def _object(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise SettingsError(name)
    return value


def _text(value: object, name: str, limit: int = _MAX_TEXT) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= limit or "\0" in value:
        raise SettingsError(name)
    return value


def _optional_text(value: object, name: str, limit: int = _MAX_TEXT) -> str | None:
    return None if value is None else _text(value, name, limit)


def _texts(value: object, name: str, limit: int = _MAX_TEXT) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise SettingsError(name)
    return tuple(_text(item, name, limit) for item in value)


def _pattern(value: object, name: str) -> re.Pattern[str]:
    try:
        return re.compile(_text(value, name))
    except re.error:
        raise SettingsError(name) from None


def _command(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= _MAX_ARGUMENTS:
        raise SettingsError(name)
    command = tuple(_text(item, name) for item in value)
    # A bare name only ever means a recorded program, so it follows the program-name rule.
    if not PurePath(command[0]).is_absolute() and not _is_program_name(command[0]):
        raise SettingsError(name)
    # An argument of exactly {program:<name>} passes a recorded program, such as the script an
    # interpreter runs.
    if any(_bad_placeholder(item) for item in command[1:]):
        raise SettingsError(name)
    return command


def _environment(value: object, name: str) -> dict[str, str]:
    environment = {}
    for key, item in _object(value, name).items():
        if _ENVIRONMENT_NAME.fullmatch(key) is None or key in _RESERVED_ENVIRONMENT:
            raise SettingsError(name)
        if not isinstance(item, str) or len(item) > _MAX_TEXT or "\0" in item:
            raise SettingsError(name)
        if _bad_placeholder(item):
            raise SettingsError(name)
        environment[key] = item
    return environment


def _requires(value: object) -> tuple[Requirement, ...]:
    if not isinstance(value, list) or len(value) > _MAX_REQUIRES:
        raise SettingsError("requires")
    requirements = []
    for item in value:
        entry = _object(item, "requires")
        path = PurePath(_text(entry.get("path"), "requires"))
        if not path.is_absolute() or entry.get("access") not in ("execute", "read"):
            raise SettingsError("requires")
        access: Literal["execute", "read"] = (
            "execute" if entry.get("access") == "execute" else "read"
        )
        requirements.append(Requirement(_text(entry.get("name"), "requires", 64), path, access))
    return tuple(requirements)


def _release(value: str, name: str) -> tuple[int, int, int]:
    if VERSION.fullmatch(value) is None:
        raise SettingsError(name)
    major, minor, patch = (int(part) for part in value.split("."))
    return major, minor, patch


def _tool_version(value: object) -> ToolVersion:
    entry = _object(value, "toolVersion")
    pattern = _pattern(entry.get("pattern"), "toolVersion.pattern")
    if pattern.groups != 1:
        raise SettingsError("toolVersion.pattern")
    minimum = entry.get("minimum")
    return ToolVersion(
        _command(entry.get("command"), "toolVersion.command"),
        pattern,
        None
        if minimum is None
        else _release(_text(minimum, "toolVersion.minimum"), "toolVersion.minimum"),
        _environment(entry.get("environment", {}), "toolVersion.environment"),
    )


def _agent_version(value: object) -> AgentVersion | str:
    """A string is an exact version; an object is a ``{minimum, maximum}`` range."""
    if isinstance(value, str):
        exact = _text(value, "agentVersion")
        if VERSION.fullmatch(exact) is None:
            return exact
        release = _release(exact, "agentVersion")
        return AgentVersion(release, release)
    entry = _object(value, "agentVersion")
    if set(entry) != {"minimum", "maximum"}:
        raise SettingsError("agentVersion")
    minimum, maximum = (
        _release(_text(entry[end], "agentVersion"), "agentVersion")
        for end in ("minimum", "maximum")
    )
    if minimum > maximum:
        raise SettingsError("agentVersion")
    return AgentVersion(minimum, maximum)


def _capabilities(value: object) -> dict[str, Any]:
    capabilities = _object(value, "clientCapabilities")
    if _RESERVED_CAPABILITIES.intersection(capabilities):
        raise SettingsError("clientCapabilities")
    return capabilities


def _auth(value: object) -> AuthSettings:
    entry = _object(value, "auth")
    return AuthSettings(
        method=_text(entry.get("method"), "auth.method"),
        status_update=_optional_text(entry.get("statusUpdate"), "auth.statusUpdate"),
        kind_update=_optional_text(entry.get("kindUpdate"), "auth.kindUpdate"),
        meta_key=_text(entry.get("metaKey"), "auth.metaKey"),
        accepted_kind=_text(entry.get("acceptedKind"), "auth.acceptedKind"),
        accepted_plans=_pattern(entry.get("acceptedPlans"), "auth.acceptedPlans"),
        mismatch_kinds=_texts(entry.get("mismatchKinds", []), "auth.mismatchKinds"),
        login=_text(entry.get("login"), "auth.login", _MAX_LOGIN),
        sign_in_detail=_optional_text(entry.get("signInDetail"), "auth.signInDetail", _MAX_DETAIL),
        mismatch_detail=_optional_text(
            entry.get("mismatchDetail"), "auth.mismatchDetail", _MAX_DETAIL
        ),
    )


def _tool_meta(value: object) -> ToolMeta:
    entry = _object(value, "toolMeta")
    return ToolMeta(
        _text(entry.get("key"), "toolMeta.key"),
        _text(entry.get("serverSource"), "toolMeta.serverSource"),
    )


def _config_options(value: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, list):
        raise SettingsError("configOptions")
    options = []
    for item in value:
        entry = _object(item, "configOptions")
        options.append(
            (
                _text(entry.get("configId"), "configOptions"),
                _text(entry.get("value"), "configOptions"),
            )
        )
    return tuple(options)


def _selectable_modes(value: object) -> frozenset[str]:
    if not isinstance(value, list) or len(value) > _MAX_MODES:
        raise SettingsError("selectableModes")
    return frozenset(_texts(value, "selectableModes", _MAX_MODE_ID))


def _level_modes(value: object) -> dict[str, str]:
    entry = _object(value, "permissionLevels")
    if len(entry) > _MAX_LEVELS:
        raise SettingsError("permissionLevels")
    modes = {}
    for level, item in entry.items():
        if len(level) > _MAX_LEVEL or _LEVEL.fullmatch(level) is None:
            raise SettingsError("permissionLevels")
        mapping = _object(item, "permissionLevels")
        modes[level] = _text(mapping.get("mode"), "permissionLevels", _MAX_MODE_ID)
    return modes


def _action(value: object) -> ActionRule:
    entry = _object(value, "actions")
    action = entry.get("action")
    if action == "command":
        command = _text(entry.get("command"), "actions")
        cwd = _text(entry.get("cwd"), "actions")
        extras = _texts(entry.get("extras", []), "actions")
        if {command, cwd} & set(extras):
            raise SettingsError("actions")
        fallback = entry.get("cwdFallback")
        if fallback not in (None, "session"):
            raise SettingsError("actions")
        return ActionRule(
            "command",
            command=command,
            cwd=cwd,
            extras=extras,
            cwd_fallback="session" if fallback == "session" else None,
        )
    if action == "edit":
        return ActionRule(
            "edit",
            path=_text(entry.get("path"), "actions"),
            strings=_texts(entry.get("strings", []), "actions"),
            flags=_texts(entry.get("flags", []), "actions"),
        )
    raise SettingsError("actions")


def _programs(value: object) -> dict[str, Path]:
    entry = _object(value, "programs")
    if len(entry) > _MAX_PROGRAMS:
        raise SettingsError("programs")
    programs = {}
    for name, item in entry.items():
        path = _text(item, "programs")
        if not _is_program_name(name):
            raise SettingsError("programs")
        if not PurePath(path).is_absolute():
            raise SettingsError("programs")
        programs[name] = Path(path)
    return programs


def _bounded(settings: AcpSettings) -> AcpSettings:
    """Keep ``missing`` within its 32 names: the requirements plus the launch components."""
    components = len(settings.references())
    if not settings.command or PurePath(settings.command[0]).is_absolute():
        components += 1
    if len(settings.requires) + components > _MAX_MISSING:
        raise SettingsError("requires" if settings.requires else "environment")
    return settings


def parse_settings(value: object, programs: object = None) -> AcpSettings:
    """Validate initialize.params.connector.settings and initialize.params.programs.

    Unknown members are ignored. A bare program name resolves only through ``programs``.
    """
    parsed: dict[str, Any] = {}
    if programs is not None:
        parsed["programs"] = _programs(programs)
    if value is None:
        return AcpSettings(**parsed)
    entry = _object(value, "settings")
    if "command" in entry:
        parsed["command"] = _command(entry["command"], "command")
    if "environment" in entry:
        parsed["environment"] = _environment(entry["environment"], "environment")
    if "requires" in entry:
        parsed["requires"] = _requires(entry["requires"])
    if "toolVersion" in entry:
        parsed["tool_version"] = _tool_version(entry["toolVersion"])
    if "agentVersion" in entry:
        parsed["agent_version"] = _agent_version(entry["agentVersion"])
    if "clientCapabilities" in entry:
        parsed["client_capabilities"] = _capabilities(entry["clientCapabilities"])
    if "auth" in entry:
        parsed["auth"] = _auth(entry["auth"])
    if "toolMeta" in entry:
        parsed["tool_meta"] = _tool_meta(entry["toolMeta"])
    if "sessionMeta" in entry:
        parsed["session_meta"] = _object(entry["sessionMeta"], "sessionMeta")
    if "configOptions" in entry:
        parsed["config_options"] = _config_options(entry["configOptions"])
    if "initialMode" in entry:
        parsed["initial_mode"] = _text(entry["initialMode"], "initialMode")
    if "selectableModes" in entry:
        parsed["selectable_modes"] = _selectable_modes(entry["selectableModes"])
    if "permissionLevels" in entry:
        parsed["level_modes"] = _level_modes(entry["permissionLevels"])
    if "nativeIdPattern" in entry:
        parsed["native_id_pattern"] = _pattern(entry["nativeIdPattern"], "nativeIdPattern")
    if "serviceTool" in entry:
        parsed["service_tool"] = _text(entry["serviceTool"], "serviceTool")
    if "actions" in entry:
        parsed["actions"] = {
            _text(name, "actions"): _action(rule)
            for name, rule in _object(entry["actions"], "actions").items()
        }
    for key, name in (("usageSource", "usage_source"), ("label", "label"), ("tool", "tool")):
        if key in entry:
            parsed[name] = _text(entry[key], key, 128)
    return _bounded(AcpSettings(**parsed))
