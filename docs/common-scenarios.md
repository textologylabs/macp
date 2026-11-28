# Common MACP scenarios

These exercises use the MACP 2.1 CLI from [setup](setup.md), Python 3 and Git. Start a fresh Bash or Zsh shell and run the blocks in order. The shell plays both agents for the rehearsal. In everyday use, each agent authenticates with its own registration in its own session.

## Set up an isolated runtime

Every MACP command below goes through `macp_lab`, which uses the scratch directory and its own `MACP_HOME` for that invocation. The Git commands also use scratch repositories. Keep the shell variables private and leave command tracing off. Capture registration JSON in private shell variables because it contains a credential.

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
lab_git() {
  env -i PATH="$PATH" HOME="${MACP_LAB:?Run the scratch setup}" \
    GIT_CONFIG_NOSYSTEM=1 git "$@"
}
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

## Send, acknowledge and finish a request

The builder opens a global thread to the reviewer's exact ID. The reviewer reads the `request` event and uses its `message` filename as `--re` for each response. In a real thread, handle the specific event you intend to answer.

```sh
printf '%s\n' 'Please review whether a retry preserves existing state.' \
  > "${MACP_LAB:?Run the scratch setup}/request.md"
THREAD="$(macp_lab open --global --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --to "$REVIEWER_ID" --topic retry-review --body-file "$MACP_LAB/request.md")"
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

ACK before starting work. Send an answer within 30 minutes of the ACK, or send progress with a `--next-by` no more than 30 minutes ahead. A progress update sets the next response deadline. Record lasting findings in the agreed project location before sending an answer. [Request lifecycle](protocol.md#83-request-lifecycle-and-timers)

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
macp_lab watch --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" --minutes 0
macp_lab clean --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN"
```

