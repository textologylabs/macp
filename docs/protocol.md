# Multi-Agent Cooperation Protocol 1.3

## 1. Purpose

MACP coordinates two coding agents using a shared local filesystem. It provides message delivery, named sessions, and a guarded transfer of write ownership. The operator decides when to transfer ownership and resolves ambiguous state.

## 2. Terms

- An **agent** is one of the two systems, identified as `claude` or `codex` in addresses.
- A **seat** is a named role with a repository and a configured approval mode for each agent.
- A **working session** is the operator-designated session for an agent and seat. A replacement needs confirmation that the previous session and its pending writers have stopped.
- The **owner** is the only agent allowed to perform ordinary workspace writes across the seats.
- A **switch** transfers ownership of all seats together. A cooperative switch has one designated coordinator on each side. When the outgoing agent and its writers have stopped, an assumed switch has only the incoming coordinator (§7.2).

## 3. Invariants

One agent owns all seats, or neither does during the ready phase. Messages and approvals never transfer ownership or grant workspace or server authority. Repositories, trackers, and other approved destinations hold lasting work. The mailbox holds coordination messages. Pause ordinary work if the seat state is missing or contradictory.

## 4. Runtime files

The runtime root is `MACP_HOME`, which defaults to `~/.macp`. Keep it outside version control. It contains:

| Path | Purpose |
| --- | --- |
| `seat` | One line recording the switch state and owner |
| `roster` | Seat, repository, and approval mode for each agent |
| `handover/<seat>.md` | Unreceived handover for that seat |
| `messages/` | Open and recently closed message threads |
| `agent-sessions/` | Registered session names and liveness |
| `state/` | Per-registration watch cursor and deadline bookkeeping |
| `activity/<agent>` | Latest authenticated registry, mailbox or switch write intent for each agent |
| `switches/control.json` | Last committed mutation revision, switch high-water mark, and current switch record |
| `switches/<n>/` | Switch manifest, frozen roster, pre-release handovers, and filing records |
| `switches/pending/` | One prepared mutation awaiting completion, if present |
| `archive/switch-<n>-abort-<k>/` | Evidence retained for an aborted or superseded switch |

Mutable files are published using a temporary file and atomic rename. Immutable messages and claims use exclusive publication. Published messages are never edited.


### 4.1. Ownership line

The one-line format is preserved. The owner is the agent named in an `owner` line. In `releasing`, that agent's designated sessions may finish release work. In `ready`, ordinary writes are paused. If a guarded transition is pending, both agents pause ordinary writes until recovery (§8), even if the seat line has already changed.

```text
owner: claude · switch 0 · since 2030-01-01T09:00:00Z
releasing: claude -> codex · switch 1 · coordinator ALPHA · since 2030-01-01T10:00:00Z
ready: claude -> codex · switch 1 · since 2030-01-01T10:15:00Z
owner: codex · switch 1 · coordinator BETA · since 2030-01-01T10:20:00Z
```

`macp seat status --json` returns the exact line without its terminating newline, the committed revision, the switch number in the line, any pending transaction ID, and the frozen seats' release states while a switch is in progress. A diagnostic accompanies fields that cannot be determined, and unknown scalar values are null. The revision advances once per committed mutation and never rolls back. Switch numbers are allocated separately. Release and assume use one greater than the persisted high-water mark, including numbers reserved by aborted switches. Restoring a previous owner after an abort cannot make an old revision or switch number reusable.

### 4.2. Handover

`macp handover write` generates the first line in UTF-8 and terminates it with one LF. For a working seat it emits:

```text
switch: 1 · seat: ALPHA · claude -> codex · status: released
```

For a seat confirmed inactive it emits:

```text
switch: 1 · seat: BETA · claude -> codex · status: no live session, confirmed by the operator at 2030-01-01T10:05:00Z
```

The date is a real UTC timestamp with whole seconds, formatted as `YYYY-MM-DDTHH:MM:SSZ`. The canonical line ends there. The writer supplies a nonempty UTF-8 Markdown body covering the branch, worktree, uncommitted changes, relevant links, outside runs and observers, decisions, open questions, reusable lessons, the next step, and test results. State when a section has no open items. Put explanatory notes in the body.

When a pre-release handover exists for that seat, the new handover appends a blank line, `## Unread from switch <n> (<from> -> <to>)` and one LF, followed by every byte after the first LF of the original handover. Do not re-encode, trim, or add a trailing newline to those bytes. The switch record stores the source digest and byte count. The new filing plan retains the inherited filing requirements under their original switch-and-seat tags. The header and body digest in the switch record bind the handover to the generated file.

