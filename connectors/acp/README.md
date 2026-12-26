# Generic ACP connector

`macp_connector_acp` runs managed MACP sessions against any agent that speaks the [Agent Client Protocol](https://agentclientprotocol.com/protocol/v1/schema) (ACP) version 1 over stdio. It starts one agent process per managed session, translates the agent's ACP stream into the session events defined in `contracts/v3`, and routes permission requests to the session owner.

The connector runs as its own process and talks to the MACP core over the provider and connector process protocol (`contracts/v3/README.md`, section "Provider and connector process protocol"). The core passes the settings below in `initialize.params.connector.settings`.

The connector code names no agent tool. Everything that is specific to one agent, such as its launch command, its account check and the names of its tools, comes from the settings.

## Settings

The settings are one JSON object with camelCase members. Unknown members are ignored. A missing or empty object gives a connector with no launch command: every session operation then reports `not-installed` with the missing component `command`. A member that is present but malformed is rejected, and the error names the member without echoing its value.

A bare program name in these settings resolves only through `initialize.params.programs`: the absolute paths the core recorded when it detected or installed the provider's programs, by bare name. Nothing is searched on `PATH`. A bare name with no recorded path, or whose recorded file is missing or not executable, is reported by its name in `missing` with reason `not-installed`. The core records paths again when the owner lists providers, so that is the step that clears it after a program moves. `programs` holds up to 16 names matching `^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$` (up to 64 characters), each an absolute path of 1-4096 characters; a malformed `programs` is rejected like a malformed setting.

| Member | Type | Meaning |
|---|---|---|
| `command` | list of 1-64 strings | The agent launch command. Each element has 1-4096 characters and no NUL. Element 0 is an absolute path or a bare program name (matching `^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$`, up to 64 characters), which resolves only to its recorded path. The executable must exist and be executable. An argument of exactly `{program:<name>}` is replaced by that program's recorded path, so an interpreter can start a recorded script (`["node", "{program:example-acp}"]`); any other argument starting with `{program:` is rejected. An unusable absolute executable reports as `command`; an unusable bare name or argument program reports under its name. |
| `environment` | object of name to string | Extra variables for the agent process. Names match `^[A-Za-z_][A-Za-z0-9_]*$` and must not be `HOME`, `USER`, `LOGNAME`, `PATH`, `TMPDIR` or the agent-operations token and socket variables. A value of exactly `{scratch}` is replaced by the per-session scratch directory. A value of exactly `{program:<name>}`, with a program name as for `command`, is replaced by that program's recorded path; any other value starting with `{program:` is rejected. Any other value is used literally. |
| `requires` | list of up to 31 `{name, path, access}` | Further files the launch needs, so that `missing` never names more than 32 components: the requirements plus the launch components (each distinct bare program name the settings reference, or `command` for an absolute or empty command) may not exceed 32. `name` has 1-64 characters and is reported in `missing` when the file is unusable. `path` is absolute. `access` is `execute` or `read`. An entry whose path is the launch executable reports that executable under the entry's name; otherwise an unusable executable reports as `command`. |
| `toolVersion` | object | Optional version probe. `command` is a list like `command`; a bare element 0 and each `{program:<name>}` argument resolve only to their recorded paths. `pattern` is a regular expression with exactly one capturing group; it must match the whole of the probe's standard output, decoded as ASCII, and the group must be a version `X.Y.Z` with 1-5 digits per part. `minimum` is an optional inclusive minimum `X.Y.Z`. `environment` follows the `environment` rules. A failed probe reports `update-needed`. Without a probe, `toolVersion` in the check result is null. |
| `agentVersion` | string or object | Optional `agentInfo.version` the agent must report in its ACP `initialize` reply: a string is an exact version, and `{minimum, maximum}` (plain x.y.z, minimum not above maximum) is the tested range, both ends included. Below the minimum gives `update-needed`; above the maximum, or a reported version that is not a plain x.y.z, gives `untested-version`. A newer version is refused until it is tested. A provider that declares a range here also declares it in `requires.versions` of its manifest, so the provider listing reports an installed version outside it before a session starts. |
| `clientCapabilities` | object | Merged into the ACP `initialize` client capabilities. The connector always sends `fs.readTextFile` false, `fs.writeTextFile` false and `terminal` false, so `fs` and `terminal` are rejected here. |
| `auth` | object | Optional account check; see below. Without it the connector sends no account request, and an ACP `-32000` error still reports `sign-in-needed`. |
| `toolMeta` | `{key, serverSource}` | Optional. `key` is the `_meta` member on tool frames that holds `toolName`, `mcpServer`, `parentToolUseId`, `subagentId` and `agentId`. `serverSource` is the `mcpServer.source` value that marks a server supplied in `session/new`. |
| `sessionMeta` | object | Sent unchanged as `_meta` on `session/new` and `session/load`. Omitted when absent. |
| `configOptions` | list of `{configId, value}` | Strings sent as `configOptions` on `session/new` and `session/load`. When a session requests a model, the connector appends `{configId: "model", value: <model>}`. |
| `initialMode` | string | Optional mode that `session/new` and `session/load` must report, and that later mode updates must keep unless the owner switches mode (see Modes). Without it the mode is not checked. |
| `permissionLevels` | object of level id to `{mode}` | Optional native mode for each permission level, up to 16 level ids matching `^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$` (up to 64 characters), each `mode` an ACP session mode id of 1-128 characters. A session at a mapped level sends its mode as the `mode` config option on `session/new` and `session/load` (replacing the one in `configOptions`, or added), requires the agent's reply to report it, as with `initialMode`, and switches back to it with `session/set_mode` before each delivery. A session at an unmapped level keeps `initialMode`. |
| `selectableModes` | list of up to 64 strings | Optional allow-list of the mode ids the owner may switch to with `capability/modes/set`, each of 1-128 characters. Without it the owner may switch to any mode the agent lists. |
| `nativeIdPattern` | regular expression | Must match the whole ACP session id, which always has 1-512 characters. Without it any such string without control characters is accepted. |
| `serviceTool` | string | The exact tool name under which the agent reports the service's `start_guide` MCP tool. Without it no tool is treated as the service's. |
| `actions` | object of tool name to rule | How permission requests are classified. `{action: "command", command, cwd, extras, cwdFallback}` names the input fields holding the command and its absolute working directory. The optional `extras` lists fields that may also be present with a string or number value and do not change what runs, such as a description or a timeout. The optional `cwdFallback: "session"` means a call without the working-directory field runs in the session folder; use it only when the agent returns there after each command. A classified command is passed to the service as `{command}`, plus `cwd` when the call named one, and a tool call with a command rule reports its command as activity detail. `{action: "edit", path, strings, flags}` names the field holding the absolute path, the required string fields and the optional boolean fields. A request that does not match its rule exactly, or names a tool without a rule, is classified `other`, which is never eligible for remembered rules or automatic allowance. |
| `usageSource` | string | The `source` label on usage events. Default `acp`. |
| `label` | string | Display label used in owner-facing texts. Default `ACP`. |
| `tool` | string | Display name of the agent tool. Default `The agent tool`. |

### Account check

| Member | Meaning |
|---|---|
| `method` | ACP request that returns the account status `{state, accounts}`. The connector requires `state` `authenticated` and exactly one account with `active` true. |
| `statusUpdate` | Optional notification carrying the same status shape. |
| `kindUpdate` | Optional notification carrying `{authStatus: {kind, account: {plan}}}`. |
| `metaKey` | Member under each account's `_meta` that holds `{kind, plan}`. |
| `acceptedKind` | The account kind managed sessions may use. |
| `acceptedPlans` | Regular expression that must match the whole plan. |
| `mismatchKinds` | Kinds that report `login-mismatch` instead of `sign-in-needed`. |
| `login` | Text of 1-256 characters reported as `login` in a ready check result. |
| `signInDetail`, `mismatchDetail` | Optional owner-facing texts of 1-512 characters for `sign-in-needed` and `login-mismatch`. |

### Child environment

The agent process gets only `HOME`, `USER` and `LOGNAME` from the account database, `PATH=/usr/bin:/bin:/usr/sbin:/sbin`, `TMPDIR` set to a private per-session scratch directory, and the variables from `environment`. That `PATH` is never searched for a configured program; the connector starts only absolute or recorded paths. Credentials for the service's MCP server travel only in the `session/new` or `session/load` MCP server descriptor, never in arguments or the agent's environment.

## Example

Settings for an agent called `example-agent`, installed with a separate launcher script:

```
{
  "command": ["/opt/example-agent/bin/node", "/opt/example-agent/acp/index.js"],
  "requires": [
    {"name": "runtime", "path": "/opt/example-agent/bin/node", "access": "execute"},
    {"name": "adapter", "path": "/opt/example-agent/acp/index.js", "access": "read"}
  ],
  "environment": {"EXAMPLE_AGENT_TMPDIR": "{scratch}"},
  "toolVersion": {
    "command": ["/opt/example-agent/bin/example-agent", "--version"],
    "pattern": "example-agent ([0-9]+\\.[0-9]+\\.[0-9]+)\\s*",
    "minimum": "1.4.0"
  },
  "auth": {
    "method": "auth/status",
    "metaKey": "exampleAgent",
    "acceptedKind": "account",
    "acceptedPlans": "(?i)team|enterprise",
    "mismatchKinds": ["api_key"],
    "login": "Example account"
  },
  "toolMeta": {"key": "exampleAgent", "serverSource": "session"},
  "configOptions": [{"configId": "mode", "value": "ask"}],
  "initialMode": "ask",
  "serviceTool": "mcp__macp__start_guide",
  "actions": {
    "shell": {"action": "command", "command": "command", "cwd": "cwd"},
    "write_file": {"action": "edit", "path": "path", "strings": ["content"]}
  },
  "usageSource": "example-agent-acp",
  "label": "Example ACP",
  "tool": "Example Agent"
}
```

The smallest working settings are a launch command alone, for example `{"command": ["example-agent", "--acp"]}`.

The built-in provider manifests under `providers/` carry their settings in `connector.settings`. Each manifest names its programs by bare name in `requires.binary` and `requires.programs`, so the core can record their paths; the settings refer to them only by those names. The Claude Code and Codex manifests start their npm adapter as `node {program:<adapter>}`, so the recorded interpreter runs the recorded script and nothing goes through `/usr/bin/env`. The Claude Code manifest also holds the account check, the mode guard, the session options that turn off user hooks, setting sources and other MCP configuration, the CLI version check and the `CLAUDE_CODE_EXECUTABLE` variable, both through the recorded `claude` program. The tests replace the launch command with absolute paths for the scripted adapter.

## Running

The core starts the connector as `python -m macp_connector_acp`. Standard input and output carry the process protocol, one JSON-RPC 2.0 message per line of at most 4 MiB, and nothing else. Standard error is a diagnostic log that never contains the program token or the agent-operations credential. `TMPDIR` is the connector's scratch folder: it keeps a private `macp-acp-sessions` folder there with one subfolder per session.

The connector answers these methods:

| Method | Answer |
|---|---|
| `initialize` | `interfaces` `["session"]`, `capabilities` `{"modes": {"major": 1, "minor": 0}}`, `program` `macp-acp-connector`. It requires protocol major 1 and reads `params.connector.settings` and `params.programs`. |
| `session/check`, `open`, `deliver`, `interrupt`, `recover`, `close` | The Sessions interface verbs. `session/deliver` answers once the prompt is handed over; its turn events follow as `session/event` notifications. |
| `session/settle_permission` | Settles a permission event once. |
| `session/set_permissions` | Switches a live session to the new level's mode (its `permissionLevels` mode, or `initialMode` for an unmapped level) with ACP `session/set_mode`, also during a turn, and answers `{}`. It sends nothing when the session has no open agent connection, no mode applies or the session is already in it. A mode the agent does not list, or an error reply, gives `unsupported`. |
| `capability/modes/list`, `capability/modes/set` | The Modes capability; see Modes. |
| `shutdown` | Closes every ACP session, reaps the agent processes, answers `{}` and exits with status 0. End of input does the same without an answer. |

### Running through the process host

The core names no connector package. It launches `python -m macp_connector_acp` only when the composition root lists it in `SessionConfig.connectors` under the connector id `acp`, as a `ConnectorProgram` with an absolute interpreter path. A provider whose manifest names connector `acp` then gets its own connector process, keyed `connector:<provider id>:acp`, started with only `HOME`, `USER`, `LOGNAME`, `PATH` and `TMPDIR` in its environment when the provider's first session needs it. Without that entry, such a provider is listed as needing a later version and its session start is unsupported.

The core pings the connector process as a keepalive. The connector answers `ping` itself, straight away and in the order it reads requests, echoing `pingId` and `sentAt` with its own `answeredAt`; a `pingId` or `sentAt` that is not a string gets -32602. A ping never reaches the agent, so it costs no prompt and does not keep the agent's own session from going idle. A connector that stops answering pings is stopped by the core, and its sessions recover when next needed.

### Keepalive

The connector offers the `keepalive` capability. `capability/keepalive/check` `{sessionId}` answers `{state}` from the connector's own state: `alive` while the session's agent connection is open or still being set up, and `gone` when the connector holds no connection for the session, the connection is closing, or the agent process has ended. A `sessionId` that is not a string gets -32602. The check sends nothing to the agent, so it costs no prompt and starts no turn. It also cannot keep the agent's own session from going idle: ACP has no keepalive message, and only a prompt would reset an agent's idle timer. On `gone` the core shows the session as away and recovers it through `session/recover`, which the connector serves with ACP `session/load`.

### Modes

The agent reports its modes in the `modes` object of its `session/new` and `session/load` replies: `availableModes` lists them and `currentModeId` names the current one. The connector keeps up to 64 entries whose `id` and `name` are strings of 1-128 characters, with a `description` of 1-1024 characters when one is given; it skips other entries. An agent that sends no `modes` object has no modes and no current mode. The connector then follows `current_mode_update` notifications and `config_option_update` notifications for the `mode` option.

`capability/modes/list` `{sessionId}` answers `{modes: [{id, name, description?}], current}`, where `current` is null when the agent has not named a mode. `capability/modes/set` `{sessionId, modeId}` sends ACP `session/set_mode` for the session and answers `{current}` once the agent accepts. A mode that is not listed, not in `selectableModes` when that is set, or owned by a permission level in `permissionLevels`, gets `unsupported` and sends no ACP request. An error reply from the agent also gives `unsupported`. A session without an open agent connection gets `native-missing`.

With `initialMode` set, any mode change the owner did not request ends the connection, and the turn in progress fails with `stream-invalid`. A successful `capability/modes/set` makes the new mode the one later updates must keep. Each new agent connection, for example after `session/recover` or a reconnect before a delivery, starts again from `initialMode`, or from the mode of the session's permission level when `permissionLevels` maps it. Without `initialMode`, changes the agent makes by itself are accepted and reported as the current mode.

Errors use these codes:

| Code | Meaning |
|---|---|
| -32700 | A line is not valid JSON, has duplicate keys, non-finite numbers or lone surrogates. The answer has a null id and reading continues. A line over the limit gets the same answer and the connector exits with status 1. |
| -32600 | A request before `initialize`, a second `initialize`, or a malformed request envelope. |
| -32601 | A method the connector does not implement. |
| -32602 | Invalid params, an unsupported protocol version, a malformed setting (the message names the member) or an unknown permission. |
| -32603 | An unexpected internal failure. The log names only the method. |
| -32000 | A session failure. `data.reason` is the session reason and `data.detail` an owner-facing text. |

### Failure reasons

A blocked `session/check`, a -32000 error and a failed turn's `ended` event carry one of these reasons. The detail is a fixed text with the provider's label or tool name and never contains agent output, paths or ids.

| Reason | When the connector uses it |
|---|---|
| `not-installed` | A launch component is missing or unusable at its recorded path, including a program removed after the component check, before the version check or the launch. |
| `version-check-failed` | The CLI version command could not start, exited non-zero, printed more than 256 bytes or non-ASCII output, or did not match its pattern or a plain x.y.z version. |
| `update-needed` | The CLI version is below `toolVersion.minimum`, the adapter reports a version below the `agentVersion` minimum (or other than an exact string `agentVersion`), the agent does not speak ACP protocol 1, or a saved session needs `session/load` and the agent does not offer it. |
| `untested-version` | The adapter reports a version above the `agentVersion` maximum, or a version that is not a plain x.y.z release. |
| `sign-in-needed` | The agent answered ACP `auth_required` (-32000), or the account check did not report a signed-in account. |
| `login-mismatch` | The account check reported a credential kind that managed sessions cannot use. |
| `agent-exited` | The agent closed its output (it exited) during setup or a turn while the connector was not closing it. The connector logs the exit status. |
| `agent-refused` | The agent answered a request with a JSON-RPC error that has no specific meaning. The detail ends with the error number, for example "(error 1001)". |
| `stream-invalid` | The agent sent data the connector cannot read, broke the mode guard, or the connection was lost while the connector was closing it. An update of an unknown kind is logged and skipped instead. |
| `launch-failed` | The operating system could not start a program that is still in place, or the connector could not stop an agent process. |
| `native-missing`, `model-unavailable`, `folder-missing`, `unsupported`, `busy`, `timeout`, `interrupted` | As named: a saved session the agent cannot load (-32002 on `session/load`), a model the agent cannot select (-32602), a missing folder, an unsupported configuration, a turn already running, no answer in time, a cancelled turn. |

Known gap: the protocol carries the agent-operations server only on `session/open` and `session/recover`. When the connector reconnects a lost agent process by itself, for example before a delivery, it reuses the server from the last of those requests for that session, so a credential the core has rotated since then does not reach the agent.
