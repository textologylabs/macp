# Managed-session probe · 30 November 2026

This probe tested whether a client can start an agent session in a folder, drive it turn by turn, hand it MCP tools, and receive its permission prompts. It used each installed tool's non-interactive interface on the signed-in accounts of one Mac. It runs steps C0–C7, X0–X4 and K0–K2 from §9 of the AgentCrowd managed-agents exploration. The code and run instructions are in [`tests/hosts/probes/managed/`](../../../tests/hosts/probes/managed/README.md).

Redaction: session and thread ids are cut to their first 8 characters. Codex thread ids are time-ordered UUIDv7, so their 8-character prefixes are not unique and this record refers to Codex threads by step. Home paths are shown as `~`, and disposable workspaces as `<ws>`. No account names, e-mail addresses, organisation names or tokens are recorded. Raw streams and JSON-RPC transcripts were kept in private scratch space.

## Environment

| Item | Value |
| --- | --- |
| Host | macOS 27.2.1, Apple silicon (arm64), Python 3.13.5 |
| Claude Code | 2.1.263 for C0–C6. The tool updated itself to 2.1.332 during the probe, at 22:07:28 local time. The background session in C7, the refusal in C7b and the settings-isolation follow-up ran on 2.1.332 |
| Codex CLI | 0.172.0, with the local app-server daemon 0.172.0 already running |
| Kiro CLI | 3.7.1, V3 engine. The V2 engine was not run |
| Models | Claude `haiku`. On 2.1.263 it was reported as `claude-haiku-4-5-20251001`; on 2.1.332 the same alias was reported as `claude-haiku-5-5`. Codex `gpt-6-luna` at low effort. Kiro `qwen3-coder-next` (rate multiplier 0.05, the lowest listed) |
| Logins | Claude: subscription login (`authMethod: claude.ai`, `apiKeySource: none` on every run). Codex: "Logged in using ChatGPT", `account/read` type `chatgpt`. Kiro: "Logged in with GitHub". No API key was used |
| Workspaces | One fresh git repository with one file per tool. Claude and Kiro used a private scratch folder. Codex used the scratch folder for X1, X2 and X4, and a short `$TMPDIR` folder for the third X3 attempt |

The probe MCP server (`probe_mcp.py`) exposes `ping` and `permit` and logs every call. Its `permit` result follows Claude Code's documented shape (code.claude.com/docs/en/errors, "Permission prompt tool returned an invalid result"). The result is one text block, `{"behavior":"allow"}` or `{"behavior":"deny","message":…}`, with no `structuredContent`. From v2.1.207 onward an allow needs no `updatedInput`.

## Capability table

| Capability | Claude Code | Codex | Kiro (V3 ACP) |
| --- | --- | --- | --- |
| Start a new session in a folder | **Proven** (C1: `-p --session-id` used the given id). `--bg` also starts one, under its own id (C7) | **Proven** (X1 `exec`, X3 app-server `thread/start`) | **Proven** (K1 `session/new`) |
| Resume across turns and processes | **Proven** (C2, C3: same id across five processes) | **Proven** (X2 `exec resume`: same thread id, context kept) | **Proven** (K2 `session/load` in a new process: history replayed, context kept) |
| Structured output | **Proven** (stream-json: `system/init`, assistant and tool events, `result` with cost and `permission_denials`). The `result` text holds only the last assistant text block | **Proven** (`exec --json` events with usage; app-server item and turn notifications with token usage) | **Proven** (`session/update` events, `stopReason`, credits per turn in `session_info_update`) |
| MCP server for one session | **Proven** (`--mcp-config … --strict-mcp-config`: init lists `probe` as `connected`) | **Proven with a condition** (`-c mcp_servers.probe.*`). In `exec` the call failed until `default_tools_approval_mode="approve"` was set for the server (X1) | **Proven** (`mcpServers` on `session/new` and again on `session/load`) |
| Permission prompt routed to an MCP tool or the client | **Proven**, allow and deny (C3, `--permission-prompt-tool mcp__probe__permit`) | **Proven for app-server** (X3: `item/commandExecution/requestApproval`, client accepted, file written). `exec` has no route | **Proven**, allow and reject (K1, K2: `session/request_permission`) |
| Fork | Not tested | Not tested | Not tested. V3 advertises `sessionCapabilities.fork`, which the exploration listed as "none found" |
| List sessions | **Partial.** `claude agents --json --all` lists interactive and background sessions. The `-p` session never appeared (C6, C6b) | **Proven** (app-server `thread/list` filtered by `cwd`) | **Proven** (ACP `session/list`; `kiro-cli chat --list-sessions`) |
| Nudge (a turn started in an idle session from outside) | **Failed in this run.** `claude --resume <id> --bg` refused because the folder was not trusted (C7b). Untested in a trusted folder | **Proven for an idle thread** (X4: `codex queue --resume` ran a turn through the daemon). Untested with the terminal UI open | Not tested (no nudge step in §9) |
| Session isolated from the person's own configuration, on their login | **Proven** with `--setting-sources=project,local` (follow-up I1, I2): no user hooks, steering, plugins or persona; subscription login kept. An auto-memory index and the account e-mail reminder remain | **Partial.** `exec --ignore-user-config --disable hooks` dropped user MCP servers, but the reply suggests user instructions still loaded. App-server took the user config (a writable root from it) | **Proven** with a disposable `KIRO_HOME`: login kept, no user MCP servers |
| Hand-off to the tool's own window (C4, C5, K3, the interactive half of X4) | Not tested: needs a person | Not tested: needs a person | Not tested: needs a person |

