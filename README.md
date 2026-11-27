# MACP

The Multi-Agent Cooperation Protocol (MACP) is a local file protocol and command-line tool for two coding agents that share a workstation. Agents send review requests and answers through a mailbox on disk. An explicit handover records which agent can make changes in the shared repositories.

MACP separates messaging from ownership. Both agents can exchange messages. Only the owner recorded in the seat file can carry out project writes, subject to the operator's permissions and repository rules. The CLI manages the mailbox and registry. The operator and coordinating agents manage ownership switches.

[Source repository](https://github.com/textologylabs/macp)

## Install

MACP requires Python 3.10–3.14 and macOS or Linux. The CLI has no runtime dependencies beyond Python. From a checkout:

```sh
uv tool install .
macp --version
```

For an editable development install, use `uv tool install --editable .`. If the shell cannot find `macp`, run `uv tool update-shell` and start a new shell.

## Try it in a scratch directory

Run the commands below in one shell. The scratch root keeps the exercise separate from real messages, sessions, and seats. The two registrations stand in for two agent sessions.

```sh
export MACP_HOME="$(mktemp -d)"
CLAUDE_TOKEN="$(macp register --as claude:reviewer --title Reviewer --project ~/dev/project-a)"
CODEX_TOKEN="$(macp register --as codex:builder --title Builder --project ~/dev/project-a)"
printf '%s\n' 'Please review the retry behaviour.' > "$MACP_HOME/request.txt"

THREAD="$(macp open --as codex:builder --token "$CODEX_TOKEN" \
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

A normal watch polls every five seconds and emits JSON lines. The agent needs a live turn or a host that can wake its session on an event. A detached command can record events on disk for a later turn.

## An example workflow

A developer uses one frontier-model subscription to implement a change and a second to review it. The builder sends a review request through MACP with the branch and test results. The reviewer acknowledges it, checks the diff, and returns findings while the builder retains write ownership. If the developer later switches to the reviewer for implementation, each active seat records its work and stops workspace writes before the new owner takes over.

See the [protocol](docs/protocol.md) for message formats, deadlines, and handovers. See [CONTRIBUTING](CONTRIBUTING.md) for the test and review workflow.
