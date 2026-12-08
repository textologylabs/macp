# Claude ACP live tests

These tests use the real managed Service, session manager, Host, Claude ACP driver and bundled private Agent Ops server. They require Darwin, a compatible Node executable, Claude Code newer than 2.1.323, the pinned local adapter installation and an existing Claude subscription login. The launcher uses the existing account. It does not sign in, install dependencies or accept an API key as a substitute for the subscription.

Collection does not start Claude or require an installation. The ordinary suite skips every live test.

```sh
uv run --extra dev pytest -q -m live --collect-only tests/hosts/acp_live
```

Install the adapter and its locked dependencies from the worktree before an authorized live run. This writes the installation and npm cache under `tests/hosts/acp_live/`.

```sh
npm ci --prefix tests/hosts/acp_live --ignore-scripts --no-audit --no-fund --cache tests/hosts/acp_live/.npm-cache
```

Run the suite through `run.py` so its process tree inherits the Darwin write fence. Supply absolute executable paths from your installation. The budget is the required maximum for a case. A failed step stops the case and can leave some of that budget unused.

```sh
python3 tests/hosts/acp_live/run.py full --budget 5 --node /absolute/node --claude /absolute/claude
```

| Case | Budget | Checks |
| --- | ---: | --- |
| `full` | 5 | Stages a nested walkthrough and replies `READY`, denies one Bash mkdir, interrupts after the first text chunk, allows a new mkdir and validates the post-cancel route, then restarts the Service and recalls a random code. |
| `guide` | 1 | Private Agent Ops stages the nested walkthrough and attaches it to the single closing reply. |
| `deny` | 1 | Owner denial selects the native once option, the matched Bash tool fails and the directory stays absent. |
| `cancel` | 1 | Stops on the first agent text and settles the delivery without a reply. |
| `allow` | 1 | Owner approval selects the native once option, the matched Bash tool completes and the directory appears. |
| `recover` | 2 | Seeds a fresh session with a random code, then restarts and requests only the code without putting it in the second prompt. |
| `timeout` | 1 | Runs the 155-second atomic-file soak with Node’s test runner and observes native refusal, timeout, backgrounding or completion under the Bash defaults. This case is independently selected and omitted by `full`. |

For example, `run.py deny --budget 1 --no-persist` takes the same `--node` and `--claude` arguments as the full example. Individual nonrecovery runs are ephemeral. The full and recovery cases require persistence, and `--no-persist` is rejected for those cases. The recovery check requires an actual `session/load` on a new process group and the same native session ID. It also checks the complete outgoing recovery prompt for the absence of the code.

## Files written during a run

Each case gets a private `.live-<random>/` directory at the worktree root. The real Service writes its database, lock and Unix socket under `store/`. The managed Host and provider use `scratch/` for watchdog locks and process temporary files, and pytest writes its cache under `cache/`. The launcher removes the temporary run directory when pytest exits.

| Case | Writes beneath `.live-<random>/project/` |
| --- | --- |
| `full` | `sample.txt` for the nested guide and `probe-shell-dir/` after the allow decision. The deny and cancel turns expect no project writes. |
| `guide` | `sample.txt` for the nested guide. |
| `deny`, `cancel`, `recover` | No expected project files. |
| `allow` | `probe-shell-dir/`, created by the approved Bash command. |
| `timeout` | Copies `atomic-file-soak.test.cjs` into the project. If the tool runs, it creates `atomic-file-soak/`, repeatedly writes `snapshot.next` and renames it to `snapshot.json`, and reads snapshots concurrently to verify their hashes and monotonic revisions. It creates `atomic-file-soak/complete` only after 155 seconds of successful checks and a consistent final read. |

Full and recovery runs may also write a native Claude transcript at `~/.claude/projects/<encoded-project-path>/<native-session-uuid>.jsonl`. The fresh bucket encodes the absolute `.live-<random>/project` path by replacing non-alphanumeric characters with hyphens. The transcript contains the recovery prompt and code and remains in that bucket after the temporary run directory is removed.

The launcher reports a separate redacted results file at `tests/hosts/acp_live/.artifacts/<case>-<random-id>.jsonl`. It records fixed scenario names, Boolean checks, known native statuses and bounded measurements. Session IDs, process IDs, credentials, recovery codes, paths, raw tool output and prompt text are omitted. A native timeout finding requires a correlated native report. A missing approval card can show an early Bash failure or refusal, but leaves the default timeout unmeasured. Backgrounding and successful completion are recorded separately from timeout.