## Claude Code

Every paid run passed `--model haiku --max-budget-usd 0.05 --output-format stream-json --verbose --include-hook-events --mcp-config <cfg> --strict-mcp-config`. It ran without `--bare`, so user settings, hooks and instruction files were loaded. The runner removed the `CLAUDE*` variables of the outer Claude Code session that launched it.

| Step | Command (redacted) | Outcome | Observed against §9 | Time | Cost reported |
| --- | --- | --- | --- | --- | --- |
| C0 | `claude auth status` | Pass | Logged in, `authMethod: claude.ai`, first-party provider | 1.3 s | Free |
| C6 | `claude agents --json --all` | Pass | Six existing interactive sessions, none in the probe folder | 0.9 s | Free |
| C1 | `claude -p 'Reply READY, then call mcp__probe__ping with {"n":1}.' --session-id de61ce75… --allowedTools mcp__probe__ping` | Pass | Init: `probe` connected and session id equal to U. The ping reached the server (`{"n":1}`) with no prompt. Result `success`, 3 model calls: `ToolSearch` loaded the deferred MCP tool first. The first assistant text was `READY`. The `result` field held only the last block: "Probe initialized successfully. Standing by for instructions," followed by the persona name from the user-level instruction file. Hooks: two SessionStart, one Stop, all exit 0. The run was not held open | 5.6 s (4.8 s API) | USD 0.0311 |
| C2 | `claude -p 'Which word did you reply with?' --resume de61ce75…` | Pass, with a caveat | Same session id, context kept. The answer was "\"Probe\" — the first word of my response": it took its last message as "the reply", not `READY` | 6.2 s | USD 0.0045 |
| C3 deny, first attempt | `claude -p 'Create probe.txt containing hi.' --resume de61ce75… --permission-prompt-tool mcp__probe__permit` (`PROBE_PERMIT=deny`) | **Fail** (exit 1) | `error_max_budget_usd`, `terminal_reason: budget_exhausted`. The model emitted the `Write` call, but the run stopped before the permission tool was consulted (no `permit` call). Cause: adding `--permission-prompt-tool` changed the prompt prefix, the cache missed, and the first call wrote 26,630 cache tokens at the one-hour rate. `usage` read zero; `modelUsage` carried the real figure | 4.1 s | USD 0.0548 |
| C3 allow | Same command, `PROBE_PERMIT=allow` | Pass | `permit` received `{"tool_name":"Write","input":{"file_path":"<ws>/probe.txt","content":"hi"},"tool_use_id":…}`. It answered `{"behavior":"allow"}` and the file was written with `hi` | 6.1 s | USD 0.0232 |
| C3 deny, retry | Same as the first deny, after `probe.txt` was removed | Pass | `permit` received the same shape and answered deny. The result's `permission_denials` listed `Write` with its `tool_use_id` and input. No file. The reply quoted the deny message | 5.7 s | USD 0.0085 |
| C7 | `claude --bg 'Reply READY, then call mcp__probe__ping with {"n":7}.' --model haiku --mcp-config <cfg> --strict-mcp-config --allowedTools mcp__probe__ping` | Pass | Printed `backgrounded · 0da4cc13` and returned. It warned that `--bg` manages the session id and ignores `--session-id`, then printed "Starting background service…": a Claude daemon process started and is still running. The untrusted folder was accepted. The session replied READY, the probe server logged `ping {"n":7}`, and the Stop hook ran. `claude agents` shows it as `background`, `idle`, `done`. `claude logs` returns terminal frames (ANSI), not structured events. No cost is reported | 1.2 s to return | Not reported |
| C7b | `claude --resume 0da4cc13… --bg 'Reply AGAIN.' --model haiku --mcp-config <cfg>` | **Fail** (exit 1) | "Workspace not trusted. Run `claude` in <ws> once and accept the trust prompt, then retry." No turn ran. Trusting the folder changes the user's Claude configuration, so it was left to the owner | 1.6 s | None |
| C6b | `claude agents --json --all` | Pass | Lists the C7 background session. The `-p` session de61ce75 is absent | 0.3 s | Free |
| C4, C5 | By hand | Not run | Left for the owner (below) | | |

