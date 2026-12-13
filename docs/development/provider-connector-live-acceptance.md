# Provider and connector architecture: live acceptance

This note records spec task 8 of `.kiro/specs/provider-connector-architecture/` (requirements 6.4 and 12.3). Each live case ran the real managed Service and session manager, the process host and the generic ACP connector as its own program, against an installed agent tool and an existing login. The harness and its commands are in [tests/hosts/acp_live/README.md](../../tests/hosts/acp_live/README.md).

## Environment

| Item | Version |
| --- | --- |
| macOS | 27.2.1, arm64 |
| Node | 22.17.0 |
| Claude Code | 2.1.334, through `@agentclientprotocol/claude-agent-acp` 0.109.0 |
| Kiro CLI | 3.8.2 (`kiro-cli acp`) |
| Codex CLI | 0.172.0, through `@zed-industries/codex-acp` 0.16.0 |

Every case ran inside the harness's Darwin write fence. The macOS process isolation interface is still the logging stub (requirement 11.5 is open).

## Results

| Case | Prompts | Result |
| --- | ---: | --- |
| Claude Code `full` | 5 | **Passed** |
| Kiro, one turn with Modes | 1 | **Passed** |
| Codex probe | 1 | **Session opened; the turn failed** (`launch-failed`) |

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

### Codex: probe

- The adapter started under the connector. `initialize` and `session/new` were both answered, and the adapter offered three authentication methods.
- The single prompt failed with the connector's `launch-failed` reason. The probe does not distinguish whether the adapter could not start the Codex agent inside the fence, or the deprecated adapter is incompatible with Codex CLI 0.172.0.

## Harness fixes found by the live runs

- **Parent process lookup.** `/bin/ps` is setuid on Darwin, and the write fence refuses to execute setuid programs, so the first Claude run failed before its first prompt. The harness now reads parent process IDs with `proc_pidinfo` from `libproc`.
- **Kiro write grants.** Kiro 3.8.2 also writes `~/.kiro/logs`, `~/.kiro/session-leases` and `~/.kiro/session-index`. Without them, `session/new` fails with an internal error. The fence grants these three folders. Kiro settings, steering, agents and hooks stay unwritable.

## Open points

1. **Starting a shipped manifest's agent on a real install (M4.19, partly resolved).** Program paths are now resolved at install time. Each manifest names every program its connector starts in `requires.binary` and `requires.programs` (Claude Code: `claude` and `claude-agent-acp`; Kiro: `kiro-cli`; Codex: `codex` and `codex-acp`). When the owner lists providers, the core looks for each name in its trusted tool folders (`~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin`) without running anything. It takes the first folder, in order, whose program passes every check, and records the canonical path and file identity. An explicit install can record paths through `registry.record_programs`; such a record stays pinned while it passes its checks, while a detected record always follows what detection finds now, so a link an installer moves to a newer version replaces it. At every connector start the core checks each record again: same file, absolute, canonical, executable, owned by the service user or root, writable by neither group nor others, in a folder owned by the service user or root that is writable by neither group nor others. It sends the records that pass in `initialize.params.programs`. The connector starts only absolute or recorded paths and never searches `PATH`. A program that is missing or has moved is reported by name with `not-installed`. The core re-detects only when the owner lists providers, so after an update that replaces a file, sessions report `not-installed` until the owner next opens the provider list. Homebrew's `bin` folder is usually writable by the `admin` group, so nothing in it passes the folder check. The live harness records its tap wrappers this way and no longer overrides the launch. Kiro's native install, a plain file or a link to a versioned file under the home folder, is covered. **Still open:** detection does not accept npm global links (`<prefix>/bin/<name> -> ../lib/node_modules/...`) or Homebrew formula links. A `#!/usr/bin/env node` adapter also cannot find `node` on the connector's fixed `PATH`. The Claude Code and Codex adapters therefore start on a real install only when the adapter is a standalone executable in a trusted folder. Widening the link rules or recording interpreters needs a further owner decision.
2. **Codex turns.** `@zed-industries/codex-acp` is deprecated in favour of `@agentclientprotocol/codex-acp`. A probe of the replacement, with the connector's failure detail kept in the evidence, should tell the two possible causes apart.
3. **Kiro capabilities.** The Kiro manifest should declare Modes, so the owner route reaches it without the harness.
4. **Files left in the home folder.** The Claude `full` case leaves a transcript bucket under `~/.claude/projects/`, including the recovery code. The Kiro and Codex cases leave sessions, logs and history in their own home folders.