### 4.3. Roster

A line has the form `ALPHA | ~/dev/project-a | claude: normal | codex: manual`. The label describes an actual, verified approval path. Test the relevant repository and protocol writes before relying on it. Approval for a server action comes from the operator for that specific action.

Release and assume require a valid, nonempty roster with unique seats, canonical project roots, and approval modes for both agents. The tool saves its exact bytes, parsed seat list and SHA-256 digest with the switch. Every subsequent release-phase check, ready, take-over and abort compares the current roster to that snapshot. A difference freezes the switch. The operator must restore the exact recorded bytes before resuming. The tool neither silently adopts a changed roster nor overwrites an external edit.

## 5. Session start and status

Read the current seat state before changing the workspace. A verified working session of the owner can act after receiving any pending handover. The non-owner and unlisted sessions read only aside from the protocol bookkeeping in §13.5. While releasing, existing owner sessions finish release work. While ready, the incoming coordinator waits for the operator to authorize takeover. Before acting on a switch notification, reread the seat line and verify its phase, direction and switch number.

`macp who` and `macp seat status --json` read the current ownership state without changing it. `who` also reports seat context for a registered address. A pending transaction, malformed or contradictory state, or roster drift during an active switch yields a read-only diagnostic. Workspace authority still depends on the operator's working-session designation.


## 6. Cooperative release

1. After the operator designates one outgoing coordinator, that coordinator reads `macp seat status --json` and runs `macp seat release --to AGENT --coordinator SEAT --expect-revision R --operator-confirmed` with the current revision and registration (§15). The command allocates the switch number, freezes the roster, snapshots existing unread handovers, and records `releasing`.
2. The coordinator messages the working seats with the switch number. Each working seat stops or accounts for its pending writers, checks its repository and outside jobs, and runs `macp handover write SEAT --switch N --body-file FILE [--filing-plan FILE] --expect-revision R`. It goes read-only once its handover is published. Record outside jobs that may continue with their identifiers and observers.
3. For an inactive seat, the operator confirms that its session and writers have stopped. The outgoing coordinator checks for pending work and uses the same write command with `--inactive-confirmed-at UTC --operator-confirmed`. A registry entry being absent or inactive does not establish that its writers have stopped.
4. The coordinator runs `macp handover check` to see all pending seats, then `macp seat ready --switch N --expect-revision R`. The ready command repeats the complete check under the shared lock. It writes `ready` only if every frozen roster seat has a valid release for that switch.

A sent message or a silent session cannot stand in for a published, checked handover.

## 7. Take-over

### 7.1. Cooperative take-over and receipt

1. After the operator designates one incoming coordinator, that coordinator reads the status and runs `macp seat take-over --switch N --coordinator SEAT --expect-revision R --operator-confirmed`. The command checks the ready phase, direction and number, the frozen roster, and every current release. It publishes incoming ownership only when all checks succeed.
2. The incoming coordinator informs the working seats. A receiving seat verifies its handover against the repository and any outside jobs. It checks for the entry's stable switch-and-seat tag before filing anything, including on retries.
3. The working seat calls `macp handover receive SEAT --switch N [--receipt-file FILE] --expect-revision R` once it has filed and verified all required results. The command validates the referenced handover and filing proofs, durably records the receipt, then removes the verified handover. A seat with an unreceived handover stays read-only for ordinary workspace work. An inactive seat keeps its handover unread.

### 7.2. Assume ownership when the outgoing agent has stopped

The operator can direct the incoming agent to take over globally when the outgoing agent is unavailable. The operator confirms that all outgoing sessions and writers have stopped, including outside jobs that could still write into the workspace. A credits limit, a silent session, or an old registry entry alone does not establish that the writers stopped. The incoming coordinator inspects the repositories and outstanding work read-only and prepares a nonempty UTF-8 Markdown body describing the observed state, evidence and gaps.

