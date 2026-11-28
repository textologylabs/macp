<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img src="docs/assets/logo.svg" alt="macp_ - Multi-Agent Cooperation Protocol" width="400">
  </picture>
</p>

The Multi-Agent Cooperation Protocol (MACP) is a local file protocol and command-line tool for two coding agents that share a workstation. The operator can switch the active agent globally. Each Git repository keeps its own write owner until the operator directs a handover for that repository.

Both agents can exchange messages and review work. MACP discovers repositories using the Git common directory, so linked worktrees share an owner. A named session can hold work claims in several repositories. The owner checks authority before starting work and before publishing protected changes.

[Source repository](https://github.com/textologylabs/macp)

Read the [setup guide](docs/setup.md) to install and configure MACP, and see [common scenarios](docs/common-scenarios.md) for message exchanges, repository handovers, and recovery.

## Install

MACP requires Python 3.10–3.14 and macOS or Linux. Use Git for repository discovery. The Python package has no third-party runtime dependencies. From a checkout:

```sh
uv tool install .
macp --version
```

For an editable development install, use `uv tool install --editable .`. If the shell cannot find `macp`, run `uv tool update-shell` and start a new shell.

## Try it in a scratch directory

Run the commands below in one shell. The scratch root keeps the exercise separate from real messages, sessions, and ownership. The two registrations stand in for two agent sessions.

```sh
export MACP_HOME="$(mktemp -d)"
registration_value() { python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }
CLAUDE_REGISTRATION="$(macp register --as claude --title Reviewer --json)"
CODEX_REGISTRATION="$(macp register --as codex --title Builder --json)"
CLAUDE_ADDR="$(printf '%s' "$CLAUDE_REGISTRATION" | registration_value address)"
CLAUDE_TOKEN="$(printf '%s' "$CLAUDE_REGISTRATION" | registration_value token)"
CODEX_ADDR="$(printf '%s' "$CODEX_REGISTRATION" | registration_value address)"
CODEX_TOKEN="$(printf '%s' "$CODEX_REGISTRATION" | registration_value token)"
printf '%s\n' 'Please review the retry behaviour.' > "$MACP_HOME/request.txt"

THREAD="$(macp open --global --as "$CODEX_ADDR" --token "$CODEX_TOKEN" \
  --to "$CLAUDE_ADDR" --topic retry-review --body-file "$MACP_HOME/request.txt")"
macp watch --as "$CLAUDE_ADDR" --token "$CLAUDE_TOKEN" --minutes 0
```

Copy the `message` filename from the `request` event into `REQUEST`. The reviewer acknowledges before working and sends an answer when ready:

```sh
macp ack "$THREAD" --as "$CLAUDE_ADDR" --token "$CLAUDE_TOKEN" \
  --re "$REQUEST" --text "review the retry behaviour"
printf '%s\n' 'The retry preserves existing state.' > "$MACP_HOME/answer.txt"
macp send "$THREAD" --as "$CLAUDE_ADDR" --token "$CLAUDE_TOKEN" \
  --re "$REQUEST" --type answer --body-file "$MACP_HOME/answer.txt"
macp watch --as "$CODEX_ADDR" --token "$CODEX_TOKEN" --minutes 0
```

A watch polls every five seconds and emits JSON lines. To resume after a restart, scan and handle any unresolved requests, then wait for the next batch.

```sh
macp watch --as "$CODEX_ADDR" --token "$CODEX_TOKEN" --minutes 0
macp watch --as "$CODEX_ADDR" --token "$CODEX_TOKEN" --until-event
```

Handle the batch before running the second command again. The cursor carries delivery across each rearm. In Codex, run the second command inside the active turn with the default 60-minute cap. In Claude, a launcher that can wake the session when the watcher exits can add `--host-pid "$SESSION_HOST_PID"`, using the PID of the session host process. See the [watch protocol](docs/protocol.md#86-watching) for the exit statuses.

## Session IDs and titles

Each registration has a permanent address and a human title. Existing threads follow the address across a rename. Use `macp sessions` to see both. You can open a thread with a canonical address or with `--to-title TITLE` when the title resolves to one session.

In a supported Codex or Claude Code host, register with `--as codex --detect-host --json` or `--as claude --detect-host --json`. Capture the result privately. A host without discovery metadata can register with an explicit title. [Session routing](docs/protocol.md#9-stable-addresses-and-titles)

For an existing 2.0 home, review the drain and cutover steps before switching binaries. [2.0 cutover](docs/protocol.md#12-drain-and-cut-over-from-20)

## Active agent and repository ownership

Continue in the scratch home to record an active agent and begin authorized work in a new repository.

```sh
MACP_REPO="$MACP_HOME/example"
git init -q "$MACP_REPO"
macp active set --as "$CODEX_ADDR" --token "$CODEX_TOKEN" \
  --agent codex --expect-revision 0 --operator-confirmed
macp repo status --project "$MACP_REPO" --json
macp repo claim --project "$MACP_REPO" --as "$CODEX_ADDR" --token "$CODEX_TOKEN" \
  --expect-revision 0
```

When the operator opens an already-owned repo, the active session asks for the desired handover if another agent owns it. A cooperative exchange, reconstruction from repository state, or direct take-over applies to that repo alone. The operator chooses each transfer.

See the [protocol](docs/protocol.md) for message formats, deadlines, and handovers. See [CONTRIBUTING](CONTRIBUTING.md) for the test and review workflow.