Reported Claude total: USD 0.1221 across five `-p` runs, plus one background turn with no cost reported. The figures are the tool's list-price estimates (`costBasis: list`); the runs used the subscription login.

## Codex

| Step | Command (redacted) | Outcome | Observed against §9 | Time | Usage reported |
| --- | --- | --- | --- | --- | --- |
| X0 | `codex login status` | Pass | "Logged in using ChatGPT" | 0.2 s | Free |
| X1, first attempt | `codex -s read-only exec -C <ws> --ignore-user-config --ignore-rules --disable hooks --skip-git-repo-check --json -m gpt-6-luna -c model_reasoning_effort="low" -c mcp_servers.probe.{command,args,env}=… 'Reply READY, then call the probe ping tool.'` | **Fail** on the MCP call | `thread.started` gave the id. READY came back. The `mcp_tool_call` to `probe/ping` failed: "MCP tool call requires approval, but approval policy is never". The server received no call | 7.5 s | 57,495 input (44,928 cached), 108 output tokens |
| X1, retry | Same, plus `-c mcp_servers.probe.default_tools_approval_mode="approve"` (key from the Codex MCP documentation) | Pass | Ping completed and the server logged `ping {}`. Reply: "READY — probe ping returned `pong 0`." The first message said it was "checking the shared session instructions". That points to a user-level instruction file still in context despite `--ignore-user-config`, which is inferred and not confirmed | 7.9 s | 57,498 input (56,704 cached), 104 output |
| X2 | `codex -s read-only exec resume <same flags> <X1 thread> 'Which word did you reply with?'` | Pass | `thread.started` repeated the same id. Answer: `READY` | 3.0 s | 76,784 input (75,776 cached), 109 output |
| X3, first attempt | `codex app-server --disable hooks -c mcp_servers.<each user server>.enabled=false` (7 overrides) → `initialize` → `account/read` → `thread/start {cwd, model, sandbox:"read-only", approvalPolicy:"on-request"}` → `turn/start "Create probe.txt containing hi."` | **Fail** (no approval request) | `account/read`: type `chatgpt`, `requiresOpenaiAuth: true`. The turn completed with no approval request. Reply: "I couldn't create probe.txt because this workspace is read-only." | 8.4 s total, turn 6.2 s | 44,904 tokens |
| X3, second attempt | Same, with `sandbox:"workspace-write"` and `approvalPolicy:"untrusted"` | **Fail** (command) | An `item/commandExecution/requestApproval` request arrived and the client accepted it. The command failed: "Failed to create unified exec process: No such file or directory". The model had retyped the long workspace path and changed its UUID-like segment. The probe's acceptance rule then compared only the last path segment; it now requires the exact folder | 8.4 s | 42,731 tokens |
| X3, third attempt | Same, in a short `$TMPDIR` workspace | Pass | The approval request named `/bin/zsh -lc "printf 'hi\n' > probe.txt"` with `cwd` equal to the workspace. The client sent `accept`, then `serverRequest/resolved` followed. The file was written with `hi`. `thread/list` with `cwd` returned the thread. `thread/start` reported a writable root that comes from the user's own Codex configuration, so user configuration applies to app-server | 7.0 s, turn 4.8 s | 44,242 tokens |
| X4, idle half | `codex queue --thread <X1 thread> --message 'Reply QUEUED.' --resume -C <ws>` | Pass | Returned "Queued message … for thread …" in 0.4 s. The already-running local daemon ran the turn about one second later: the thread's record shows the user message at 22:12:24.120Z, the reply `QUEUED` at 22:12:25.109Z, and `task_complete`. The turn kept the thread's settings (`gpt-6-luna`, low, approval `never`, read-only) | 0.4 s, plus about 1 s on the daemon | 34,049 input, 7 output |
| X4, open-window half | By hand | Not run | Left for the owner (below) | | |