1. The incoming coordinator checks `macp seat status --json` and uses `macp seat assume --coordinator SEAT --outgoing-stopped-at UTC --body-file FILE --expect-revision R --operator-confirmed` with its named registration. `UTC` is the confirmed stop time in whole-second canonical UTC and cannot be in the future. The command accepts a stable owner line of the other agent or a cooperative `releasing` line already addressed to the caller. It refuses a pending mutation. Use normal take-over for `ready`.
2. Under the root lock and before preparing the mutation, the CLI rejects any outgoing registration that started after the confirmed time, including seatless and test-only registrations. It also rejects outgoing non-watch write activity after the confirmed time and any malformed evidence. A watcher may still scan after the confirmed time. For a registration that does, the operator can explicitly name that stopped session with repeatable `--stopped-session ADDR`. This exception requires a current-protocol named registration and a retained write-activity record for its agent. A refusal names the blocking registrations without credentials. A successful command lists the covered watchers. The operation requires no outgoing command or ACK.
3. The command freezes the roster and preimages and allocates the next switch number. It generates an inactive handover and release record for every frozen seat using the supplied body, authored by the incoming coordinator from the observed state. Each handover carries its own prior unread bytes and inherited filing requirements (§4.2). New text has no new verbatim filing plan. The switch manifest records `kind: assumed`, the confirmed time and the incoming coordinator. The journal installs these records before publishing the new stable owner and committing the revision. There is no separate release or ready phase.
4. The incoming owner receives the handover for each working seat by the same receipt procedure in §7.1. A returning outgoing session checks ownership before work, stays read-only for ordinary writes, and reports any gaps or unrecorded work to the operator through MACP.

If the outgoing agent stopped during a cooperative release, assume checks its exact frozen roster and each published release. Every already-published handover must pass the normal handover check for that switch. For the seats that never published a release, the current files must still match the saved unread baseline. Assume allocates a fresh number and archives the interrupted phase and exact handover files in the abort archive form. It carries the verified release bodies and filing plans for published seats and the original unread baseline for the remaining seats. The same journal archives the evidence, publishes the replacement handovers, and commits ownership. The superseded number remains retired.

## 8. Recovery and abort

Before replacing a coordinator or working session, the operator confirms that the previous instance and all its pending writers have stopped. Resume from the committed phase and the durable artifacts. An outdated request has no effect. An unaccounted-for seat keeps the switch in `releasing`.

After an interrupted mutation, run `macp seat status --json` and use `macp switch recover --transaction ID --operator-confirmed` for the reported pending operation. Recovery resolves only that operation, checking expected file contents before each remaining write. If renewed inactive-seat activity vetoes an uncommitted ready or take-over, recovery restores its committed preimages, records the veto and retires that transaction. The outgoing coordinator can then abort normally. Use the operator-confirmed coordinator replacement flow in §15 when a different session must take over an abandoned cooperative role.

For assume, durable publication of the prepared journal is the point of no return for the authorized transfer. Ordinary writes pause as soon as the journal is published, including any outgoing agent that returns while recovery is pending. Its bookkeeping cannot restore workspace authority. After an interruption, the incoming role completes the same journal with the same number and intended bytes. Roster drift or an unexpected file state still prevents recovery until the discrepancy is resolved. An assumed switch has no separately abortable phase.

The operator must resolve an existing pending operation before any new assume. Recovery of a cooperative operation still requires a current registration for the staged actor's agent and seat. If that role cannot complete the pending operation, preserve the journal and reconcile the runtime manually under the operator's direction.

Before take-over, the original side can cancel a switch with `macp switch abort --switch N --reason-file FILE --expect-revision R --operator-confirmed`. The operator must confirm that the release or ready phase is quiet, the incoming agent has not taken over, and the prior owner can resume. Abort archives the failed attempt before restoring the pre-release handovers and prior owner. It keeps the allocated number in the high-water mark. Once the incoming owner is committed, returning ownership requires a new switch. An incomplete transaction must be resolved before starting an abort.

## 9. Workspace and approval rules

An owner only writes the repository assigned to its verified working seat. Use both the repository's rules and host safeguards. Obtain the operator's explicit authorization for external actions. A non-owner can inspect and report on material the operator asks it to review. Posting a review externally needs separate authorization.

## 10. Outside jobs

A deployment, CI run, or scheduled job is external to a seat. Record it for the receiving session and continue observing it when appropriate.

## 11. Notes

Each agent manages its own notes. Pass applicable decisions and lessons through the handover with their source. Store lasting decisions in the approved project records.

## 12. Reviews

The operator can ask one agent to review the other's change before approval. The review identifies findings, verification, and the verdict. The operator decides when to proceed.

## 13. Messages

### 13.1. Threads and addresses

A thread is `messages/<timestamp>__<from>__<to>__<topic>/`. A message is `<timestamp>__<sender>__<sequence>.md` inside it. Filename timestamps use UTC `YYYYMMDDTHHMMSSZ`; sequence counts that sender's messages in the thread. The tool checks for collisions, including a thread recently closed and cleaned at the same timestamp, and retries in the next second if necessary. It writes and flushes `.<name>.<random>.tmp` before exclusively publishing the message. A sender never recreates a missing thread except when explicitly opening a new one.

