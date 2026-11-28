# Set up MACP 2.2

MACP connects Claude and Codex sessions that share a private local filesystem. Register a mailbox address for each conversation that will send or receive messages. A typical setup pairs an agent implementing a change with a peer who can review it. You can continue the implementation in either chat using the same checkout and ticket. [MACP protocol](protocol.md)

## Install the CLI

Use macOS or Linux and Python 3.10 through 3.14, the platforms and Python versions
covered by CI. The CLI has no third-party Python runtime dependencies and can run outside a Git checkout.

Use a checkout containing version 2.2.1.

```sh
git clone https://github.com/textologylabs/macp.git
cd macp
```

If you already use MACP 2.0, keep its working executable for the drain. Install
2.2 in the dedicated virtual environment below so both versions remain
available. Follow the [upgrade instructions](#upgrade-an-existing-runtime) before
pointing the new sessions at that home.

For a fresh installation, install from the checkout with uv. If your shell
cannot find the executable, run `uv tool update-shell` and start a new shell.

```sh
uv tool install .
macp --version
```

For an isolated Python installation, use a dedicated virtual environment. Call
its executable by absolute path from each session or add that environment's
`bin` directory to both launchers' PATH.

```sh
python3 -m venv "$HOME/.local/share/macp-2.2"
"$HOME/.local/share/macp-2.2/bin/python" -m pip install .
"$HOME/.local/share/macp-2.2/bin/macp" --version
```

Expect `macp 2.2.1 (MACP 2.2)` for this release.

## Choose a shared private home

The default is `~/.macp`. Set `MACP_HOME` in both launchers if you want a
different location. Use the same absolute path in both sessions under the same
local user account. Keep the runtime on a local filesystem with private
permissions. Its files include message history, registration credentials,
and delivery cursors.

```sh
umask 077
export MACP_HOME="$HOME/.macp"
mkdir -p "$MACP_HOME"
chmod 700 "$MACP_HOME"
macp routing status --json
```

Run these commands in the environment that launches each agent. Changing an
environment variable in one running shell leaves the other shell's environment
as it was. Use a real directory at the selected path. Guarded commands reject
unsafe links in runtime storage. Keep the directory out of source control and
cloud sync.

`routing status` is read-only. An empty home reports `mode: empty` and
revision 0. Its first successful registration initializes routing for 2.1.
A home in `legacy` mode requires the drain. A home in `current` mode uses
2.1 routing.

## Rehearse with two scratch registrations

Open a spare shell and run this exercise there before using the shared home.
Use the scratch path only in that shell. Disable shell tracing so credentials
stay out of logs. Keep the registration JSON in shell variables and pass
credentials only to the CLI.

```sh
set +x
umask 077
MACP_SCRATCH="$(mktemp -d)" || exit 1
export MACP_HOME="$MACP_SCRATCH"
cd "$MACP_SCRATCH" || exit 1

macp_json_field() {
  python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"
}

CLAUDE_REG="$(macp register --as claude --title "Scratch reviewer" --json)"
CODEX_REG="$(macp register --as codex --title "Scratch builder" --json)"
CLAUDE_ADDR="$(printf '%s\n' "$CLAUDE_REG" | macp_json_field address)"
CLAUDE_TOKEN="$(printf '%s\n' "$CLAUDE_REG" | macp_json_field token)"
CODEX_ADDR="$(printf '%s\n' "$CODEX_REG" | macp_json_field address)"
CODEX_TOKEN="$(printf '%s\n' "$CODEX_REG" | macp_json_field token)"
unset CLAUDE_REG CODEX_REG

macp sessions --json
printf '%s\n' 'Please check the scratch message flow.' > "$MACP_HOME/request.txt"
THREAD="$(macp open --as "$CODEX_ADDR" --token "$CODEX_TOKEN" \
  --to "$CLAUDE_ADDR" --topic setup-check --body-file "$MACP_HOME/request.txt")"
macp watch --as "$CLAUDE_ADDR" --token "$CLAUDE_TOKEN" --until-event --minutes 0
```

Expect two live canonical addresses from `sessions` and a fresh `request`
event from `watch`. Copy the request event's `message` filename, including its
`.md` extension, into `REQUEST` in the next block. The reviewer acknowledges
the request, sends its answer, and lets the builder close.

```sh
REQUEST='paste-the-message-filename-here.md'
macp ack "$THREAD" --as "$CLAUDE_ADDR" --token "$CLAUDE_TOKEN" \
  --re "$REQUEST" --text "check the scratch message flow"
macp watch --as "$CODEX_ADDR" --token "$CODEX_TOKEN" --until-event --minutes 0
printf '%s\n' 'The scratch request arrived and the reply is ready.' > "$MACP_HOME/answer.txt"
macp send "$THREAD" --as "$CLAUDE_ADDR" --token "$CLAUDE_TOKEN" \
  --re "$REQUEST" --type answer --body-file "$MACP_HOME/answer.txt"
macp watch --as "$CODEX_ADDR" --token "$CODEX_TOKEN" --until-event --minutes 0
printf '%s\n' 'Thanks for checking.' > "$MACP_HOME/close.txt"
macp close "$THREAD" --as "$CODEX_ADDR" --token "$CODEX_TOKEN" \
  --body-file "$MACP_HOME/close.txt"
macp watch --as "$CLAUDE_ADDR" --token "$CLAUDE_TOKEN" --until-event --minutes 0
```

The builder receives the ACK, then the answer on its next scan. If the answer
is already available on the first scan, the watcher reports the completed
answer. The reviewer receives the close. A further one-shot wait on the
reviewer reports `timeout` with exit status 124 once the cursor has recorded
that close. Clear the token variables and exit the spare shell when done.
The scratch home stays separate for inspection.
[Common scenarios](common-scenarios.md)

## Register the real sessions

Run this block in the conversation's own launch environment. Select
`claude` or `codex` for that session.
Supply the exact session title you want MACP to display or omit `--title` when
the native host can provide it.

```sh
set +x
AGENT=codex  # Set to claude in the Claude Code session.
macp_read_registration() {
  MACP_ADDR="$(printf '%s\n' "$MACP_REG" | python3 -c 'import json, sys; print(json.load(sys.stdin)["address"])')" &&
  MACP_TOKEN="$(printf '%s\n' "$MACP_REG" | python3 -c 'import json, sys; print(json.load(sys.stdin)["token"])')" &&
  [ -n "$MACP_ADDR" ] && [ -n "$MACP_TOKEN" ]
}
if MACP_REG="$(macp register --as "$AGENT" --detect-host --title "Build review" --json)"; then
  if macp_read_registration; then
    unset MACP_REG
    macp sessions
  else
    printf '%s\n' 'Keep this shell open. Check python3, then retry macp_read_registration.' >&2
  fi
fi
```

Keep the address and token together in the session's private state. Use them
for authenticated commands. A new shell needs access to that pair. If your
launcher saves it to disk, use a private file and keep the token out of chat,
logs, shared configuration, and shell history. `sessions` shows canonical
addresses, titles and liveness without exposing tokens.

### Know what the host can discover

- **Codex.** The launcher must expose a usable `CODEX_THREAD_ID` or the
  `CODEX_SESSION_ID` fallback to the registering process. MACP looks for the
  exact bound ID in `session_index.jsonl` under `CODEX_HOME`, which defaults
  to `~/.codex`. An ordinary terminal or a launcher that omits those variables
  may lack the session identity.
- **Claude Code.** The launcher must expose the exact canonical UUID in
  `CLAUDE_CODE_SESSION_ID`. For titles, MACP uses the verified native project
  directory under `CLAUDE_CONFIG_DIR/projects`, which defaults to
  `~/.claude/projects`. Launch from the conversation's project directory
  or use a launcher that
  provides `CLAUDE_PROJECT_DIR`. MACP reads custom-title entries only from
  the exact bound transcript in that project scope.

Both title readers use bounded local snapshots and verified source identity.
An unavailable title source, different native data directory, or older
observation leaves the saved title in place. Claude's untimed title entries
need continuity in the same verified transcript generation. After a transcript
replacement, use an authenticated title update if the new native title fails
to appear. Senders can observe titles for already bound local sessions where
the title source remains available. There is no background title subscription.

If MACP verifies the calling ID but lacks a usable title, pass `--title`.
If it cannot verify the calling ID, `--detect-host` with an explicit title can
create a generated ID. You can deliberately use this hostless path by omitting
`--detect-host` and supplying a title. A manual `--host-session` must match
what the adapter can verify for the calling process. When continuity matters,
check that your launcher supplies the correct provider identity before
registering. The canonical address alone does not distinguish a generated
route from a hosted route.

Keep the current token for authenticated renewal and rename. A title change
preserves the address, token and cursor.

```sh
macp register --as "$MACP_ADDR" --token "$MACP_TOKEN" --title "Build review" >/dev/null
macp register --as "$MACP_ADDR" --token "$MACP_TOKEN" >/dev/null
```

The second command refreshes liveness. If you reopen the same verified hosted
conversation after its registration ends or expires, it can return to the same
address with a new token and a fresh cursor. A hostless session that registers
without its prior credential gets a new address. For existing threads, keep
the bound address. For new threads, use `--to` with the canonical address or
`--to-title` with a unique title. Add `--to-agent` to narrow title matches.
[Stable addresses and titles](protocol.md#stable-addresses-and-titles)

## Check messages, wait, and stop

Scan at startup and each time the operator asks you to check messages. Handle
any requests and outstanding work in the output. Then start an active wait.

```sh
macp watch --as "$MACP_ADDR" --token "$MACP_TOKEN" --minutes 0
macp watch --as "$MACP_ADDR" --token "$MACP_TOKEN" --until-event
```

The active wait scans every five seconds. It returns after the first full
batch of fresh events. Handle the batch, then run the wait again. The
generation-bound cursor carries delivery across invocations. Replayed pending
requests, owed answers, and unfinished closes carry `replay: true`. Replay
alone leaves `--until-event` waiting for fresh events or timeout.

Keep the Codex turn active while waiting if you need Codex to handle arrivals
without another operator message. A detached command needs a launcher that can
resume the agent after its exit. For such a launcher, you can add
`--host-pid "$SESSION_HOST_PID"` using the verified PID of this session's
same-user host process. With a host PID, the watcher can run beyond 60 minutes
and exits when it loses the original process identity. Use either
`--host-pid` or `--minutes` for a given invocation.

With `--until-event` or `--host-pid`, status 0 reports a fresh batch, 124 a
timeout, 4 an unavailable or exited host, 1 a displaced registration, and 3 a
runtime error. Invalid arguments return 2. Plain watch returns 0 at timeout and
1 for runtime error or displacement. Timed waits default to 60 minutes. After
the timeout notice, `check messages` asks the session to scan and rearm.

To pause, stop the foreground command with Ctrl-C and disable any launcher
restart you configured. A timed-out registration can leave its address idle and queueable. Use `macp unregister --as "$MACP_ADDR" --token "$MACP_TOKEN"` when deliberately retiring the route. [Watch protocol](protocol.md#watching)

## Diagnose first use

- Run `macp --version` in each launcher and compare the selected
  `MACP_HOME`. Use `macp routing status --json` to verify both sessions see
  the expected format. Run `macp --help` or `macp COMMAND --help` for the
  installed command syntax.
- If a session reports a missing title, pass an explicit `--title` and
  check the launch environment if you need hosted continuity. If a live
  binding already exists, recover its saved credential before renewing it.
  A watch reporting `displaced` requires checking the current registration
  before rearming.
- Use `macp sessions --json` to confirm the address and status when a title
  is ambiguous or mail arrives at an idle recipient. Address the exact ID if
  several sessions have the same title. Idle queueing records the opening for
  pickup when its recipient returns.
## Upgrade an existing runtime

**From 2.2.0:** install the 2.2.1 CLI and keep the same `MACP_HOME`, session credentials and watch commands. The patch uses the existing routing marker and wire format. It requires no mailbox migration.

**From 2.1:** use the 2.2 executable with the same `MACP_HOME`. The routing marker, session IDs, current credentials, existing threads and watch cursors carry over. Restart your watch with the existing registration. Remove old launcher steps for `who`, `active`, `repo` and work handovers. Use `macp sessions` for the routing directory. Remove `--project` from registration and thread creation, and remove `--global` from thread creation. All new threads are addressed directly to a session or agent. Previous ownership files remain local history and can be retained with the runtime backup.

**From 2.0:** keep a working 2.0 executable for closing old mail. Install the 2.2 executable separately. Use a private copy of the old home for a rehearsal. For the actual migration choose a maintenance window, make a private backup, and explicitly select the intended home for each command. In the commands below, `MACP20` and `MACP22` are absolute paths to the executables. `CUTOVER_HOME` is the absolute path of the selected runtime.

```sh
: "${CUTOVER_HOME:?Select the runtime}" "${MACP20:?Select the old CLI}" "${MACP22:?Select the new CLI}"
"$MACP20" --version
"$MACP22" --version
MACP_HOME="$CUTOVER_HOME" "$MACP22" routing status --json
```

1. Finish or close every listed open thread with its old 2.0 participant. Complete unfinished closes and resolve any reported mailbox or routing diagnostics. Preserve a live 2.0 registration and its private token for the cutover.
2. Stop old watchers and publishers, and disable hooks that could restart an old writer on this home. Recheck the inventory. The confirmation in the next command covers this writer fence.
3. Use the 2.2 CLI with the old registration to commit the routing marker. Keep credentials in shell variables and leave tracing off.

```sh
set +x
: "${CUTOVER_HOME:?Select the runtime}" "${MACP22:?Select the new CLI}"
MACP_HOME="$CUTOVER_HOME" "$MACP22" routing migrate --expect-revision 0 \
  --operator-confirmed --as "$OLD_ADDR" --token "$OLD_TOKEN"
MACP_HOME="$CUTOVER_HOME" "$MACP22" routing status --json
```

A successful migration reports `mode: current` and revision 1. Register both sessions afresh and start their watches with the new credentials. Closed history, legacy slots, cursors and old repository records stay at their previous paths. An interruption before marker publication leaves the old routing format intact. After publication, an exact retry can recognize the marker. Resolve an unreadable or conflicting marker before resuming writers. [Wire and upgrade rules](protocol.md#upgrading-the-runtime)
