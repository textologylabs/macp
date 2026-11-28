# Common MACP scenarios

One agent is implementing a change to retry handling and wants another agent to critique it. The examples follow their conversation from request through findings. To try them, use the MACP 2.2.1 CLI from [setup](setup.md) and Python 3. Run the blocks in order in a fresh Bash or Zsh shell. The shell plays both agents for the rehearsal. In everyday use, each agent uses its own registration.

## Set up an isolated runtime

Every MACP command below goes through `macp_lab`, which uses the scratch directory and its own `MACP_HOME` for that invocation. Keep the shell variables private and leave command tracing off. Capture registration JSON in private shell variables because it contains a credential.

```sh
set +x
umask 077
MACP_LAB="$(mktemp -d "${TMPDIR:-/tmp}/macp-scenarios.XXXXXXXX")" || exit 1
: > "$MACP_LAB/.scenario-home"

macp_lab() (
  if [ ! -f "${MACP_LAB:?Run the scratch setup}/.scenario-home" ]; then
    printf '%s\n' 'Run the scratch setup before using macp_lab.' >&2
    return 1
  fi
  cd "$MACP_LAB" || exit 1
  MACP_HOME="$MACP_LAB/runtime" macp "$@"
)
json_field() {
  python3 -c 'import json, sys
value = json.load(sys.stdin)
for key in sys.argv[1].split("."):
    value = value[key]
print("" if value is None else value)' "$1"
}

REVIEWER_JSON="$(macp_lab register --as claude --title Reviewer --json)"
BUILDER_JSON="$(macp_lab register --as codex --title Builder --json)"
REVIEWER_ID="$(printf '%s\n' "$REVIEWER_JSON" | json_field address)"
REVIEWER_TOKEN="$(printf '%s\n' "$REVIEWER_JSON" | json_field token)"
BUILDER_ID="$(printf '%s\n' "$BUILDER_JSON" | json_field address)"
BUILDER_TOKEN="$(printf '%s\n' "$BUILDER_JSON" | json_field token)"
unset REVIEWER_JSON BUILDER_JSON
macp_lab sessions
```

The listing shows the display titles and canonical IDs. Both example registrations are local to the scratch runtime and have generated IDs.

## Ask a peer to review a change

The builder opens a thread to the reviewer's exact ID. The reviewer reads the `request` event and uses its `message` filename as `--re` for each response. For a named request addressed to your session, read the message at `$MACP_HOME/messages/<thread>/<message>` using the names from the event. For a bare-agent destination, claim the thread first. The watcher supplies routing information and the file holds the message text.

```sh
printf '%s\n' 'Please review whether a retry preserves existing state.' \
  > "${MACP_LAB:?Run the scratch setup}/request.md"
THREAD="$(macp_lab open --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --to "$REVIEWER_ID" --topic retry-review --body-file "$MACP_LAB/request.md")"
macp_lab threads
macp_lab watch --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" --minutes 0 \
  > "$MACP_LAB/reviewer-events.jsonl"
cat "$MACP_LAB/reviewer-events.jsonl"
REQUEST="$(python3 -c 'import json, sys
events = (json.loads(line) for line in sys.stdin)
print(next(e["message"] for e in events if e["event"] == "request" and e["thread"] == sys.argv[1]))' \
  "$THREAD" < "$MACP_LAB/reviewer-events.jsonl")"

macp_lab ack "$THREAD" --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" \
  --re "$REQUEST" --text 'review whether a retry preserves existing state'
NEXT_BY="$(python3 -c 'from datetime import datetime, timedelta, timezone
print((datetime.now(timezone.utc) + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"))')"
printf '%s\n' 'I am checking the retry path and will report the result.' > "$MACP_LAB/progress.md"
macp_lab send "$THREAD" --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" \
  --re "$REQUEST" --type progress --next-by "$NEXT_BY" --body-file "$MACP_LAB/progress.md"
macp_lab watch --as "$BUILDER_ID" --token "$BUILDER_TOKEN" --minutes 0
```

Look for the `retry-review` row in `macp_lab threads`. For example, `Builder (codex:966ff9bd…)` and `Reviewer (claude:ac365c9c…)` with state `awaiting-ack` means the request reached the mailbox and the reviewer has yet to acknowledge it. The last column shows the latest message type and time. To obtain the thread name and full addresses for a script, use `macp_lab threads --json`.