Addresses are an agent, a seat such as `claude.ALPHA`, or a registered name such as `codex:build-reviewer`. Seats use one to eight uppercase letters or digits. Names and topics use lowercase alphanumeric components separated by hyphens, at most 40 characters. The tool lowercases titles and replaces runs of other characters with a hyphen to form the slug. A thread opened with the legacy single-hyphen convention remains readable through closure.

A bare-agent recipient must claim the thread before acknowledging or replying. An exclusive `claimed-by` file contains its address, registration token, and timestamp. Test-only sessions cannot claim. A stalled claim can be released by the initiator only after the operator confirms that the claimant and pending writers have stopped. Verify the existing claim when releasing it. A new claimant checks existing replies and lasting results before resuming.

### 13.2. Message fields

```text
From: claude:reviewer
To: codex:builder
Re: 20300101T090000Z__codex:builder__1.md
MACP: 1.2
Type: progress
Complete: false
Sent: 2030-01-01T09:05:00Z
Next-by: 2030-01-01T09:20:00Z

The targeted tests are running.
```

Use `Re: —` for the opening request. The `Type` values `request`, `question`, `answer` and `close` require `Complete: true`. An `ack` or `progress` requires `Complete: false`. A progress update supplies a UTC `Next-by` within 30 minutes. A missing `MACP` header means 1.0. A 1.3 reader accepts 1.1 and 1.2 typed messages with the same message fields. Report an untyped legacy message for manual handling. Handle messages and registry entries with a newer advertised protocol by hand. Compare numeric version components before type-specific parsing.

### 13.3. Request lifecycle and timers

1. The first message is a `request`. The initiator can send follow-up requests in the same thread.
2. The recipient acknowledges a new ask before starting work. The ACK body begins with `Received: ` and restates the ask.
3. After an ACK, send an answer or a progress update within 30 minutes. After progress, the next update or answer is due by `Next-by`.
4. Record lasting results before sending `Type: answer`. A question back is a separate `Type: question` with its own ACK and answer. The original timer pauses while that question is open and resumes for 30 minutes after its answer.
5. If an ACK is absent at five minutes, the asker records a local notice. At 30 minutes, or after a missed response deadline, the asker informs the operator.

The tool must distinguish a completed response from a question back even though both carry `Complete: true`.

### 13.4. Close and cleanup

Only the initiator closes a thread. It publishes `Type: close` with a body ending `Closed. No reply needed.` then atomically renames the folder to `<name>.closed`. The recipient cleans the closed folder after seeing the close. The initiator can clean it after 60 minutes. An interrupted close is reported to the initiator and can be completed by `clean`. Late publishing to a closed thread fails.

### 13.5. Non-owner bookkeeping

Both agents may write protocol messages, their own registry and watcher state, and the cleanup operations the protocol permits. This bookkeeping does not give ownership or authorize repository, seat, handover, or server writes. Use the configured approval path in a manual seat.

### 13.6. Watching

Scan at startup, when the operator asks to check messages, and every five seconds during an active wait. At startup or after a host restart, run `macp watch --minutes 0` for the current registration and handle unresolved work. Then run `macp watch --until-event`, handle its output, and rearm it. A host can rearm a detached wait if it can wake the agent on process exit. Codex can keep its turn active and handle output there.

An ordinary wait caps at 60 minutes and emits the timeout notice `Stopped watching messages. Type 'check messages' to resume.` Supply `--host-pid PID` when the launcher can identify a session host process. The wait binds the PID to the original process identity and effective user. It keeps watching without the time cap and emits `host-exited` if the host exits, the PID is reused, or the process identity cannot be verified. Use either a host PID or `--minutes` for one invocation.

With `--until-event` or `--host-pid`, exit status 0 means a fresh batch, 124 means timeout, 4 means the host exited, 1 means the registration was displaced, and 3 means a runtime error. Invalid arguments exit 2. Plain watch keeps its existing statuses of 0 for timeout and 1 for displacement or runtime error.

The cursor is specific to one registration generation. It persists the IDs successfully emitted to stdout without the raw registration token. A restart reads the mailbox again, so an event published between waits can still be delivered. Previously delivered replies, close notifications and deadline events keep their IDs and do not trigger the next wait. Pending requests, owed answers and unfinished local closes are replayed with `replay: true` at startup, and replay by itself does not end an `--until-event` wait. Overlapping watches for one registration serialize delivery. A zero-minute check can time out while another poll holds that registration's delivery lock. An interrupted cursor write may replay an event, so handlers use its ID and the durable protocol files to reconcile work.

### 13.7. Registry