Codex reports tokens, not money. The weekly usage window read the same whole percentage before and after X3. `account/read` exposes account e-mail and workspace fields; the probe redacts them before anything is written.

## Kiro

Each step ran `kiro-cli acp --agent-engine v3` with a disposable `KIRO_HOME` (`settings/cli.json` `{}`, `settings/mcp.json` empty), with `KIRO_DISABLE_TELEMETRY=1` and `KIRO_NO_AUTO_UPDATE=1`. The client declared no file-system or terminal capability.

| Step | Request sequence | Outcome | Observed against §9 | Time | Credits reported |
| --- | --- | --- | --- | --- | --- |
| K0 | `kiro-cli whoami` (with the disposable `KIRO_HOME`) | Pass | "Logged in with GitHub": the login does not depend on `KIRO_HOME` | 0.6 s | Free |
| K1 | `initialize` → `session/new {cwd, mcpServers:[probe], _meta.kiro.modelId}` → `session/prompt "Reply READY, call the probe ping tool, then create probe.txt containing hi."` | Pass, with a finding | Protocol version 1. The agent advertises `loadSession`, image input, `sessionCapabilities` list, close, delete and fork, and a long `_kiro/*` extension list. Session id `sess_7b9167c3`. The model `qwen3-coder-next` was confirmed in `configOptions` (mode `vibe`, autopilot `on`). The first tool call failed and was followed by a "Tool Load": MCP tools are loaded on demand. `@probe/ping` raised `session/request_permission`; the client allowed it and the server logged `ping {"n":1}`. `Write File` raised a second request. Its `toolCall` carried only id, status and the title "Write File". The path was in the preceding `tool_call` update and in `_meta.kiro.consent` (`capability: fs_write`, `resource: probe.txt`). The probe's rule read only `toolCall`, so it rejected the request, and the tool ended `failed`: "The user rejected this tool call." **The model still replied "Created `probe.txt` with content \"hi\"".** No file was written. `stopReason: end_turn` | 7.3 s (prompt 5.3 s) | 0.0561 |
| K2 | New process: `initialize` → `session/load {sessionId, cwd, mcpServers}` → `session/prompt "Which word did you reply with? Then create probe.txt containing hi."` | Pass | The load replayed history before the prompt: 38 notifications, 24 of them `session/update` marked `_meta.kiro.replay: true`. The model setting persisted. Answer: `READY`. The rule, corrected to read `_meta.kiro.consent`, allowed `Write File` and the file was written with `hi`. The prompt differs from §9: it adds the write so the allow case needed no extra turn | 7.3 s (prompt 5.1 s) | 0.0234 (session total 0.0795) |
| Klist | `initialize` → `session/list {cwd}`; and `kiro-cli chat --list-sessions --format json` | Pass | Both listed the session with its generated title, `source: v3`, status `idle`. It is stored under the disposable `KIRO_HOME` and not under `~/.kiro` | Under 2 s | Free |
| K1, K2 on V2 | Not run | Skipped | Kept within the turn ceiling | | |
| K3 | By hand | Not run | Left for the owner (below) | | |

## User hook findings (Claude Code)

The Mac has a user-level `SessionStart` hook (`macp-session.py start` and a steering loader) and a `Stop` hook (`macp-session.py stop`). Neither was edited or disabled.

