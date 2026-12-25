# ACP live tests
These tests run real agents through the production session path: the managed Service and session manager, the provider registry, the process host, and the generic ACP connector as its own program (`python -m macp_connector_acp`). The connector starts the agent. They require Darwin and an existing login in each agent tool. The launcher uses the existing accounts. It does not sign in, install dependencies or accept an API key as a substitute for a subscription: the launcher and the process host pass only an allowlisted environment, so no API key variable reaches the connector or the agent.

| Provider | Cases | Requires |
| --- | --- | --- |
| Claude Code | `full`, `guide`, `deny`, `cancel`, `allow`, `recover`, `timeout` | Node 22, Claude Code newer than 2.1.323 signed in to a paid Claude subscription, and the pinned `@agentclientprotocol/claude-agent-acp` adapter installed here. |
| Kiro | `kiro` | `kiro-cli` with the `acp` command, signed in. |
| Codex | `codex` | Node 22, Codex CLI 0.166.0 or newer signed in, and the pinned `@agentclientprotocol/codex-acp` adapter installed here. |

Collection does not start an agent or require an installation. The ordinary suite skips every live test.
```sh
uv run --extra dev pytest -q -m live --collect-only tests/hosts/acp_live
```
Install both adapters and their locked dependencies from the worktree before an authorized live run. This writes the installation and npm cache under `tests/hosts/acp_live/`.
```sh
npm ci --prefix tests/hosts/acp_live --ignore-scripts --no-audit --no-fund --cache tests/hosts/acp_live/.npm-cache
```
## Running a case
Run each case through `run.py` so its process tree inherits the Darwin write fence. Supply absolute executable paths from your installation. Each case takes exactly the tools its provider needs.
```sh
python3 tests/hosts/acp_live/run.py full --budget 5 --node /absolute/node --claude /absolute/claude
python3 tests/hosts/acp_live/run.py kiro --budget 1 --kiro /absolute/kiro-cli
python3 tests/hosts/acp_live/run.py codex --budget 1 --node /absolute/node --codex /absolute/codex
python3 tests/hosts/acp_live/run.py codex --budget 1 --node /absolute/node --codex /absolute/codex --outside-fence
```
The other Claude cases take the same `--node` and `--claude` arguments as `full`, for example `run.py deny --budget 1 --no-persist`. The budget is the required maximum for a case. A failed step stops the case and can leave some of that budget unused.

`--outside-fence` applies to the Codex case only and is off by default. It runs the case without `sandbox-exec`, so Codex's own Seatbelt sandbox does not have to nest inside the write fence. Nothing then bounds the run's writes: the harness, the MACP service, the node adapter and the Codex process all run with the owner's full write access, not only to the folders listed below. Codex's read-only sandbox applies only to the commands Codex itself runs. The run folder layout is still checked. Use it only to tell a fence problem from an adapter problem, after the same probe inside the fence.

| Case | Budget | Checks |
| --- | ---: | --- |
| `full` | 5 | Stages a nested walkthrough and replies `READY`, denies one Bash mkdir, interrupts after the first text chunk, allows a new mkdir and validates the post-cancel route, then restarts the Service and recalls a random code. |
| `guide` | 1 | Private Agent Ops stages the nested walkthrough and attaches it to the single closing reply. |
| `deny` | 1 | Owner denial selects the native once option, the matched Bash tool fails and the directory stays absent. |
| `cancel` | 1 | Stops on the first agent text and settles the delivery without a reply. |
| `allow` | 1 | Owner approval selects the native once option, the matched Bash tool completes and the directory appears. |
| `recover` | 2 | Seeds a fresh session with a random code, then restarts and requests only the code without putting it in the second prompt. |
| `timeout` | 1 | Runs the 155-second atomic-file soak with Node’s test runner and observes native refusal, timeout, backgrounding or completion under the Bash defaults. This case is independently selected and omitted by `full`. |
| `kiro` | 1 | Opens a Kiro session, runs one turn that must answer `READY`, then checks Modes: lists the modes the connector reports, switches to another listed mode, confirms it is current and switches back. If Kiro reports no modes, the evidence records Modes as not available and the case still passes. |
| `codex` | 1 | Probes the Codex adapter. If the session opens, it runs one `READY` turn. Otherwise it records how far the adapter got. The outcome is the result: the case fails only when the harness itself fails. |