A registry file is named `<agent>-<name-slug>`. It records `agent`, `name`, `macp`, `seat`, `project`, `started`, `last-scan`, a random registration `token`, and whether registration is `test-only`. Keep the token out of reports and use the address for routing. Refresh keeps the original `started`. A short exclusive registry lock protects updates. A lock marker older than 10 seconds can be reclaimed when the coordinating lock is free.

The newest registration wins a name. A displaced watcher stops, and a displaced token cannot publish. For seat routing, choose the active, non-test entry with the newest start time. An unresolved seat produces a conflict event. The seat router is distinct from working-session authority in §2. Registrations older than 60 minutes since their last scan are inactive. Stale records and their state can be removed after 24 hours.


## 14. Adoption checks

Before real use, verify file operations from each host and the actual approval modes. With a fresh scratch `MACP_HOME` and a scratch Git repository, register both sessions and run the messaging exchange and an ownership switch each way using the guarded commands in §§6–8. Carry an unread handover from an inactive seat across the return switch. Verify the exact carried bytes, the filed receipts, and the final scratch owner and repository. Rehearse abort from both `releasing` and `ready`. Use a separate operator decision for live adoption.

## 15. Shared CLI

Run `macp --help` for the command interface. The console tool uses Python's standard library on macOS and Linux. It manages messages, registrations and guarded switch state. Existing message commands retain their published interface.

| Command | Effect |
| --- | --- |
| `--version` | Tool and implemented protocol version |
| `who`, `sessions` | Read owner state or list registered sessions and liveness |
| `register` | Register a title and project, or refresh with its existing token |
| `open` | Publish a new thread and opening request |
| `claim`, `release-claim` | Exclusively claim or release a confirmed bare-agent claim |
| `ack`, `send` | Publish a response with an explicit reference |
| `close`, `clean` | Close as initiator, recover interrupted closes, or clean eligible files |
| `watch [--until-event] [--minutes M \| --host-pid PID]` | Stream JSON line events with stable IDs and persisted delivery. One-shot waits end after the first fresh batch. A host-bound wait ends when its host disappears. |
| `seat status`, `seat release`, `seat ready`, `seat take-over`, `seat assume` | Inspect or advance the guarded seat state |
| `handover write`, `handover check`, `handover receive` | Publish, inspect or receive a handover |
| `switch abort`, `switch recover`, `switch replace-coordinator` | Restore the prior owner or recover a guarded switch |

Publication requires a current token and the role of initiator, named or seat recipient, or current bare-agent claimant. Refuse unrelated or displaced senders. Replayed ACKs and identical sends are idempotent. The initiator's `release-claim` compares the expected token or exact legacy claim label and requires explicit operator confirmation via `--operator-confirmed`.

Watch delivery is at least once. Persist successful output for the current registration while rechecking unresolved work against the files (§13.6). An ACK clears `request`, and only `Type: answer` clears `owed`. A final answer can supersede earlier ACK and progress notices, and a missing closed folder clears `close`. Report every fresh event from the same scan before a one-shot exit. Host exit and timeout are lifecycle events. Handling and filing still follow the protocol files.

Event names are `request`, `owed`, `reply`, `close`, `untyped`, `malformed`, `version`, `no-ack-5`, `missed`, `displaced`, `seat-conflict`, `error`, `timeout`, and `host-exited`. Close events can carry `stage: unfinished`. Deadline events identify the request and the message that established the current deadline. For an untyped, malformed, or future-protocol event, read the message and handle it under the operator's rules.


### 15.1. Guarded command contract

All mutations in this section require `--as ADDR --token K` with a current, active, non-test registration. The address must identify a named session and its recorded seat must match the role required by the command. Use `--expect-revision R` from `seat status --json` for a new mutation. Recovery uses the pending transaction ID instead. Commands bound to a switch also require its explicit number. The CLI refuses a stale revision, mismatched phase, malformed data, roster drift, unauthorized actor, or a conflicting pending mutation before making a new change.

`--operator-confirmed` attests that the operator gave the required authorization to the caller. It does not authenticate the operator or replace host approvals. Session tokens distinguish current registrations. They do not prove working-session designation, prove that a writer has stopped, or permit workspace or server actions. The CLI records an actor's address, seat, and registration generation fingerprint in its private switch records. It never writes token values to stdout, archives or handovers.