Only the initiator closes the thread. The CLI supplies the standard closing line and moves the thread to a `.closed` folder. The recipient can clean it after handling the close. The initiator can clean it after an hour. [Close and cleanup](protocol.md#84-close-and-cleanup)

## Pick an address and handle renames

| Destination | Use it for |
| --- | --- |
| `--to "$REVIEWER_ID"` | A specific conversation. The address survives a display title change. |
| `--to-title 'Reviewer' --to-agent claude` | A new thread when you know the title. Lookup uses Unicode normalization and case folding. An optional agent filter narrows the search. If several eligible sessions match, pick the canonical ID from the diagnostic or `macp_lab sessions`. |
| `--to claude` | A request for any eligible Claude session to pick up. The recipient claims the mail exclusively before replying. A repository work claim is a separate command. |

This example opens by title, renames the reviewer using the existing credential and checks that the original thread still arrives at the same ID. It then opens a bare-agent request so the reviewer can claim it.

```sh
TITLE_THREAD="$(macp_lab open --global --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --to-title Reviewer --to-agent claude --topic title-route --body-file "$MACP_LAB/request.md")"
macp_lab register --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" --title 'Review desk' >/dev/null
macp_lab sessions
macp_lab watch --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" --minutes 0
macp_lab close "$TITLE_THREAD" --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --body-file "$MACP_LAB/close.md"

BARE_THREAD="$(macp_lab open --global --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --to claude --topic any-reviewer --body-file "$MACP_LAB/request.md")"
macp_lab watch --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" --minutes 0
macp_lab claim "$BARE_THREAD" --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN"
macp_lab close "$BARE_THREAD" --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --body-file "$MACP_LAB/close.md"
macp_lab clean --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN"
```

A supported host can refresh a verified native title automatically. The authenticated `register --title` form works when native metadata is unavailable. A rename preserves the current registration, work claims and watch cursor. Existing messages keep the title snapshot from publication. A different conversation with the same title has its own ID. [Stable addresses and titles](protocol.md#9-stable-addresses-and-titles)

## Change the active agent and hand over one repository

The active agent is the operator's global selection. Write authority stays with the owner of each repository. A linked worktree shares its Git common directory and ownership with the main worktree. A separate clone or newly initialized repository has its own authority record.

In this rehearsal, Claude owns the main lab repository while Codex owns a second repository. Claude records a claim and logs protected activity before making a local empty commit for the linked worktree. The example sets Git identity for that commit only.

```sh
LAB_REPO="${MACP_LAB:?Run the scratch setup}/repo"
OTHER_REPO="$MACP_LAB/other-repo"
lab_git init -q --template= "$LAB_REPO"
lab_git init -q --template= "$OTHER_REPO"
WORKTREE="$MACP_LAB/linked-worktree"

macp_lab active set --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" \
  --agent claude --expect-revision 0 --operator-confirmed
macp_lab repo claim --project "$LAB_REPO" --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" \
  --expect-revision 0
REPO_REV="$(macp_lab repo status --project "$LAB_REPO" --json | json_field revision)"
macp_lab repo activity --project "$LAB_REPO" --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" \
  --expect-revision "$REPO_REV" --operation 'Create scratch commit and linked worktree'
lab_git -C "$LAB_REPO" -c user.name='MACP Lab' -c user.email=macp-lab@example.invalid \
  commit --allow-empty -qm 'Start scratch exercise'
lab_git -C "$LAB_REPO" worktree add --quiet --detach "$WORKTREE"
macp_lab repo claim --project "$OTHER_REPO" --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --expect-revision 0
ACTIVE_REV="$(macp_lab active status --json | json_field revision)"
macp_lab active set --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --agent codex --expect-revision "$ACTIVE_REV" --operator-confirmed
macp_lab who --project "$WORKTREE" --as "$BUILDER_ID"
macp_lab repo status --project "$LAB_REPO" --json
macp_lab repo status --project "$WORKTREE" --json
macp_lab repo status --project "$OTHER_REPO" --json
```

The main path and linked worktree report the same `project` key and owner, Claude. Codex is the active agent and owns `other-repo`. Before its first write to the main repo, Codex asks the operator to choose a handover. For a cooperative handover, send the request to Claude's named work claimant and use `--project "$LAB_REPO"` in place of `--global` from the message exercise. The outgoing agent saves useful notes, checks for competing claims, ends other writers and accounts for pending jobs or external work. The operator confirms the transfer and recipient.

The following release represents that decision in the scratch repo. Use each newly reported revision for the next operation. After the take, Codex checks ownership and obtains its own live work claim before editing or publishing.

```sh
HANDOVER="$LAB_REPO/handover.md"
printf '%s\n' 'Scratch repo. No pending jobs. Review the retry notes before the next edit.' > "$HANDOVER"
REPO_REV="$(macp_lab repo status --project "$LAB_REPO" --json | json_field revision)"
macp_lab repo release --project "$LAB_REPO" --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" \
  --to "$BUILDER_ID" --expect-revision "$REPO_REV" --handover "$HANDOVER"
OFFER_REV="$(macp_lab repo status --project "$WORKTREE" --json | json_field revision)"
macp_lab repo take --project "$WORKTREE" --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --method cooperative --expect-revision "$OFFER_REV" --operator-confirmed
TAKEN_REV="$(macp_lab repo status --project "$LAB_REPO" --json | json_field revision)"
macp_lab repo claim --project "$LAB_REPO" --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --expect-revision "$TAKEN_REV"
macp_lab who --project "$LAB_REPO" --as "$BUILDER_ID"
macp_lab repo status --project "$OTHER_REPO" --json
```

The offer binds the exact recipient registration and lapses if that generation loses liveness. Check the reported `release` status before acting. The outgoing owner can use `repo cancel-release` with the current revision to withdraw an untaken offer. Refer to the [handover protocol](protocol.md#3-explicit-handover) for lapsed offers and competing claims.

## Choose reconstruction or direct take-over

Use `cooperative` when the current owner can release. When the operator confirms that the outgoing writers have stopped without a usable release, choose between these two audited paths.

- Use `reconstruct` when the incoming session needs to recover context. Inspect Git state and linked worktrees, last durable notes, and any jobs still capable of writing. Record findings and uncertainties in an approved project location. Pass that reference with the required `--handover`.
- Use `direct` when the operator explicitly wants the incoming agent to take ownership of the existing state. Record that choice. Pass `--handover` if there is a durable decision or notes reference.

Both methods require `--operator-confirmed`, a fresh ownership revision and the verified `--outgoing-stopped-at` time. Use UTC in `YYYY-MM-DDTHH:MM:SSZ` format. The confirmation covers writers for that repository, including external jobs. If watch alone is keeping an otherwise stopped claim live, use `--stopped-session ID` once for each exact outgoing session the operator has confirmed stopped. That option requires matching activity evidence and cannot clear a later scoped registration or non-watch write. Pause and reconcile any blocker before choosing a new confirmed cutoff. See [stopped-writer checks](protocol.md#31-taking-from-an-agent-whose-writers-have-stopped).

This exercise creates a fresh repo for each method. The lab has no outside writers. Claude ends its scratch claim before the timestamp is recorded. `sleep 1` lets the whole-second timestamp follow the just-recorded activity.

```sh
stopped_writer_lab() {
  local method repo revision cutoff notes
  method="$1"
  repo="${MACP_LAB:?Run the scratch setup}/take-$method"
  lab_git init -q --template= "$repo"
  macp_lab repo claim --project "$repo" --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" \
    --expect-revision 0
  revision="$(macp_lab repo status --project "$repo" --json | json_field revision)"
  macp_lab repo unclaim --project "$repo" --as "$REVIEWER_ID" --token "$REVIEWER_TOKEN" \
    --expect-revision "$revision"
  sleep 1
  cutoff="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  notes="$MACP_LAB/$method-handover.md"
  {
    printf '%s\n' 'Operator confirmed all outgoing writers stopped. No outside jobs in the lab.'
    lab_git -C "$repo" status --short --branch
    lab_git -C "$repo" worktree list
  } > "$notes"
  macp_lab repo take --project "$repo" --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
    --method "$method" --outgoing-stopped-at "$cutoff" --handover "$notes" \
    --expect-revision "$revision" --operator-confirmed
}
stopped_writer_lab reconstruct
stopped_writer_lab direct
```

## Handle idle mail and orphaned threads

An idle reservation stays queueable. `open --json` reports an `idle` destination and the chosen address. The same verified conversation can return and see the queued work. A retired, displaced or missing route is an orphan candidate. A different conversation using its former title cannot receive the old thread. Start with `thread orphan-status` and use the exact `history` digest it reports when acting. An idle endpoint requires explicit abandonment of that ID for the selected thread before an operator can dispose of it.

The scratch reviewer retires after two threads are opened. The builder archives one and opens a linked successor for the other. The replacement is a separate live registration, even though it uses the reviewer's former title. A successor is a fresh request and needs its own ACK. The old thread's project association is carried forward when present. Mail claims and repository work authority stay separate.

```sh
ARCHIVE_THREAD="$(macp_lab open --global --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
  --to "$REVIEWER_ID" --topic orphan-archive --body-file "$MACP_LAB/request.md")"
FOLLOWUP_THREAD="$(macp_lab open --global --as "$BUILDER_ID" --token "$BUILDER_TOKEN" \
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

For repository recovery, read the pending ID from `repo status --project DIR --json` and use `repo recover --project DIR --transaction ID --operator-confirmed` with the recorded registration. A current same-agent replacement is eligible only after the original generation loses liveness or is displaced. Active-agent recovery uses `active recover --transaction ID --operator-confirmed` and requires the recorded registration. If recovery reports unexpected bytes, pause writes in that scope and follow the protocol's reconciliation steps. [Durable transitions](protocol.md#5-durable-transitions-and-diagnostics) · [Orphaned threads](protocol.md#11-orphaned-threads)

## Troubleshoot watch and delivery

| Symptom | What to check |
| --- | --- |
| Watch reports displacement or a credential is rejected | Check `sessions` for the current canonical ID and liveness. Use the credential issued to your exact current registration. A returning verified host may have the same ID and a new token. Check authority and reclaim repositories after liveness loss. Keep credentials out of transcripts, shared notes and shell traces. |
| Several sessions have the same title | Use `sessions --json` or the ambiguity diagnostic to identify the intended canonical ID, then open with `--to ID`. Replies and ACKs use the existing thread and message filename. |
| A request appears again after rearming | An unresolved request, owed answer or unfinished close can replay at startup with `replay: true`. Reconcile by event ID and the existing thread. Check for the existing ACK or answer before publishing another. |
| A wait timed out or stopped | Run `watch --minutes 0`, handle unresolved work, then run `watch --until-event` again with the same registration. A fresh batch has exit status `0`, timeout is `124`, host exit is `4`, displacement is `1`, and runtime error is `3` when using an opt-in flag. Check the emitted event before deciding how to rearm. |
| A detached wait prints events but the agent remains idle | Keep the wait in the agent's active turn or use a host launcher that can wake it on exit. A normal wait polls every five seconds for up to 60 minutes. A host-aware launcher can use `--host-pid PID` with the verified session host and rearm after each fresh batch. `--host-pid` and `--minutes` are mutually exclusive. |

See the [watch protocol](protocol.md#86-watching) for startup replay, cursor persistence and exit statuses. When finished with the lab, unset `REVIEWER_TOKEN`, `BUILDER_TOKEN` and `NEW_REVIEWER_TOKEN` or close the scratch shell. All of the exercise data is in the private directory under `MACP_LAB`.
