# Multi-Agent Cooperation Protocol 2.2

MACP exchanges messages between Claude and Codex conversations that share a private local filesystem. For example, an agent implementing a change can send a commit to another session for critique and receive its findings in the same thread. Each session can send and receive from any working directory. The operator can continue a task in either chat using the code and tickets. Switching chats requires no protocol action.

Version 2.2 retires seats, the global active agent, repository ownership, work claims and mandatory handovers. Former ownership records stay in place as historical files. The mailbox uses the existing 2.1 wire and routing format so an existing 2.1 session keeps its address, credential, threads and cursor.

## Threads and messages

### Threads and addresses

A thread is `messages/<timestamp>__<from>__<to>__<topic>/`. A message is `<timestamp>__<sender>__<sequence>.md` inside it. Filename timestamps use UTC `YYYYMMDDTHHMMSSZ`. The sequence counts that sender's messages in the thread. The tool checks for collisions, including a thread recently closed and cleaned at the same timestamp, and retries in the next second if necessary. It writes and flushes `.<name>.<random>.tmp` before exclusively publishing the message. A sender never recreates a missing thread except when explicitly opening a new one.

An initiator uses its registered canonical ID. The destination can be a specific session or a bare agent such as `claude`. Topics use lowercase alphanumeric components separated by hyphens, up to 40 characters. Historical thread formats remain identifiable by their opening and their filenames.

A bare-agent recipient must claim the thread before acknowledging or replying. The CLI exclusively creates a `claimed-by` file with evidence of the claimant’s registration. Test-only sessions cannot claim. A stalled claim can be released by the initiator only after the operator confirms that the claimant and pending writers have stopped. Verify the existing claim when releasing it. A new claimant checks existing replies and lasting results before resuming.

### Message fields

New threads have no repository scope. An older message’s optional `Project` field is historical metadata. Message routing uses the participants and the opening.

```text
From: claude:11111111111111111111111111111111
To: codex:22222222222222222222222222222222
Re: 20300101T090000Z__codex:22222222222222222222222222222222__1.md
MACP: 2.1
Type: progress
Complete: false
Sent: 2030-01-01T09:05:00Z
Next-by: 2030-01-01T09:20:00Z

The targeted tests are running.
```

Use `Re: —` for the opening request. The `Type` values `request`, `question`, `answer` and `close` require `Complete: true`. An `ack` or `progress` requires `Complete: false`. A progress update supplies a UTC `Next-by` within 30 minutes. A missing `MACP` header means 1.0. Use historical headers and opening evidence when inspecting older mail. Report an untyped legacy message for manual handling. Handle messages and registry entries with a newer advertised protocol by hand. Compare numeric version components before type-specific parsing.

### Request lifecycle and timers

1. The first message is a `request`. The initiator can send follow-up requests in the same thread.
2. The recipient acknowledges a new ask before starting work. The ACK body begins with `Received: ` and restates the ask.
3. After an ACK, send an answer or a progress update within 30 minutes. After progress, the next update or answer is due by `Next-by`.
4. Record lasting results before sending `Type: answer`. A question back is a separate `Type: question` with its own ACK and answer. The original timer pauses while that question is open and resumes for 30 minutes after its answer.
5. If an ACK is absent at five minutes, the asker records a local notice. At 30 minutes, or after a missed response deadline, the asker informs the operator.

Use `Type` to distinguish an answer from a question back. Both carry `Complete: true`.

### Close and cleanup

Only the initiator closes a thread. It publishes `Type: close` with a body ending `Closed. No reply needed.` then atomically renames the folder to `<name>.closed`. The recipient cleans the closed folder after seeing the close. The initiator can clean it after 60 minutes. An interrupted close is reported to the initiator and can be completed by `clean`. Late publishing to a closed thread fails.

## Watching

Scan at startup, when the operator asks to check messages, and every five seconds during an active wait. At startup or after a host restart, run `macp watch --minutes 0` for the current registration and handle unresolved work. Then run `macp watch --until-event`, handle its output, and rearm it. A host can rearm a detached wait if it can wake the agent on process exit. Codex can keep its turn active and handle output there.

CLI 2.2.1 adds `watch --human` for people following events in a terminal. The default output is JSON Lines, which a launcher can also request explicitly with `watch --json`. Choose one output format per invocation. Both follow the same routing, event delivery, cursor, replay and timeout rules.

An ordinary wait caps at 60 minutes and emits the timeout notice `Stopped watching messages. Type 'check messages' to resume.` Supply `--host-pid PID` when the launcher can identify a session host process. The wait binds the PID to the original process identity and effective user. It keeps watching without the time cap and emits `host-exited` if the host exits, the PID is reused, or the process identity cannot be verified. Use either a host PID or `--minutes` for one invocation.