| Command | Preconditions and result |
| --- | --- |
| `seat status --json` | Read-only. Reports the committed revision, exact seat line, switch number, pending transaction ID, release state for each frozen seat, and a diagnostic if the state cannot be trusted. |
| `seat release --to AGENT --coordinator SEAT --expect-revision R --operator-confirmed` | Requires a stable `owner` line and the current owner's designated coordinator for the given seat in the roster. The destination is the other agent. Allocate the next switch number and publish `releasing` with the frozen roster and baseline handovers. |
| `handover write SEAT --switch N --body-file FILE [--filing-plan FILE] --expect-revision R` | Requires `releasing` for N. Allow the outgoing designated working session for its own frozen-roster seat. With `--inactive-confirmed-at UTC --operator-confirmed`, allow only the outgoing coordinator for a seat the operator confirmed inactive. Validate post-confirmation registration activity as described below. Validate body, plan and saved predecessor before generating the header and publishing once. A different release for the same seat and switch is refused. |
| `handover check [SEAT]` | Read-only. In `releasing` or `ready`, checks one seat or every frozen seat. Reports all missing, malformed, wrong-number, wrong-direction, invalid-status, roster-drift, content-digest and conflicting-file errors. It succeeds only if all selected releases match. |
| `seat ready --switch N --expect-revision R` | Requires the recorded outgoing coordinator and the matching `releasing` phase. Repeats the complete roster, inactivity and release checks, then publishes `ready`. |
| `seat take-over --switch N --coordinator SEAT --expect-revision R --operator-confirmed` | Requires matching `ready`, a current registered session of the incoming agent, and operator designation of its coordinator seat in the frozen roster. Rechecks every release. Publishes new ownership and records the incoming coordinator. |
| `seat assume --coordinator SEAT --outgoing-stopped-at UTC --body-file FILE [--stopped-session ADDR] --expect-revision R --operator-confirmed` | Requires the other agent to be the stable owner or to be releasing to the caller, a unique working registration for SEAT, and the operator's confirmed global stop time (§7.2). Validates outgoing activity, archives an abandoned release if present, freezes the roster, and commits inactive handovers with an assumed owner in one operation. |
| `handover receive SEAT --switch N [--receipt-file FILE] --expect-revision R` | Requires a stable owner, that owner's designated working session for SEAT, and a handover addressed to that agent for N in the committed switch. Validates the filing evidence (§15.2). Durably publishes a receipt before removing only the handover it verified. |
| `switch abort --switch N --reason-file FILE --expect-revision R --operator-confirmed` | Requires matching `releasing` or `ready`, an authorized current outgoing coordinator, the frozen roster and an explicit reason. Archives the phase line and all relevant handovers, restores the prior stable owner and baseline handovers, and retires N permanently. Refuse once take-over committed. |
| `switch recover --transaction ID --operator-confirmed` | Requires the matching prepared transaction and a current registration for its authorized actor role. The operator confirms the original process and its writers stopped. Resolve only the staged operation, including a guarded pre-commit veto (§15.3). |
| `switch replace-coordinator --switch N --expect-revision R --operator-confirmed` | Requires matching `releasing` or `ready`, the outgoing agent and the same frozen coordinator seat, with no pending transaction. The operator confirms the old coordinator and its writers stopped. Records the replacement registration generation. In `ready`, this grants only the outgoing role needed to abort; it cannot take over. |

For an inactive-seat handover, the confirmation timestamp must be canonical UTC and cannot be in the future. A non-test outgoing registration for that seat may remain listed as active after the session has stopped. The operator's confirmation covers such entries. A registration started or scanned after the confirmation causes refusal. The write records the generation and last-scan value of each relevant registration, without recording its token. `handover check`, `seat ready`, and `seat take-over` reject a new generation or any subsequent scan in that seat. A disappeared stale registration does not by itself invalidate the release. If renewed activity invalidates a published release, abort and restart the switch after accounting for the session and its writers.

The watch exception applies only to assume. The CLI retains each agent's latest non-watch write intent under the registry lock before it changes registrations, publishes or cleans messages, changes claims or begins a guarded mutation. It retains that record across ordinary cleanup. Watches do not advance it. A malformed activity file is named in the diagnostics from `who`, `seat status --json` and affected writes. Its contents are retained for operator reconciliation. In a managed home with a read-only root, provision a writable `activity/` directory before enabling 1.3 writes. Retire older runtime writers before relying on this exception. The registry and activity records can observe MACP operations but cannot verify that processes outside MACP stopped.

A prepared transaction can be resumed by the same current registration or by an operator-designated replacement of the same agent and seat role after the previous writer stops. Its command, inputs and targeted switch stay fixed. Recovery preserves the staged transition and records the recovery actor. There is no general force option.

Outputs expose the resulting revision and switch number on success. A refusal exits nonzero, identifies the failed guard and avoids printing credentials. Capture the status again after a stale revision. An exact retry with the previous operation and inputs may return the existing result only while that result is still the current revision. A stale retry never publishes a new transition.

