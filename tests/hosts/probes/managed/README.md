# Managed-session probe

A real-host probe of whether a client can start and drive agent sessions through each installed
tool's non-interactive interface: Claude Code (`claude -p`, `claude --bg`), Codex (`codex exec`,
`codex app-server`, `codex queue`) and Kiro (`kiro-cli acp`). It implements steps C0-C7, X0-X4
and K0-K2 of §9 of the AgentCrowd managed-agents exploration. Results from 30 November 2026 are in
[`docs/conformance/host-surfaces/2026-11-30-managed-probe.md`](../../../../docs/conformance/host-surfaces/2026-11-30-managed-probe.md).

The probe spends model turns on the signed-in account of each tool. Run it only with the
account owner's consent.

## Files

| File | Purpose |
| --- | --- |
| `probe_mcp.py` | Stdio MCP server with `ping` and `permit`. Logs every call (tool, arguments, time, label) as JSON Lines to `$PROBE_LOG`. `permit` answers Claude Code's `--permission-prompt-tool` with one text block, `{"behavior":"allow"}` or `{"behavior":"deny","message":…}`. `$PROBE_PERMIT` (`allow` or `deny`, default `deny`) decides. `$PROBE_PERMIT_TOOLS` (default `Write,Edit`) limits what `allow` may cover. Every other tool is denied |
| `harness.py` | Step runner with hard timeouts, results file, environment scrub, redaction, and a newline-delimited JSON-RPC client for app-server and ACP |
| `claude_probe.py` | C0, C1, C2, C3 (deny and allow), C6, C7 (`--bg`), C7b (`--resume --bg`) |
| `codex_probe.py` | X0, X1 and X2 (`exec`), X3 (`app-server`, approvals answered by the client), X4 (`queue --resume`) |
| `kiro_probe.py` | K0, K1 (`session/new` and prompt), K2 (new process, `session/load` and prompt), Klist (`session/list`) |
| `test_managed_probe.py` | Offline tests for the server, the permit rule and redaction |

## Run

Use a private output directory and a disposable workspace for each tool. Each runner creates the
workspace as a throwaway git repository with one file. Free steps run by default. Paid steps need
`--live`. Every runner merges its steps into `<out>/<tool>-results.json`, so steps can be run one
at a time.

```sh
OUT=$(mktemp -d); WS=$(mktemp -d)
python3 claude_probe.py --out "$OUT/claude" --work "$WS/claude" --steps C0,C6
python3 claude_probe.py --out "$OUT/claude" --work "$WS/claude" --steps C1,C2,C3deny,C3allow --live
python3 claude_probe.py --out "$OUT/claude" --work "$WS/claude" --steps C7,C6b --live

python3 codex_probe.py --out "$OUT/codex" --work "$WS/codex" --steps X0
python3 codex_probe.py --out "$OUT/codex" --work "$WS/codex" --steps X1,X2 --live --mcp-approval approve
python3 codex_probe.py --out "$OUT/codex" --work "$WS/codex" --steps X3 --live \
  --x3-sandbox workspace-write --x3-policy untrusted
python3 codex_probe.py --out "$OUT/codex" --work "$WS/codex" --steps X4 --live

python3 kiro_probe.py --out "$OUT/kiro" --work "$WS/kiro" --kiro-home "$WS/kiro-home" --steps K0,Klist
python3 kiro_probe.py --out "$OUT/kiro" --work "$WS/kiro" --kiro-home "$WS/kiro-home" --steps K1,K2 --live
python -m pytest tests/hosts/probes/managed   # offline, from the repository root
```

Keep workspace paths short and free of UUID-like segments. On 30 November a Codex model retyped
a long path wrongly and its command ran in a folder that did not exist.

## Isolation and limits

- Claude Code runs as §9 gives it, with no `--bare`, so user settings, hooks and instruction files
  load. This is deliberate: the probe observes them. Each run passes `--model haiku`,
  `--max-budget-usd 0.05`, `--strict-mcp-config` and `--include-hook-events`. The runner removes
  `CLAUDE*` variables inherited from an outer Claude Code session. To run without the person's
  hooks, steering and instruction files on the same login, pass
  `--settings-isolation=--setting-sources=project,local` and raise `--budget` for the cold cache.
- Codex `exec` runs with `--ignore-user-config --ignore-rules --disable hooks`, read-only sandbox,
  `gpt-6-luna` at low effort. `app-server` has no `--ignore-user-config`. The runner disables the
  user's configured MCP servers with per-server `-c mcp_servers.<name>.enabled=false` overrides and
  turns hooks off. `codex queue --resume` runs on the user's local app-server daemon with its
  configuration.
- Kiro runs with a disposable `KIRO_HOME` (empty settings and MCP lists), telemetry and auto-update
  off, and `qwen3-coder-next` chosen through `_meta.kiro.modelId` on `session/new`. Sessions are
  stored under that `KIRO_HOME`, so resuming one by hand needs the same variable.
- The clients answer permission requests themselves. They allow only a write of `probe.txt` inside
  the workspace (and the probe `ping`) and decline everything else, shell commands included.
- Raw output contains account-specific data such as paths and ids. Keep the output directory
  private. Publish only redacted figures (`harness.redact`, `harness.scrub`).