Individual nonrecovery Claude runs are ephemeral with `--no-persist`. The full and recovery cases require persistence, and `--no-persist` is rejected for those cases and for Kiro and Codex. The recovery check requires an actual `session/load` on a new process group and the same native session ID. The tap refuses any prompt that contains the recovery code, so the recovery prompt is checked before it reaches Claude.

The post-cancel check accepts three routes. `shared` keeps the agent process and its Agent Ops binding. `reaped` replaces the agent after the core reaped the session and issued a new binding. `reconnected` replaces the agent from inside the connector, which reloads the native session with the binding it last received (the known gap in `connectors/acp/README.md`).

## How a case launches
Each case builds a provider package in its run folder from the repository manifest (`providers/claude-code`, `providers/kiro` or `providers/codex`) and serves it through `SessionConfig(connectors={"acp": ...}, providers=(package,))`, the composition the process host uses in production. The registry reads that package, and the process host starts the connector program, keyed `connector:<provider id>:acp`, with the minimal environment.

The package holds the repository manifest unchanged; only a Claude run that keeps no session on disk (every case but `full` and `recover`, and those with `--no-persist`) turns off `persistSession` in its session options. The manifests name their programs by bare name (`claude-agent-acp`, `node` and `claude`, `kiro-cli`, `codex-acp`, `node` and `codex`), and the connector starts only the paths the core recorded for them, never a `PATH` search. Before the first session start the harness records them through `registry.record_programs`, as an install would, with the same checks: an absolute, canonical, executable file that only its owner can write. The program the connector starts is a private wrapper in the run folder's `bin/` that runs the supplied installation through the tap. For Claude and Codex that is the recorded `node`, and the harness-local adapter entry is recorded as it is, so the connector starts `node <entry>` exactly as on a real install; the entry must be executable, as npm leaves it. For Kiro the wrapper is the recorded `kiro-cli`. The manifest's remaining arguments follow it, so Kiro still runs `kiro-cli acp`. For Claude, the supplied `claude` CLI is recorded as it is, so the manifest's version check and `CLAUDE_CODE_EXECUTABLE` use it directly. For Codex, the supplied `codex` CLI is recorded the same way, for the version check and `CODEX_PATH`, and the probe opens its session at the `read-only` level.

The wrapper starts `acp_tap.py` in front of the agent. The tap forwards every line unchanged after recording it, counts prompts against the case budget across every agent process of the run, and refuses a prompt over budget or one that carries a forbidden value. The agent stays in the tap's process group, so the connector reaps both together.

## Files written during a run
Each case gets a private `.live-<random>/` directory at the worktree root. The launcher removes it when pytest exits.

| Folder | Contents |
| --- | --- |
| `store/` | The real Service's database, lock and Unix socket. |
| `providers/` | The provider package with the repository manifest. |
| `bin/` | The recorded wrappers that start the supplied adapter or agent through the tap. |
| `scratch/` | The process host's watchdog locks and the connector program's scratch. The connector keeps `macp-acp-sessions/` there with one private folder per session, which is the agent's `TMPDIR`. |
| `tap/` | `frames.jsonl` with the recorded frames, the prompt counter and, for the recovery checks, the SHA-256 digest of the recovery code. |
| `cache/` | The pytest cache. |

The tap records methods, ids, permission requests, tool updates, stop reasons and error codes. It omits prompt text, agent message text, MCP server descriptors (which carry the Agent Ops credential) and account replies.

| Case | Writes beneath `.live-<random>/project/` |
| --- | --- |
| `full` | `sample.txt` for the nested guide and `probe-shell-dir/` after the allow decision. The deny and cancel turns expect no project writes. |
| `guide` | `sample.txt` for the nested guide. |
| `deny`, `cancel`, `recover`, `kiro`, `codex` | No expected project files. |
| `allow` | `probe-shell-dir/`, created by the approved Bash command. |
| `timeout` | Copies `atomic-file-soak.test.cjs` into the project. If the tool runs, it creates `atomic-file-soak/`, repeatedly writes `snapshot.next` and renames it to `snapshot.json`, and reads snapshots concurrently to verify their hashes and monotonic revisions. It creates `atomic-file-soak/complete` only after 155 seconds of successful checks and a consistent final read. |