### 15.2. Filing evidence

A handover's author may supply a JSON filing plan, an array of destinations with unique IDs and expected tagged records. Omitting the plan or providing an empty array explicitly attests that no record must be filed verbatim. The receiver still files lasting points at its judgement using the stable tag `MACP switch N · SEAT` (with a fixed part identifier if needed), checks for any existing tagged record, and attests to completion by invoking `handover receive`. The tool can generate an empty-proof receipt bound to the exact handover digest when no other filing evidence is required.

When a plan is supplied, each entry names a destination, the stable tag, and the SHA-256 of the expected UTF-8 record. The tool records the plan with the handover digest. A supplied receipt binds the exact handover digest and includes proof for every required destination, including inherited plans. If a carried or legacy segment requires evidence, the empty-plan shortcut does not apply. Changing or omitting a requirement fails validation.

- For a repository file, the plan names a relative path inside the frozen roster's repository for that seat. The tool validates a complete, unique tagged Markdown record and its expected bytes in that file. It refuses path traversal, symlinks escaping the repository, missing tags, duplicates, and content mismatch. For a reproducible digest, a record begins with a line containing the exact tag only and extends through the line before the next tag or the end of the file, using the file's bytes.
- For an external issue or review, the receiver verifies the entry at the exact agreed destination through the approved service, then includes its stable locator, tag, and digest in the receipt and supplies `--external-verified`. The CLI validates the evidence against the frozen plan and records the receiver's attestation. It does not access remote services to verify or publish entries.
- A legacy unread handover may predate filing plans. Its migration or carry-forward identifies that segment explicitly. Before deletion, the receiver reviews the legacy segment, supplies a plan and matching evidence for any required entries (or explicitly records none), and supplies `--legacy-reviewed`. The CLI records that attestation and never silently treats a missing legacy plan as empty.

When supplied, the plan and receipt files use these JSON fields.

| Record | Fields |
| --- | --- |
| Plan entry | `id`, `kind` (`repo-file` or `external`), `destination` (relative path or canonical external locator), `tag`, `sha256` |
| Receipt | `switch` (integer), `seat`, `handover_sha256`, `entries` (array of proofs), and `legacy_plan` only for an imported segment without a plan |
| Proof | `id`, `tag`, `destination`, and `sha256`. The proof must match its plan entry. An external proof also requires `--external-verified`. |

A digest is 64 lowercase hexadecimal characters. Identify a plan entry by its original tag and ID, so an ID can recur for a different switch. Reject duplicate or unknown proofs. The repository root for each local proof is the one recorded when its plan was frozen. A later roster edit cannot silently redirect it.

The receipt file is separate from the worktree evidence, uses the switch and seat as its key, and is written into the switch record before deletion. On retry, the tool compares any existing receipt and the handover digest. A conflicting receipt or changed handover remains for investigation.

### 15.3. Locking, journal and compatibility

The CLI uses the same root-wide advisory lock as the registry for every guarded mutation. It acquires the lock before checking registry generation, revision, seat line, frozen roster, or handover bytes and holds it through the durable commit. Read-only status and verification use a consistent read under that lock's shared mode without creating state files. The CLI reads operator-supplied body, plan, proof, and reason files before taking the exclusive lock and validates the captured bytes while holding it. No command holds the lock while waiting for approval or performing network work. A stale marker does not permit another writer to bypass an active lock. Files must be on a local filesystem supporting the lock and same-directory atomic publication. OS permissions remain responsible for preventing edits by processes that ignore the lock.

A mutation stages its exact expected preimages and intended results in a private temporary directory under the same root. The staged manifest binds the operation, actor role, previous and next revision, switch number, and file paths and digests. Flush the prepared data before atomically publishing it at `switches/pending/`. The pending record is durable before any affected live path changes. Once pending, all ordinary work pauses. Record an absent path explicitly. For each target, a replay accepts the exact recorded before or after state and refuses an unexpected third value. Reject symlinked runtime paths and targets escaping the runtime root. Publish files via atomic replacement or exclusive creation, as appropriate, and sync the affected directories.

