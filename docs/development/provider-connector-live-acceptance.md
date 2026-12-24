# Provider and connector architecture: live acceptance

This note records spec task 8 of `.kiro/specs/provider-connector-architecture/` (requirements 6.4 and 12.3). Each live case ran the real managed Service and session manager, the process host and the generic ACP connector as its own program, against an installed agent tool and an existing login. The harness and its commands are in [tests/hosts/acp_live/README.md](../../tests/hosts/acp_live/README.md).

## Environment

| Item | Version |
| --- | --- |
| macOS | 27.2.1, arm64 |
| Node | 22.17.0 |
| Claude Code | 2.1.334, through `@agentclientprotocol/claude-agent-acp` 0.109.0 |
| Kiro CLI | 3.8.2 (`kiro-cli acp`) |
| Codex CLI | 0.172.0, through `@agentclientprotocol/codex-acp` 2.18.0 (probe pending) |

Every case ran inside the harness's Darwin write fence. The macOS process isolation interface is still the logging stub (requirement 11.5 is open).

## Results

| Case | Prompts | Result |
| --- | ---: | --- |
| Claude Code `full` | 5 | **Passed** |
| Kiro, one turn with Modes | 1 | **Passed** |
| Codex probe, deprecated `@zed-industries/codex-acp` 0.16.0 | 1 | **Session opened; the turn failed** (`launch-failed`) |

For all three, the evidence shows that the process host launched the connector program, that the connector was a separate process under the Service, and that the agent tool started under the connector with its scratch folder inside the connector's session folder.

### Claude Code: five prompts

- **Nested guide:** the walkthrough was staged, bound and attached to the closing `READY` reply.
- **Deny:** the owner's denial selected `reject_once`, the exact Bash command failed natively and the folder was not created.
- **Cancel:** the delivery stopped on the first agent text, the native turn was cancelled and the process group was kept.
- **Allow:** the owner's approval selected `allow_once`, the Bash command completed and the folder appeared.
- **After cancel:** the next turn used the shared route on the same native session, with a safe Agent Ops binding.
- **Recover:** after a Service restart, a new process group loaded the same native session and recalled a random code that the second prompt did not contain.

### Kiro: one turn and Modes

- The session opened and answered one turn.
- Modes: Kiro reported 21 modes and listed the current one. The connector switched to another mode, confirmed the switch and switched back.
- Kiro's manifest declares no capabilities yet, so the owner-facing Modes route cannot reach Kiro. The harness called `capability/modes/*` on the bound connector directly.

### Codex: probe on the deprecated adapter

This run used `@zed-industries/codex-acp` 0.16.0, before the change to the replacement adapter (open point 2).

- The adapter started under the connector. `initialize` and `session/new` were both answered, and the adapter offered three authentication methods.
- The single prompt failed with the connector's `launch-failed` reason. The probe does not distinguish whether the adapter could not start the Codex agent inside the fence, or the deprecated adapter is incompatible with Codex CLI 0.172.0.

## Harness fixes found by the live runs

- **Parent process lookup.** `/bin/ps` is setuid on Darwin, and the write fence refuses to execute setuid programs, so the first Claude run failed before its first prompt. The harness now reads parent process IDs with `proc_pidinfo` from `libproc`.
- **Kiro write grants.** Kiro 3.8.2 also writes `~/.kiro/logs`, `~/.kiro/session-leases` and `~/.kiro/session-index`. Without them, `session/new` fails with an internal error. The fence grants these three folders. Kiro settings, steering, agents and hooks stay unwritable.

## Open points

