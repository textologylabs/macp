# Generic ACP connector

`macp_connector_acp` runs managed MACP sessions against any agent that speaks the [Agent Client Protocol](https://agentclientprotocol.com/protocol/v1/schema) (ACP) version 1 over stdio. It starts one agent process per managed session, translates the agent's ACP stream into the session events defined in `contracts/v3`, and routes permission requests to the session owner.

The connector runs as its own process and talks to the MACP core over the provider and connector process protocol (`contracts/v3/README.md`, section "Provider and connector process protocol"). The core passes the settings below in `initialize.params.connector.settings`.

The connector code names no agent tool. Everything that is specific to one agent, such as its launch command, its account check and the names of its tools, comes from the settings.

## Settings

The settings are one JSON object with camelCase members. Unknown members are ignored. A missing or empty object gives a connector with no launch command: every session operation then reports `not-installed` with the missing component `command`. A member that is present but malformed is rejected, and the error names the member without echoing its value.

| Member | Type | Meaning |
|---|---|---|
| `command` | list of 1-64 strings | The agent launch command. Each element has 1-4096 characters and no NUL. Element 0 is an absolute path or a bare program name, which is resolved on the connector's `PATH`. The executable must exist and be executable. |
| `environment` | object of name to string | Extra variables for the agent process. Names match `^[A-Za-z_][A-Za-z0-9_]*$` and must not be `HOME`, `USER`, `LOGNAME`, `PATH`, `TMPDIR` or the agent-operations token and socket variables. A value of exactly `{scratch}` is replaced by the per-session scratch directory; any other value is used literally. |
| `requires` | list of `{name, path, access}` | Further files the launch needs. `name` has 1-64 characters and is reported in `missing` when the file is unusable. `path` is absolute. `access` is `execute` or `read`. An entry whose path is the launch executable reports that executable under the entry's name; otherwise an unusable executable reports as `command`. |
| `toolVersion` | object | Optional version probe. `command` is a list like `command` with an absolute element 0. `pattern` is a regular expression with exactly one capturing group; it must match the whole of the probe's standard output, decoded as ASCII, and the group must be a version `X.Y.Z` with 1-5 digits per part. `minimum` is an optional inclusive minimum `X.Y.Z`. `environment` follows the `environment` rules. A failed probe reports `update-needed`. Without a probe, `toolVersion` in the check result is null. |
| `agentVersion` | string | Optional exact `agentInfo.version` the agent must report in its ACP `initialize` reply. |
| `clientCapabilities` | object | Merged into the ACP `initialize` client capabilities. The connector always sends `fs.readTextFile` false, `fs.writeTextFile` false and `terminal` false, so `fs` and `terminal` are rejected here. |
| `auth` | object | Optional account check; see below. Without it the connector sends no account request, and an ACP `-32000` error still reports `sign-in-needed`. |
| `toolMeta` | `{key, serverSource}` | Optional. `key` is the `_meta` member on tool frames that holds `toolName`, `mcpServer`, `parentToolUseId`, `subagentId` and `agentId`. `serverSource` is the `mcpServer.source` value that marks a server supplied in `session/new`. |
| `sessionMeta` | object | Sent unchanged as `_meta` on `session/new` and `session/load`. Omitted when absent. |
| `configOptions` | list of `{configId, value}` | Strings sent as `configOptions` on `session/new` and `session/load`. When a session requests a model, the connector appends `{configId: "model", value: <model>}`. |
| `initialMode` | string | Optional mode that `session/new` and `session/load` must report, and that later mode updates must keep. Without it the mode is not checked. |
| `nativeIdPattern` | regular expression | Must match the whole ACP session id. Without it any string of 1-512 characters without control characters is accepted. |
| `serviceTool` | string | The exact tool name under which the agent reports the service's `start_guide` MCP tool. Without it no tool is treated as the service's. |
| `actions` | object of tool name to rule | How permission requests are classified. `{action: "command", command, cwd}` names the input fields holding the command and its absolute working directory. `{action: "edit", path, strings, flags}` names the field holding the absolute path, the required string fields and the optional boolean fields. A request that does not match its rule exactly, or names a tool without a rule, is classified `other`, which is never eligible for remembered rules or automatic allowance. |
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
| `login` | Text reported as `login` in a ready check result. |
| `signInDetail`, `mismatchDetail` | Optional owner-facing texts for `sign-in-needed` and `login-mismatch`. |

### Child environment

The agent process gets only `HOME`, `USER` and `LOGNAME` from the account database, `PATH=/usr/bin:/bin:/usr/sbin:/sbin`, `TMPDIR` set to a private per-session scratch directory, and the variables from `environment`. Credentials for the service's MCP server travel only in the `session/new` or `session/load` MCP server descriptor, never in arguments or the agent's environment.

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

## Running

The core starts the connector as `python -m macp_connector_acp`. Standard input and output carry the process protocol, one JSON-RPC 2.0 message per line of at most 4 MiB, and nothing else. Standard error is a diagnostic log that never contains the program token or the agent-operations credential. `TMPDIR` is the connector's scratch folder: it keeps a private `macp-acp-sessions` folder there with one subfolder per session.

The connector answers these methods:

| Method | Answer |
|---|---|
| `initialize` | `interfaces` `["session"]`, no capabilities, `program` `macp-acp-connector`. It requires protocol major 1 and reads `params.connector.settings`. |
| `session/check`, `open`, `deliver`, `interrupt`, `recover`, `close` | The Sessions interface verbs. `session/deliver` answers once the prompt is handed over; its turn events follow as `session/event` notifications. |
| `session/settle_permission` | Settles a permission event once. |
| `shutdown` | Closes every ACP session, reaps the agent processes, answers `{}` and exits with status 0. End of input does the same without an answer. |

Errors use these codes:

| Code | Meaning |
|---|---|
| -32700 | A line is not valid JSON, has duplicate keys, non-finite numbers or lone surrogates. The answer has a null id and reading continues. A line over the limit gets the same answer and the connector exits with status 1. |
| -32600 | A request before `initialize`, a second `initialize`, or a malformed request envelope. |
| -32601 | A method the connector does not implement. |
| -32602 | Invalid params, an unsupported protocol version, a malformed setting (the message names the member) or an unknown permission. |
| -32603 | An unexpected internal failure. The log names only the method. |
| -32000 | A session failure. `data.reason` is the session reason and `data.detail` an owner-facing text. |

Known gap: the protocol carries the agent-operations server only on `session/open` and `session/recover`. When the connector reconnects a lost agent process by itself, for example before a delivery, it reuses the server from the last of those requests for that session, so a credential the core has rotated since then does not reach the agent.