- Release stages the roster and baseline handovers before publishing the new phase. Ready and take-over verify their frozen artifacts before replacing the seat line.
- Assume checks the outgoing registry before publishing its journal under the registry lock. Once prepared, recovery finishes the fixed journal, even if an outgoing registration begins or scans while ordinary writers are paused. An interrupted cooperative release is archived before any handover is replaced. The new stable owner is published after all frozen metadata and inactive handovers are in place, and the committed revision comes last.
- Handover write publishes the generated handover and its matching metadata as one recoverable operation. Receive publishes the validated receipt before deleting the exact handover. Before publishing a staged receipt, recovery rechecks its local filing proof. If the receipt is already durable, recovery uses it to finish consuming the handover.
- Abort publishes the immutable archive before restoring any baseline bytes. The archive contains the exact phase line, frozen roster, every handover present at abort (or a recorded absence), and a nonempty reason with UTC time and actor. The command restores the pre-release handovers exactly, removes only files created by that switch, and restores the prior stable owner line only after the handover set is consistent. A malformed candidate can be archived without being accepted as a release. Abort archives and preserves non-roster handovers and unowned roster handovers that do not conflict with a baseline. It refuses to overwrite an unowned file with baseline bytes. Choose the first unused positive `k` while staging; the archive path is allocated once per logical abort and recovery reuses it.
- If renewed inactive-seat activity vetoes a pending ready or take-over while the control record is still its exact preimage, recovery verifies the target files are recorded preimages or intended results, durably records the veto by transaction ID, and restores only that operation's staged changes to their preimages. Its uncommitted revision is not consumed. Retries finish the same cancellation. Once the control record has committed, recovery verifies and clears the committed result instead. Roster drift and unexpected file contents still cause refusal.
- The command writes the committed control record after installing and checking the intended state. It clears the pending directory only after the commit is durable. A crash before preparing a transaction leaves the prior committed state. A crash afterwards leaves a pending operation to complete. A crash after committing and before clearing is resolved by checking the exact after-state and clearing the same pending operation.

Without guarded metadata, a valid stable legacy owner is visible as revision 0. The first authorized guarded release or assume bootstraps the control record and takes its allocation high-water mark from the legacy seat and all retained handover headers. Ordinary guarded mutations cannot start from an uninitialized in-flight switch. An old in-flight switch or an unparseable legacy handover needs manual reconciliation before adoption. Preserve valid legacy handover bytes as baseline data and flag any absent filing plans for review. Legacy status remains readable, including an inactive confirmation recorded with minute precision. A 1.2 switch manifest without a kind field describes a cooperative switch. Older binaries must be retired as switch writers before enabling the guarded commands. This specification does not itself migrate any runtime home.

### 15.4. Verification before implementation is accepted

- Exercise every refusal in §15.1, including wrong token or actor, swapped direction, stale revision or switch number, duplicates, partial release, invalid header or UTC (including trailing text), roster drift, conflicting receipt, unsafe path, and abort after take-over. Assert that a refused operation cannot advance ownership or consume a handover. Accept a stale inactive-seat registration covered by confirmation, then reject a rescan or replacement before ready or take-over. Test both a receiver-generated empty-proof receipt and refusal when an inherited proof is missing.
- Exercise both abort phases, including a pre-existing unread handover. Verify archive integrity, exact restored files, monotonic switch numbers and revisions, and harmless retries. An abort from ready must race a take-over under the same lock. Only one may win.
- Inject interruption before staging, after journal publication, between each durable write and the next, after ownership replacement, after receipt but before deletion, and before and after journal clearance. Check restart behavior for each mutation and require a read-only diagnostic on an unexpected third file state. Retain a recoverable path to abort when new inactive-seat activity vetoes a prepared ready or take-over before commit. Confirm the same activity after commit cannot roll back ownership.
- Run the complete guarded switch in both directions with a vacant seat. Compare the carried unread body byte for byte and confirm both active receipts and the final owner. Separately rehearse a failed header and a guarded recovery in a fresh scratch `MACP_HOME` with distinct test registrations, test seats, and a scratch Git repository. Both agents report their observations through that isolated mailbox.
- Exercise assume with absent and stale outgoing sessions, and reject recent or invalid registry and write activity, unsafe watch exceptions, unauthorized or wrong-role callers, invalid UTC, pending or in-progress switches, stale revisions and roster drift. Verify the journal after interruption at every durable boundary, including the read-only state of a returning outgoing agent. Verify that assume archives a partially released switch and carries its verified work under a fresh number. Rehearse an assumed switch and a cooperative return on scratch state. Verify both path orderings, inherited unread bytes and filing obligations, durable receipts and monotonically allocated numbers.
- Verify one-shot batch delivery, bounded timeout, host-PID shutdown and reuse, delivery across a gap between watches, replay of unresolved work, and new-registration displacement without reuse of the old cursor.
- Run Ruff lint and format checks, strict mypy, the existing messaging suite and the new tests with at least 90% coverage, across the existing macOS and Linux Python 3.10–3.14 CI matrix.
