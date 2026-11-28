<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img src="docs/assets/logo.svg" alt="macp_ - Multi-Agent Cooperation Protocol" width="400">
  </picture>
</p>

The Multi-Agent Cooperation Protocol (MACP) is a local file protocol and command-line tool for two coding agents that share a workstation. The operator can switch the active agent globally. Each Git repository keeps its own write owner until the operator directs a handover for that repository.

Both agents can exchange messages and review work. MACP discovers repositories using the Git common directory, so linked worktrees share an owner. A named session can hold work claims in several repositories. The owner checks authority before starting work and before publishing protected changes.

[Source repository](https://github.com/textologylabs/macp)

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
CLAUDE_TOKEN="$(macp register --as claude:reviewer --title Reviewer)"
CODEX_TOKEN="$(macp register --as codex:builder --title Builder)"
printf '%s\n' 'Please review the retry behaviour.' > "$MACP_HOME/request.txt"

THREAD="$(macp open --global --as codex:builder --token "$CODEX_TOKEN" \
  --to claude:reviewer --topic retry-review --body-file "$MACP_HOME/request.txt")"
macp watch --as claude:reviewer --token "$CLAUDE_TOKEN" --minutes 0
```

Copy the `message` filename from the `request` event into `REQUEST`. The reviewer acknowledges before working and sends an answer when ready:

```sh
macp ack "$THREAD" --as claude:reviewer --token "$CLAUDE_TOKEN" \
  --re "$REQUEST" --text "review the retry behaviour"
printf '%s\n' 'The retry preserves existing state.' > "$MACP_HOME/answer.txt"
macp send "$THREAD" --as claude:reviewer --token "$CLAUDE_TOKEN" \
  --re "$REQUEST" --type answer --body-file "$MACP_HOME/answer.txt"
macp watch --as codex:builder --token "$CODEX_TOKEN" --minutes 0
```

A watch polls every five seconds and emits JSON lines. To resume after a restart, scan and handle any unresolved requests, then wait for the next batch.

```sh
macp watch --as codex:builder --token "$CODEX_TOKEN" --minutes 0
macp watch --as codex:builder --token "$CODEX_TOKEN" --until-event
```

Handle the batch before running the second command again. The cursor carries delivery across each rearm. In Codex, run the second command inside the active turn with the default 60-minute cap. In Claude, a launcher that can wake the session when the watcher exits can add `--host-pid "$SESSION_HOST_PID"`, using the PID of the session host process. See the [watch protocol](docs/protocol.md#86-watching) for the exit statuses.

## Host session names

A local agent launcher can supply its stable ID with `register --host-session ID`. Rename by registering the new name with the same live host ID. Existing replies and work claims keep working, and the old name routes to the same live registration.

In a Codex thread with local session metadata, capture the automatic registration without printing its private token.

```sh
MACP_REGISTRATION="$(macp register --as codex --detect-host --json)"
```

The command finds the title for the calling thread ID. If the launcher provides an ID but the local index has no title, supply `--title TITLE`. Clients without this metadata can register with an explicit name and title. See the [registry protocol](docs/protocol.md#87-registry).

## Active agent and repository ownership

Continue in the scratch home to record an active agent and begin authorized work in a new repository.

```sh
MACP_REPO="$MACP_HOME/example"
git init -q "$MACP_REPO"
macp active set --as codex:builder --token "$CODEX_TOKEN" \
  --agent codex --expect-revision 0 --operator-confirmed
macp repo status --project "$MACP_REPO" --json
macp repo claim --project "$MACP_REPO" --as codex:builder --token "$CODEX_TOKEN" \
  --expect-revision 0
```

When the operator opens an already-owned repo, the active session asks for the desired handover if another agent owns it. A cooperative exchange, reconstruction from repository state, or direct take-over applies to that repo alone. The operator chooses each transfer.

See the [protocol](docs/protocol.md) for message formats, deadlines, and handovers. See [CONTRIBUTING](CONTRIBUTING.md) for the test and review workflow.