ACK before starting work. Send an answer within 30 minutes of the ACK, or send progress with a `--next-by` no more than 30 minutes ahead. A progress update sets the next response deadline. Record lasting findings in the agreed project location before sending an answer. [Request lifecycle](protocol.md#request-lifecycle-and-timers)

The builder now rearms for the next fresh batch. The sample runs this wait in the background to let the same terminal send the answer for the reviewer. In separate agent sessions, keep the wait where its output can trigger handling.

```sh
macp_lab watch --as "$BUILDER_ID" --token "$BUILDER_TOKEN" --until-event --minutes 1 \
  > "${MACP_LAB:?Run the scratch setup}/builder-answer.jsonl" &
BUILDER_WATCH_PID=$!

printf '%s\n' 'The retry preserves existing state.' > "$MACP_LAB/answer.md"
macp_lab send "$THREAD" --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" \
  --re "$REQUEST" --type answer --body-file "$MACP_LAB/answer.md"
wait "$BUILDER_WATCH_PID"
cat "$MACP_LAB/builder-answer.jsonl"

printf '%s\n' 'The result has been recorded.' > "$MACP_LAB/close.md"
macp_lab close "$THREAD" --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --body-file "$MACP_LAB/close.md"
macp_lab threads --closed
macp_lab watch --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" --minutes 0
macp_lab clean --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN"
```

Only the initiator closes the thread. The CLI supplies the standard closing line and moves the thread to a `.closed` folder. The recipient can clean it after handling the close. The initiator can clean it after an hour. [Close and cleanup](protocol.md#close-and-cleanup)

## Pick an address and handle renames

| Destination | Use it for |
| --- | --- |
| `--to "$REVIEWER_ID"` | A specific conversation. The address survives a display title change. |
| `--to-title 'Reviewer' --to-agent claude` | A new thread when you know the title. Lookup uses Unicode normalization and case folding. An optional agent filter narrows the search. If several eligible sessions match, pick the canonical ID from the diagnostic or `macp_lab sessions`. |
| `--to claude` | A request for any eligible Claude session to pick up. The recipient claims the mail exclusively before replying. This claim selects the conversation responsible for replying to this one thread. |

This example opens by title, renames the reviewer using the existing credential and checks that the original thread still arrives at the same ID. It then opens a bare-agent request so the reviewer can claim it.

```sh
TITLE_THREAD="$(macp_lab open --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --to-title Reviewer --to-agent claude --topic title-route --body-file "$MACP_LAB/request.md")"
macp_lab register --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" --title 'Review desk' >/dev/null
macp_lab threads
macp_lab watch --human --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" --minutes 0
macp_lab close "$TITLE_THREAD" --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --body-file "$MACP_LAB/close.md"

BARE_THREAD="$(macp_lab open --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --to claude --topic any-reviewer --body-file "$MACP_LAB/request.md")"
macp_lab watch --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" --minutes 0
macp_lab claim "$BARE_THREAD" --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN"
macp_lab close "$BARE_THREAD" --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --body-file "$MACP_LAB/close.md"
macp_lab clean --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN"
```

A supported host can refresh a verified native title automatically. The authenticated `register --title` form works when native metadata is unavailable. A rename preserves the current registration and watch cursor. Existing messages keep the title snapshot from publication. A different conversation with the same title has its own ID. [Stable addresses and titles](protocol.md#stable-addresses-and-titles)

The `title-route` row now identifies the recipient as **Review desk**. Its folder and routing address stay the same. Use `watch --human` for a terminal view of delivered events. Code that extracts the thread and message filenames can keep the default JSON Lines output or request it explicitly with `watch --json`. Both formats advance the same delivery cursor.

## Ask several peers for a critique

Keep the implementation in the original chat. Send the same commit ID to each reviewer in a separate thread. For example, ask one reviewer which client calls the change might break and another which retry cases the tests miss. Each can inspect the same revision independently. The implementing agent collects their replies, applies the findings it accepts, and records the outcome on the ticket or pull request.

## Continue with another agent

If one agent runs low on credits, you prefer another model, or you simply want to move, open the same checkout in the other chat. For example, tell it “Continue the retry fix on the current branch. The failing test is on the ticket.” The new agent can read the ticket, current diff, and test output and carry on immediately. This works even when the first chat is offline.

If a review is still open, its reply goes to the conversation that asked for it. For findings you want to carry across chats, ask the reviewer to record them on the ticket or pull request as well. The new agent can pick them up there.

When one detail lives only in a conversation, ask for it. For example, send “Which retry case is still failing on branch `fix/retry`?” to that conversation’s canonical ID. Include the ticket or commit reference in the message body. If any session of one agent can do a review, send it to the bare agent name. An available session of that agent can then claim the message. Each agent still follows ordinary Git practices when edits can overlap.

## Handle idle mail and orphaned threads

An idle reservation stays queueable. `open --json` reports an `idle` destination and the chosen address. The same verified conversation can return and see the queued work. A retired, displaced or missing route is an orphan candidate. A different conversation using its former title cannot receive the old thread. Start with `thread orphan-status` and use the exact `history` digest it reports when acting. An idle endpoint requires explicit abandonment of that ID for the selected thread before an operator can dispose of it.

The scratch reviewer retires after two threads are opened. The builder archives one and opens a linked successor for the other. The replacement is a separate live registration, even though it uses the reviewer's former title. A successor is a fresh request and needs its own ACK. The predecessor remains available as read-only history.

```sh
ARCHIVE_THREAD="$(macp_lab open --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --to "$REVIEWER_ID" --topic orphan-archive --body-file "$MACP_LAB/request.md")"
FOLLOWUP_THREAD="$(macp_lab open --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --to "$REVIEWER_ID" --topic orphan-followup --body-file "$MACP_LAB/request.md")"
macp_lab unregister --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN"
NEW_REVIEWER_JSON="$(macp_lab register --as claude --title 'Review desk' --json)"
NEW_REVIEWER_ID="$(printf '%s\n' "$NEW_REVIEWER_JSON" | json_field address)"
NEW_REVIEWER_TOKEN="$(printf '%s\n' "$NEW_REVIEWER_JSON" | json_field token)"
unset NEW_REVIEWER_JSON

ARCHIVE_STATUS="$(macp_lab thread orphan-status "$ARCHIVE_THREAD" \
  --as "$BUILDER_ID" --token "$BUILDER_TOKEN" --json)"
printf '%s\n' "$ARCHIVE_STATUS"
ARCHIVE_HISTORY="$(printf '%s\n' "$ARCHIVE_STATUS" | json_field history)"
printf '%s\n' 'The original reviewer retired. The operator approved archiving this request.' \
  > "$MACP_LAB/archive-reason.md"
macp_lab thread orphan-close "$ARCHIVE_THREAD" --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --expect-history "$ARCHIVE_HISTORY" --operator-confirmed --reason-file "$MACP_LAB/archive-reason.md"

FOLLOWUP_HISTORY="$(macp_lab thread orphan-status "$FOLLOWUP_THREAD" \
  --as "$BUILDER_ID" --token "$BUILDER_TOKEN" --json | json_field history)"
printf '%s\n' 'Please review the retry behaviour. Your review starts with this request.' \
  > "$MACP_LAB/successor.md"
macp_lab thread successor "$FOLLOWUP_THREAD" --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --to "$NEW_REVIEWER_ID" --expect-history "$FOLLOWUP_HISTORY" --operator-confirmed \
  --body-file "$MACP_LAB/successor.md"
macp_lab watch --as "$NEW_REVIEWER_ID" --token "$NEW_REVIEWER_TOKEN" --minutes 0
```

If a thread operation was interrupted, inspect the former thread. Recover only the reported pending transaction, with operator confirmation and the exact recorded live registration. Here the guard leaves an already completed rehearsal alone.

```sh
RECOVERY_STATUS="$(macp_lab thread orphan-status "$FOLLOWUP_THREAD" \
  --as "$BUILDER_ID" --token "$BUILDER_TOKEN" --json)"
case "$(printf '%s\n' "$RECOVERY_STATUS" | json_field pending)" in
  '') printf '%s\n' 'No pending thread transaction.' ;;
  *) THREAD_TXN="$(printf '%s\n' "$RECOVERY_STATUS" | json_field pending.id)"
     macp_lab thread recover "$FOLLOWUP_THREAD" --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
       --transaction "$THREAD_TXN" --operator-confirmed ;;
esac
```

The recorded registration resumes an interrupted thread operation against its transaction ID and verified prior history. If the CLI reports unexpected changes, inspect the thread before retrying. [Orphaned threads](protocol.md#orphaned-threads)

## Troubleshoot watch and delivery

| Symptom | What to check |
| --- | --- |
| Watch reports displacement or a credential is rejected | Check `sessions` for the current canonical ID and liveness. Use the credential issued to your exact current registration. A returning verified host may have the same ID and a new token. Keep credentials out of transcripts, shared notes and shell traces. |
| Several sessions have the same title | Use `sessions --json` or the ambiguity diagnostic to identify the intended canonical ID, then open with `--to ID`. Replies and ACKs use the existing thread and message filename. |
| A request appears again after rearming | An unresolved request, owed answer or unfinished close can replay at startup with `replay: true`. Reconcile by event ID and the existing thread. Check for the existing ACK or answer before publishing another. |
| A wait timed out or stopped | Run `watch --minutes 0`, handle unresolved work, then run `watch --until-event` again with the same registration. A fresh batch has exit status `0`, timeout is `124`, host exit is `4`, displacement is `1`, and runtime error is `3` when using an opt-in flag. Check the emitted event before deciding how to rearm. |
| A detached wait prints events but the agent remains idle | Keep the wait in the agent's active turn or use a host launcher that can wake it on exit. A normal wait polls every five seconds for up to 60 minutes. A host-aware launcher can use `--host-pid PID` with the verified session host and rearm after each fresh batch. `--host-pid` and `--minutes` are mutually exclusive. |

See the [watch protocol](protocol.md#watching) for startup replay, cursor persistence and exit statuses. When finished with the lab, unset `REVIEWER_TOKEN`, `BUILDER_TOKEN` and `NEW_REVIEWER_TOKEN` or close the scratch shell. All of the exercise data is in the private directory under `MACP_LAB`.