### Writes under the home folder
The fence grants each agent tool only its own state folders, and every write elsewhere fails. What a tool writes inside its grant is its own behaviour.

| Provider | Granted | Expected writes |
| --- | --- | --- |
| Claude Code, `full` and `recover` | A new transcript bucket under `~/.claude/projects/` | A native transcript at `~/.claude/projects/<encoded-project-path>/<native-session-uuid>.jsonl`. The fresh bucket encodes the absolute `.live-<random>/project` path by replacing non-alphanumeric characters with hyphens. The transcript contains the recovery prompt and code and remains after the run directory is removed. |
| Claude Code, other cases | Nothing | None. |
| Kiro | `~/.kiro/sessions/` and `~/Library/Application Support/kiro-cli/` | The saved session under `~/.kiro/sessions/`, and the CLI database, which holds Kiro’s login and history and which Kiro updates when it refreshes the login. Both remain after the run. Kiro’s settings, steering and agent folders stay unwritable. |
| Codex | `~/.codex/`, except `config.toml` and `AGENTS.md` | A rollout file under `~/.codex/sessions/<year>/<month>/<day>/`, logs, state databases, the input history and the refreshed login. All remain after the run. |

Kiro and Codex also read their own user configuration, so MCP servers configured there may start during the turn. The Codex adapter runs the supplied Codex CLI through `CODEX_PATH`, never the copy bundled with its npm package, so these grants are the supplied CLI's. Codex runs its own tool commands under Seatbelt, which may not nest inside the fence, so the Codex turn asks for no tools. If an agent fails on a write the fence refused, the denial appears in the unified log, for example `log show --last 15m --predicate 'sender == "Sandbox"'`.

## Evidence
The launcher reports a separate redacted results file at `tests/hosts/acp_live/.artifacts/<case>-<random-id>.jsonl`, one JSON object per line with a `step` label. It records fixed scenario names, Boolean checks, known native statuses, reason codes and bounded measurements. Session IDs, process IDs, credentials, recovery codes, mode names, paths, raw tool output and prompt text are omitted.

| Step | Records |
| --- | --- |
| `start` | The case, provider, budget, whether the run is inside the write fence (`fenced`) and, for Claude, whether native persistence is on. |
| `connector` | Whether the process host launched the connector program (`hostLaunched`), whether it is a separate process (`separateProcess`) below the service (`connectorUnderService`), whether the agent started (`agentStarted`) below that connector (`agentUnderConnector`), and whether the agent's `TMPDIR` is the session folder inside the connector's scratch (`agentScratchInConnector`). |
| `open` | `ready`. When a required session did not open, `ready` is false and `reason` gives the session's reason code. |
| `guide`, `seed`, `cancel`, `after-cancel`, `recover` | The Claude checks of each step. |
| `deny`, `allow`, `timeout` | The Claude checks of each step. Once the owner decided the Bash card, also the card's action kind (`cardAction`: `command`, `edit` or `other`) and whether it offered a rule to remember (`ruleOffered`). A Claude Bash call is expected to give `command` with a rule offered. |
| `kiro` | Whether the turn answered `READY`. |
| `modes` | `available`, and when modes are listed: their count, whether the current mode is listed, and whether the switch, its confirmation and the switch back succeeded. A connector error gives its reason code. |
| `codex-probe` | `outcome`, whether the tap started the adapter, whether `initialize` and `session/new` were answered or rejected, the number of advertised authentication methods, the `session/new` error code, the session's reason code when it did not open, the delivery failure when the turn failed, the JSON-RPC error number of the `session/prompt` reply (`promptError`, or null) and the sorted session-update kinds the adapter sent (`updateKinds`, at most 16 short lowercase names). |
| `finish` | The number of prompts sent and refused. |

The `codex-probe` outcome is one of `turn-answered`, `turn-unexpected-reply`, `turn-failed`, `adapter-failed-to-start`, `adapter-stopped-before-initialize`, `initialize-rejected`, `auth-needed` and `open-failed`.

A native timeout finding requires a correlated native report. A missing approval card can show an early Bash failure or refusal, but leaves the default timeout unmeasured. Backgrounding and successful completion are recorded separately from timeout.