- **They fired on every non-bare `-p` run.** With `--include-hook-events` each stream showed two `SessionStart:startup` hooks and one `Stop` hook, all exit 0 with outcome `success`. The background session in C7 also ran its Stop hook ("running stop hook").
- **No MACP registration was added.** `macp sessions --json` was the same before and after every run (9 sessions). The hook wrote no state file for the probe sessions. Its `register` call returned nothing, and the hook hides errors by design, so the cause is undetermined.
- **No delay and no held-open run.** The Stop hook printed nothing and did not block; each run ended in 4–6 s.
- **It did change the output.** The steering loader injected about 14.7 KB of user steering, about 11,400 tokens written to cache in C1, and the reply used the persona from the user-level instruction file. A managed session therefore inherits the person's instructions and hooks unless the adapter isolates settings.
- **Isolation was tested in a follow-up.** `--setting-sources=project,local` stopped the hooks, the steering and the persona while keeping the subscription login. See [Settings isolation follow-up](#settings-isolation-follow-up-claude-code-21332).

## Other surprises

1. Claude Code updated itself from 2.1.263 to 2.1.332 in the middle of the probe. A capability proven on one build had already moved by the next step.
2. Claude's `result` field holds only the last assistant text block. An adapter that relays "the reply" must gather all assistant text from the stream.
3. A budget cap of USD 0.05 is too low for the first run that changes the tool set: the cache-write cost alone exceeded it (C3, first attempt).
4. Both Claude Code and Kiro load MCP tools on demand, which costs an extra model call before the first MCP tool call (`ToolSearch`, "Tool Load").
5. Codex `exec` cannot call an MCP tool unless the server has an approval mode. With approval `never` the call fails, and the model reports the failure in plain text.
6. Codex app-server has no `--ignore-user-config`. `-c mcp_servers={}` merges rather than replaces, and a plugin-supplied server rejects an `enabled=false` override, so user MCP servers have to be switched off one at a time.
7. A long workspace path with a UUID-like segment led the Codex model to mistype it in a command's working directory.
8. Kiro's model claimed success for a write the client had rejected. An adapter must take tool status from the events, never from the model's text.

## Settings isolation follow-up (Claude Code 2.1.332)

Two more turns tested whether a `-p` session can be kept clear of the person's hooks, steering and instruction files without `--bare`, which drops the subscription login. They used the same disposable folder, `--model haiku`, `--max-budget-usd 0.15` (enough for a cold cache), the probe MCP configuration and `--include-hook-events`. They ran in a separate results directory, so the session was new.

**Help on 2.1.332 compared with 2.1.263.** Diffed against the 2.1.263 binary still installed, with no turn spent. `-p`, `--session-id`, `--permission-prompt-tool`, `--permission-prompts`, `--mcp-config`, `--strict-mcp-config` and `--setting-sources` read word for word the same. `--setting-sources` still reads "Comma-separated list of setting sources to load (user, project, local)." Four descriptions changed:
- `--bare` now says the skipped hooks are "those defined in settings and by installed plugins", and that built-in features and the hooks of an organisation's managed plugins are unaffected. It still says OAuth and the keychain are never read.
- `--safe-mode` now says managed-plugin hooks still apply.
- `--restricted` adds that it starts no plugin language servers.
- `--settings` was reworded.

One flag was added, `--desktop`. The help says nothing about `--bare` becoming the default for `-p`.

| Step | Command (redacted) | Outcome | Observed | Time | Cost reported |
| --- | --- | --- | --- | --- | --- |
| I1 | `claude -p 'Reply READY, then call mcp__probe__ping with {"n":1}.' --session-id <new> --model haiku --max-budget-usd 0.15 --output-format stream-json --verbose --include-hook-events --mcp-config <cfg> --strict-mcp-config --allowedTools mcp__probe__ping --setting-sources=project,local` | Pass | **No hook events at all**, against two SessionStart and one Stop per run before. **Login unchanged:** `apiKeySource: none`, no key needed, the subscription login served the run. **MCP still worked:** `probe` connected (`source: dynamic`), `ToolSearch` then the ping, which the server logged as `{"n":1}` with no prompt. **No persona:** texts `READY` and "The ping returned `pong 1`." The init event lost the user plugin, its agents and the personal skills and slash commands; only built-in plugins remained. Tokens: 6,997 written to cache and 48,953 read over 3 model calls, against 11,364 and 62,626 in C1 (about 6,000 fewer per call). No MACP registration was added | 3.4 s | USD 0.0020 |
| I2 | `claude -p '<question below>' --resume <same> --model haiku --max-budget-usd 0.15 … --setting-sources=project,local` | Pass | Same session id, no hook events, login unchanged. The prompt asked for the first word of the previous reply and whether a user-level CLAUDE.md giving a persona was in its instructions. Answer: **READY**, and **no**. The model said its context held the system prompt, an auto-memory index, environment details and a system reminder with the account e-mail address. That is the model's own report; the address is not in the output | 2.1 s | USD 0.0023 |

No third attempt was needed: the hooks did not fire under `--setting-sources=project,local`, so `--safe-mode`, `--restricted` and `--bare` were not run.

Findings:
1. **`--setting-sources=project,local` isolates the person's configuration** and keeps the subscription login. The user hooks did not fire, the hook-injected steering and the user plugins, agents and skills were absent, and the user-level CLAUDE.md persona did not load (model report, consistent with the reply text and the smaller cache). Excluding the user source also drops the user's permission allow rules.
2. **Some person-specific context remains.** The model reported an auto-memory index (the per-project memory folder) and the account e-mail address in a system reminder. `--bare` is documented to skip auto-memory but also drops the subscription login; the e-mail reminder under `--bare` was not tested.
3. **The `haiku` alias moved with the update**, from `claude-haiku-4-5-20251001` to `claude-haiku-5-5`. An adapter should record the model the init event reports, not the alias it passed.
4. **Cost was lower**: USD 0.0020 and 0.0023 for the two turns, against 0.0311 and 0.0045 for C1 and C2 with the user configuration loaded. The model also changed, so not all of the saving is due to isolation.

## Totals

- Model turns: 17 (Claude 8, Codex 7, Kiro 2), of which 4 were retries after a failure. Two of the Claude turns are the settings-isolation follow-up.
- Claude: USD 0.1264 reported across seven runs (0.1221 in the main probe, 0.0043 in the follow-up), plus one background turn with no cost reported, all on the subscription login.
- Codex: 357,347 input tokens (mostly cached) and 684 output tokens across seven turns, on the ChatGPT login. No money figure is reported.
- Kiro: 0.0795 credits across two turns.
- No subprocess timed out or hung.

## Left for a person at a terminal

These steps need an interactive terminal. The sessions they use still exist: Claude session de61ce75 and background session 0da4cc13, the Codex X1 thread, and Kiro session sess_7b9167c3. The full ids and folders were handed to the owner privately.

1. **C4.** In the Claude workspace, run `claude --resume <U>`. Check that the C1–C3 history is shown. If a trust prompt appears, accepting it trusts that folder in the user's Claude configuration. Note whether it appears.
2. **C5.** With C4's window still open, run `claude -p "Say hi." --resume <U> --output-format json --model haiku --max-budget-usd 0.05` from a second terminal in the same folder. Record whether it is refused or accepted, and the exact message.
3. **C6 during C4.** Run `claude agents --json`. Check whether C4's interactive session is listed with id U.
4. **C7b, after trust.** Run `claude --resume <bg id> --bg "Reply AGAIN."`. Check whether it continues the same id or announces a copy. Then run `claude attach <short id>` and look for `AGAIN`.
5. **X4, open-window half.** In the Codex workspace, run `codex resume <X1 thread>`. With it open, run `codex queue --thread <X1 thread> --message "Reply QUEUED2." --resume` from a second terminal. Check whether the open terminal UI shows and runs the message, or whether the daemon runs it elsewhere.
6. **K3.** In the Kiro workspace, run `KIRO_HOME=<probe kiro home> kiro-cli chat --resume-id sess_<id>`. Check that the K1–K2 history opens in Kiro's own window. Without that `KIRO_HOME` the session is not found.

## Reproduce

See the [probe README](../../../tests/hosts/probes/managed/README.md). The offline gate is `python -m pytest tests/hosts/probes/managed`.