1. **Starting a shipped manifest's agent on a real install (M4.19).** Program paths are now resolved at install time. Each manifest names every program its connector starts in `requires.binary` and `requires.programs` (Claude Code: `claude`, `claude-agent-acp` and `node`; Kiro: `kiro-cli`; Codex: `codex`, `codex-acp` and `node`). When the owner lists providers, the core looks for each name in its trusted tool folders (`~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin`) without running anything. It accepts a plain file in the folder, a native installer's link to a versioned path under the home folder, or a link from a `<prefix>/bin` folder into that prefix's npm global packages (`lib/node_modules`) or Homebrew formulae and casks (`Cellar`, `Caskroom`). It records the link's canonical target, never the link, and takes the first folder, in order, whose target passes every check. An explicit install can record paths through `registry.record_programs`; such a record stays pinned while it passes its checks, while a detected record always follows what detection finds now, so a link an installer moves to a newer version replaces it. At every connector start the core checks each record again: same file, absolute, canonical, a regular file the service user can execute, owned by the service user or root and writable by neither group nor others, in a folder owned by the service user or root that others cannot write. A group-writable folder, such as one owned by Homebrew's `admin` group, passes only when the service user is the group's only member other than root; otherwise the record is rejected with the fixed reason `folder-shared-group`. Every rejection has a fixed reason (`not-absolute`, `not-canonical`, `not-found`, `not-regular`, `not-executable`, `file-owner`, `file-writable`, `folder-owner`, `folder-writable`, `folder-shared-group`, `changed`, `undeclared`), which the service log and `record_programs` report without the path. The core sends the records that pass in `initialize.params.programs`. The connector starts only absolute or recorded paths and never searches `PATH`. An npm adapter is a `#!/usr/bin/env node` script, so the Claude Code and Codex manifests start it as `node {program:<adapter>}`: the connector runs the recorded `node` by its path with the recorded script, never through `/usr/bin/env`. A program that is missing or has moved is reported by name with `not-installed`. The core re-detects only when the owner lists providers, so after an update that replaces a file, sessions report `not-installed` until the owner next opens the provider list. The live harness records its programs this way and no longer overrides the launch. The provider listing reports each provider's setup state from these records: `ready` when every declared program is recorded, `needs-setup` with the missing program names when the agent tool is present but the adapter or interpreter is not, `not-found` when the agent tool is absent, and `later-version` when this version of MACP cannot run the provider. **Still open:** a standalone native adapter binary (for example a `codex-acp` release download) is not a script, so the shipped manifests' `node` launch does not fit it; nor does an npm-installed Claude Code CLI, which the version check starts directly. Node version managers that install outside the trusted folders are not detected.
2. **Codex turns (M4.20).** The Codex provider and the harness now use the replacement adapter, `@agentclientprotocol/codex-acp` 2.18.0, pinned exactly in the harness folder. The connector starts it as `node {program:codex-acp}` with `CODEX_PATH={program:codex}`, so the adapter runs the recorded Codex CLI rather than the copy bundled with its npm package. Before the adapter starts, the connector runs `codex --version` and requires Codex CLI 0.166.0 or newer, the adapter's own minimum. The manifest declares four levels, `read-only`, `workspace`, `auto` and `full-access`, mapped to codex-acp's `read-only`, `workspace-write`, `agent` and `agent-full-access` modes, and the probe opens its session at `read-only`. The probe evidence adds `promptError`, the JSON-RPC error number of the `session/prompt` reply, and `updateKinds`, the session-update kinds the adapter sent. The launcher's `--outside-fence` flag, for the Codex case only and off by default, runs the same probe without the write fence, so that Codex's own Seatbelt sandbox does not have to nest inside it. Reading the two runs together:
   - `turn-answered` inside the fence: Codex works on the replacement adapter. Keepalive, levels and cards still need a check in AgentCrowd.
   - `turn-failed` with `agent-refused` and a `promptError` inside the fence, `turn-answered` outside it: Codex's own process cannot run under the fence. This is a limit of the harness, not of the adapter.
   - `turn-failed` with `agent-refused` or `agent-exited` both inside and outside: an adapter or Codex CLI problem, named by `promptError`.
   - `turn-failed` with `stream-invalid`: the adapter sent an update kind the connector rejects. `updateKinds` names it, and the connector needs a change.
   - `open-failed` with `unsupported`: `session/new` did not confirm the `read-only` mode.
   - `open-failed` with `version-check-failed`, `update-needed` or `untested-version`: a Codex CLI or adapter version mismatch, found before any prompt.
   - `auth-needed`: sign in to Codex in its own CLI, then run the probe again.
   - `adapter-failed-to-start` or `adapter-stopped-before-initialize`: `node` or the adapter entry cannot run.

   To confirm in the live probe, with the manifest kept conservative until then:
   - the adapter answers `initialize` with protocol 1 and `agentInfo.version` 2.18.0, and `codex --version` matches the pattern under the connector's minimal environment;
   - `CODEX_PATH` makes the adapter run the supplied Codex CLI;
   - `session/new` accepts the `mode` config option `read-only` and reports it as current;
   - a v1 client without extensions receives only update kinds the connector knows;
   - the `READY` turn completes inside the fence, or the run outside it tells a fence problem from an adapter problem.

   The one-turn probe does not cover these, so they need a later live check: the shape of Codex's permission requests, which decides whether Codex declares `actions` (until then its cards stay `other`); `session/set_mode` level switches; `session/load` reload and Keepalive `away`; and whether `read-only` should declare `runsCommandsWithoutAsking: false`.
3. **Kiro capabilities.** The Kiro manifest should declare Modes, so the owner route reaches it without the harness.
4. **Files left in the home folder.** The Claude `full` case leaves a transcript bucket under `~/.claude/projects/`, including the recovery code. The Kiro and Codex cases leave sessions, logs and history in their own home folders.
5. **Adapter version ranges (M4.42).** A provider declares the tested range of its npm adapter twice, kept equal by a test: `requires.versions.<program>` for the provider listing, which reads the version from the adapter's `package.json` without running anything, and `connector.settings.agentVersion` for the connector, which checks `agentInfo.version` at `initialize`. A version below the range answers `update-needed`. A version above it is refused with `untested-version` rather than allowed with a warning, and the listing shows `needs-setup` with "Install a tested version" before any start. Claude Code stays at exactly 0.109.0. The adapter changelog for 0.110.0 to 0.120.0 declares no breaking change, but several changes touch behaviour MACP relies on: 0.114.0 sends MCP servers and settings over stdin when `CLAUDE_CODE_EXECUTABLE` is set and follows the permission mode Claude Code reports; 0.116.0 refuses a second writer of a held session; 0.117.1 reports a 403 as a refused request, not a sign-out; 0.119.0 requires Claude Code 2.1.327; 0.120.0 no longer restores bypass mode when a session is reopened, and refuses with -32012 when no Claude model is served. The next candidate is 0.119.2, together with a Claude Code minimum of 2.1.327, once the Claude live cases pass on it. Codex accepts exactly 2.18.0.
6. **Specific failure reasons.** The connector no longer reports `launch-failed` where the cause can be told apart: `not-installed` (a launch component is missing or unusable at its recorded path), `version-check-failed` (the CLI version command did not report a version), `update-needed` (older than the minimum), `untested-version` (newer than the tested maximum, or not a plain release), `agent-exited` (the adapter stopped during setup or a turn), `agent-refused` (the adapter answered with a JSON-RPC error that has no specific meaning; the detail gives the number) and `sign-in-needed`. `launch-failed` remains only for an operating-system failure to start a program whose cause cannot be told apart. The harness evidence records codes only: the session's reason on a failed `open`, the delivery's failure reason and, for Codex, `promptError` and `updateKinds`. It never records paths, prompt text or ids.