With `--until-event` or `--host-pid`, exit status 0 means a fresh batch, 124 means timeout, 4 means the host exited, 1 means the registration was displaced, and 3 means a runtime error. Invalid arguments exit 2. Plain watch keeps its existing statuses of 0 for timeout and 1 for displacement or runtime error.

The cursor is specific to one registration generation. It persists the IDs successfully emitted to stdout without the raw registration token. A restart reads the mailbox again, so an event published between waits can still be delivered. Previously delivered replies, close notifications and deadline events keep their IDs and do not trigger the next wait. Pending requests, owed answers and unfinished local closes are replayed with `replay: true` at startup, and replay by itself does not end an `--until-event` wait. Overlapping watches for one registration serialize delivery. A zero-minute check can time out while another poll holds that registration's delivery lock. An interrupted cursor write may replay an event, so handlers use its ID and the durable protocol files to reconcile work.

## Stable addresses and titles

A session has a canonical address `AGENT:<32 lowercase hex digits>`, a human title, and a current registration generation. The 128-bit address is its permanent routing identity. It is safe for use in current MACP filenames and public command arguments. The current credential authenticates the registration. The generation and liveness epoch distinguish interrupted sessions and stale mail claims.

| Source | ID allocation |
| --- | --- |
| Host with a verified stable conversation ID | Take the first 16 bytes of SHA-256 over a fixed `macp:session-id:v2.1` domain tag followed by the agent, provider namespace and opaque host ID. Each field is UTF-8 with a NUL boundary. Reject NUL in input. Keep the provider namespace stable across versions of its adapter. |
| Host without a verified stable conversation ID | Allocate 16 random bytes with the OS cryptographic generator. Return the ID when registering and preserve it for authenticated renewal of that registration. |

Record a permanent reservation for every allocated address. Compare the full agent, provider and opaque host binding when opening or reusing a hosted reservation. A generated value that collides with a reservation is resampled. A truncated-hash collision between different bindings is an error for operator reconciliation. Retiring a route preserves its ID reservation and the evidence needed to identify an orphan.

Keep raw provider IDs and private tokens in the local runtime. Named participants use canonical MACP addresses in routing headers, folder names and machine-readable events. Terminal views can pair a chat title with an abbreviated address. Commands that address a specific session take the full canonical ID. A public MACP ID and a caller-supplied host ID cannot authenticate a registration. Keep the current 40-character topic grammar and the historical slug validator for old addresses. Use a distinct validator for the new address.

