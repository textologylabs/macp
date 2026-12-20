"""Agent-neutral host for provider and connector programs.

Programs run in their own processes, launched through the service's Host, and
speak JSON-RPC 2.0 over standard input and output, one message per line, as
described in the provider and connector process protocol of the contracts/v3
README.
"""

from .channel import (
    Channel,
    ChannelFailure,
    OversizeMessage,
    ProtocolViolation,
    RemoteError,
    RequestExpired,
)
from .host import MethodNotFound, ProcessHost, Program, ProgramError, wire_spec
from .isolation import (
    Isolation,
    MacOSIsolation,
    Unisolated,
    minimal_environment,
    platform_isolation,
)
from .limits import ProcessLimits
from .programs import (
    PROTOCOL_MAJOR,
    PROTOCOL_MINOR,
    Command,
    ConnectorProgram,
    ConnectorRef,
    ConnectorSetup,
    ProcessScope,
    ProviderSetup,
    resolve_command,
)

__all__ = [
    "PROTOCOL_MAJOR",
    "PROTOCOL_MINOR",
    "Channel",
    "ChannelFailure",
    "Command",
    "ConnectorProgram",
    "ConnectorRef",
    "ConnectorSetup",
    "Isolation",
    "MacOSIsolation",
    "MethodNotFound",
    "OversizeMessage",
    "ProcessHost",
    "ProcessLimits",
    "ProcessScope",
    "Program",
    "ProgramError",
    "ProtocolViolation",
    "ProviderSetup",
    "RemoteError",
    "RequestExpired",
    "Unisolated",
    "minimal_environment",
    "platform_isolation",
    "resolve_command",
    "wire_spec",
]