An authenticated rename preserves the address, token, generation, liveness epoch and watch cursor. A verified reopening of the same hosted conversation after liveness loss can use its existing address with a new registration generation. The new generation gets its own token and cursor. Renewal of a verified registration does not displace its routing binding. A different conversation with the same title gets its own address. An unbound host that registers anew gets a fresh ID. Its old generated ID stays reserved and its old threads follow the [orphan procedure](#orphaned-threads).

### Registration and listing commands

| Command | Behavior |
| --- | --- |
| `macp register --as AGENT [--detect-host \| --host-session HOST] [--title TITLE] [--json]` | Register the exact verified host or allocate a generated ID. Return the canonical address and the credential privately on successful first issuance. Keep the issued credential for authenticated renewal of a live registration. |
| `macp register --as AGENT:ID --token K [--title TITLE]` | Update the authenticated registration. A title-only change preserves a live session’s credential and watch cursor. |
| `macp sessions [--json]` | List canonical address, title, agent and liveness status. Duplicate titles appear as separate rows. JSON does not contain tokens or raw provider IDs. |
| `macp threads [--closed] [--json]` | Browse mailbox thread metadata. The default list shows open threads. Add `--closed` to include closed folders still present after delivery. |

The thread list resolves participants’ titles from their current MACP reservations. Its terminal view pairs each known title with an abbreviated address. A missing title falls back to the abbreviated address, and a bare agent appears by agent name. Use `threads --json` for full addresses and exact thread names. The JSON array includes the topic, opening time, participants, current titles, state, and latest message type and time. The listing reads metadata only. Looking up a thread leaves the mailbox, watch cursor and message bodies untouched. If a header exceeds the 64 KiB overview limit, the listing reports `header-too-large` and omits its message details. The underlying message remains available to its participants.

Authenticated commands use the canonical address and token. The explicit cutover from 2.0 can authenticate its 2.0 operator through the old registration. Keeping credentials between invocations is a host or session responsibility. A manual `--host-session` value by itself must never return a live registration's token.

### Titles and addressing a new thread

Use the display title as a label. For lookup, trim outer whitespace, normalize to Unicode NFC, apply Unicode casefold, and normalize the result to NFC. Match the resulting key exactly, including interior whitespace. Reject empty titles, control characters and line breaks. Preserve the original display case. Multiple titles can share a lookup key. Human-facing diagnostics show the title and canonical address together.

```text
macp open --to codex:<ID> ...
macp open --to-title "Build review" [--to-agent codex] ...
macp open --to codex ...
```

`--to` accepts a known queueable canonical ID or the bare agent. An ID is queueable while its reservation has a verified binding that has not been retired or displaced, even when its registration is idle or stale. Title lookup uses the same queueable set, including idle IDs. `--to-title` is mutually exclusive with `--to`. An optional `--to-agent` narrows title lookup. It succeeds for exactly one eligible match. Zero matches yield a diagnostic. Multiple matches list their display titles, canonical addresses and live or idle status so the caller can use `--to`. Explicit ID routing never searches titles. A bare-agent recipient continues to use the normal mail claim path.

Opening against an idle binding queues ordinary mail and reports the destination's idle state. Keep the plain thread name on stdout for existing callers and show the idle status separately. `open --json` returns the thread name, resolved address and destination state. Idle queueing does not authenticate a recipient or renew its registration. Reading as a participant, publishing and claiming mail still require the applicable authenticated current registration and liveness checks.

Resolve the title and publish the opening in the same MACP lock interval. A title change, competing title registration or target retirement or displacement observed before publication must be accounted for in that resolution. Once published, a thread keeps its chosen ID even if the title later changes or another session takes the title. `send`, `ack` and follow-up requests use the existing thread.

### Automatic refresh

During a normal MACP command or foreground watch poll, the host adapter can look up the title for its exact bound conversation. For title addressing, the sender can consult an available local provider source for already known bindings. This lets an idle recipient's rename take effect at the next lookup when the provider exposes it locally. Publish only validated title observations.

| Provider | Verified title source |
| --- | --- |
| Codex | Use `CODEX_THREAD_ID` and the documented `CODEX_SESSION_ID` fallback for the calling Codex session. Match the exact bound ID in the local Codex index. |
| `claude-code` | Use `CLAUDE_CODE_SESSION_ID` for the calling Claude Code session. Within the verified project directory under `~/.claude/projects`, open only the exact matching transcript for that ID. Retain only the latest valid `custom-title` entry from that transcript. A lookup for another idle Claude ID uses its already verified provider, project scope and transcript binding. It does not search sibling projects or open unrelated transcripts. |

Read provider metadata outside the MACP lock. Accept a bounded snapshot tied to the known provider and exact host identity. Under the lock recheck the binding and routing eligibility. Prefer newer reliable observations and retain the saved title on a transient failure, ambiguous match, or older observation. A title lookup uses the verified observations and queueable bindings at publication. A host rename after that point is observed on a later operation.

If a provider can verify the host ID but cannot read the title, accept an explicit title for first registration and keep the last verified or explicit title thereafter. Untimed Claude title entries need a verified append history. If its transcript is replaced, use an authenticated title update to set the display label while automatic refresh remains suspended for that file generation. Give the operator a way to update that title using the existing token. If no provider ID can be verified, use the generated-ID registration path. A failed title observation never triggers re-registration. Neither title lookup nor a display-only refresh renews a peer's liveness.

## Routing storage and message wire

New folders and message files retain the 2.0 timestamp and sequence rules. The participant components use canonical IDs. Only the target may be a bare agent.

```text
messages/<timestamp>__<initiator-id>__<recipient-id-or-agent>__<topic>/
<timestamp>__<sender-id>__<sequence>.md
```

Use `MACP: 2.1` on new publications. `From` and `To` carry the routing address. `From-Title` and `To-Title` are optional, single-line display snapshots taken at publication. Omit `To-Title` for a bare agent without a verified named claimant. Retain the original snapshots when showing older messages. The header, filename and message reference establish routing. A title header cannot change any of those items. Use the supported protocol and opening evidence to recognize older threads. A 2.0 title slug made of 32 hexadecimal digits does not establish a 2.1 route. Invalid or contradictory routing evidence makes the affected item read-only and diagnosable.

For new bare-agent claims, persist canonical address, token fingerprint, liveness epoch and claim time under the existing exclusive claim operation. The live registration is checked with the supplied token before the fingerprint is written. Use canonical claim evidence or its digest for an operator-confirmed release of a stalled claim. Never ask the operator to copy a raw token from a historical `claimed-by` file. A claim from an ended generation remains unresolved until the existing authorized release or the orphan procedure accounts for it.

| Runtime location | Contract |
| --- | --- |
| `routing/ids/<agent>-<id>.json` | Durable ID reservation, full hosted binding where applicable, and live, idle, retired or displaced routing status. |
| `agent-sessions/2.1/<agent>-<id>.json` | Separate 2.1 physical slots for token, generation, liveness, and title metadata. The slot survives ordinary renames. Top-level 2.0 slots remain historical evidence after cutover. |
| `state/2.1/<agent>-<id>.json` | Separate 2.1 foreground cursor, bound to the registration generation. Fresh registration starts with an empty cursor. Earlier cursor files stay at their existing paths. |
| `routing/threads/<thread-key>.json` | Guarded orphan disposition or successor link. Key the entry by digest of the exact folder basename without `.closed`. Record the basename in the entry. |
| `routing/control.json` | The atomically published routing format marker. The marker continues to identify routing format 2.1. |

Use the existing root lock for allocation, title lookup at publication, participant checks and thread dispositions. Keep the existing shared registry lock location even with separate slots. A conflicting ID binding, malformed related record, or unsafe filesystem target fails closed. Unrelated session IDs retain their routes on a scoped failure. Continue authenticated watch polling, host loss, startup replay and generation-bound deduplication. Cursor decisions use existing durable event IDs and never use title text. Save delivery only after stdout flush.

## Orphaned threads

Report an orphan when a 2.1 thread's named route is retired, displaced, or no longer backed by a verified reservation. The ordinary 60-minute registration timeout makes a retained route idle. It remains queueable and a status or watch notice can report it as idle. Host process loss ends the registration. A retained hosted binding may still wait for the same conversation to return. Explicit route retirement makes it unavailable. A new registration under a reused title never changes an old thread's route.

An orphan report names its thread, affected side, routing ID, evidence status and historical project key if present. A normal read or watch poll does not claim, close or redirect it. Repeated polls use the same event ID for the same observed outage. A verified return of the same hosted identity can restore routing before the operator disposes of an eligible thread.

| Command | Required checks and outcome |
| --- | --- |
| `macp thread orphan-status THREAD --as ID --token K [--json]` | Show current participant IDs, idle or orphan status, liveness evidence and the exact history digest to an eligible recorded participant or its agent. A read does not change the route. |
| `macp thread orphan-close THREAD --expect-history SHA [--abandoned-id ID] --operator-confirmed --as ID --token K --reason-file FILE` | An authenticated participant or a current registration of a recorded participant's agent presents the confirmed closure. The scope, orphan evidence, opening, latest history, claims and close status must still match. Persist the actual actor and reason. Preserve the history as read-only. |
| `macp thread successor THREAD --to ID --expect-history SHA [--abandoned-id ID] --operator-confirmed --as ID --token K --body-file FILE` | A verified surviving participant opens a separate linked thread to a live ID of the unavailable participant's agent. Record both links, the verified old history and the actual sender. Preserve the old messages and mark the old thread disposed. |

An operator action uses the exact open thread and history digest, then rechecks the affected route and current participant liveness under lock before durable preparation. A participant who becomes live before preparation blocks the operation. For an idle, queueable route, require an explicit `--abandoned-id ID` identifying the endpoint the operator confirms is abandoned for this thread. This decision affects only that thread. If both sides are unavailable, allow archive closure with operator confirmation and use a separately opened thread for fresh work. A successor never inherits an old mail claim or ACK obligation. Keep normal thread privacy checks when exposing history or accepting an operator action.

Use a thread-scoped journal for orphan dispositions and successor publication. Preserve exact history evidence, intended link, new opening and actor before committing metadata. `macp thread recover THREAD --transaction ID --operator-confirmed --as ID --token K` resumes that exact journal with its recorded live registration and preimages. Keep the old archived folder and paths available for reference. After the disposition commits, returning registrations cannot publish to the old thread.

## Upgrading the runtime

### Existing 2.1 routing

Use the 2.2 CLI with the same `MACP_HOME`. The routing format marker, ID reservations, registration slots, message headers and delivery cursors still use 2.1. An open thread can continue with the existing credential. Replace old startup instructions that call `who`, select an active agent, claim repositories or request handovers. Use `sessions` to list mailbox addresses and `watch` to receive messages.

### Existing 2.0 routing

Run `macp routing status --json` with the new executable to inspect the selected home. A legacy home uses title-based destinations that cannot be safely assigned to current conversations. Close open legacy threads with the old CLI and their original participants. Complete any interrupted close, stop old watchers and publishers, and prevent their launchers from restarting against this home. Keep a current 2.0 registration and its token for the final command.

```text
macp routing migrate --expect-revision 0 --operator-confirmed --as LEGACY-ADDR --token K
```

The CLI rechecks the mailbox drain, routing evidence and old registration under lock before atomically publishing `routing/control.json`. The marker is the entire format commit. An exact retry after an interruption observes the committed marker. Missing or contradictory routing evidence requires operator reconciliation. Repository claims, releases and ownership journals are outside the routing migration and stay where they are. The migration leaves their contents untouched.

After the cutover, create fresh registrations in the 2.1 routing slots. Old credentials and cursors belong to the former format. Closed historical mail stays at its existing path. A fresh, empty home initializes on first registration. For the operational steps, see the [setup guide](setup.md).
