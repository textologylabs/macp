# Multi-Agent Cooperation Protocol 2.0

MACP runs in a shared local runtime for Claude and Codex. It separates the agent the operator is working with from the agent authorized to write in each Git repository. Desk sessions and Remote Control sessions participate when their agent process can access the same local `MACP_HOME`. Cloud sessions without access to it are outside that runtime and cannot route messages or hold work claims there.

## 1. Active agent

The active agent is a single global record. The operator can change it by directing either agent in its chat. That agent records the choice with its current named registration, the expected active-agent revision, and the operator's confirmation. There is no work transfer, repo scan, or handover when this record changes.

The active agent handles projects the operator opens and asks about a transfer when the repository has a different owner. Each repository retains its own owner until a project-specific operation changes it. An owner can continue authorized work in its repositories after a global change. Independent background projects can have different owners.

`macp who` reports the active agent and, when the current directory identifies a repository, that repository's owner and write status as separate fields. Outside a repository, a named session can still use global operations and messaging.

## 2. Repository identity and ownership

Identify the repository with Git discovery from the selected directory. Resolve the repository's Git common directory to a canonical absolute path. Linked worktrees, their subdirectories and aliases of the same path use one identity. Separate clones and submodules with different common directories have separate identities, even if they share a remote. Git discovery must establish the actual repository at the selected path. Inherited environment overrides cannot silently redirect an ownership check elsewhere.

The runtime creates a repository record on the first permitted work claim or ownership transfer. Status, registration, reading, review and read-only checks leave the effective owner unchanged. An unowned repo goes to the first authorized writer. An existing legacy repo may already have a default owner under §6. There is no roster, seat or predefined project list. A session with no discovered repository has no project ownership or handover.

Keep identity metadata in the MACP runtime. Recording ownership requires no identity file in the Git common directory. The record uses an opaque local key, the canonical common directory, and filesystem identity where available. A mismatch on a recorded directory or a recognized move requires operator reconciliation before writes resume. A move between filesystems or a copy that should retain existing ownership also needs explicit reconciliation. A separate clone is a new repository.

One agent can own any number of repositories, and each repository has at most one owning agent. Repository ownership governs edits, commits, pushes, pull request changes, tracker writes, deployments and other writes made on behalf of that repository. When an external destination has no working directory, the session identifies the repository it is acting for and checks that ownership before writing. The operator and host still control permission for external and irreversible actions. Reading, reviewing and MACP messages are open to both agents.

### 2.1. Checking ownership and claiming work

Before its first write in a repository, a session checks the committed owner and ownership revision. It records a work claim for its named registration under that revision. This can claim an unowned repository in the same guarded operation. If two agents race to claim it, one receives authority and the other sees the committed owner. Work claims are per registration and repository. Several verified sessions can work for the owning agent and follow the repository's ordinary Git and collaboration rules.

A session checks ownership again before each commit, push, pull request change, tracker update or deployment. These checks are read-only and use no exclusive lock. Record non-watch activity with the protected operation (§3.1). Ordinary edits can proceed under a current work claim without a per-file check. A session that loses its claim or observes a changed revision checks ownership again before further writes.

A claim ends for that repository when its session hands it over, de-registers, is displaced, or loses registration liveness. The watcher records host loss for the original registration generation when the bound host identity disappears. A stale registration also stops counting as a live claim. A one-shot batch or bounded watch timeout leaves the claim intact. A returning session rechecks ownership and obtains a current claim before writing. End one repo's claim independently of the others held by the same registration.

A transfer checks the live claims for the target repository with the evidence in §3. Long-running outside work such as CI, deployments or scheduled jobs belongs in the project notes, with the process or run and who can observe it. The operator's stopped-writer confirmation covers processes that could still write in the repository or its external destinations. MACP is a cooperative protocol. Host permissions and process controls protect against writers that ignore it.

## 3. Explicit handover

If the session needs to write in a repository owned by the other agent, it asks the operator for that repository and waits for the choice. The operator chooses one of three paths.

| Choice | What the incoming session does |
| --- | --- |
| Conversational handover | Find a named current session of the owning agent via its work claim in the same repository. Ask through MACP to hand over that repository. The outgoing session verifies the work, accounts for its side's writers and records a cooperative release for the named incoming registration. |
| Reconstruct from the repository | Inspect branch and worktree state, pending jobs and last recorded notes in approved project locations. Record what was found and what remains uncertain. Use the operator-confirmed stopped-writer path when there is no cooperative release. |
| Take ownership directly | Record the operator's explicit decision and use the same stopped-writer guard when there is no cooperative release. Keep the existing repository state available to the new owner. |

A cooperative release binds the repository and its current revision, the outgoing and intended incoming registration generations, and any durable notes or message references. The outgoing side ends its claims to that repository and confirms its writers have stopped. The release blocks outgoing writes while the named incoming registration remains eligible. This cooperative path needs no operator-supplied stop timestamp. The operator still chooses the handover and its recipient. Ambiguous registrations, live competing claims and stale releases cause refusal.

The outgoing owner can cancel its own untaken release against the current repository revision. A release also lapses when the named incoming generation goes stale, is displaced, or loses its bound host. The outgoing session receives a scoped watch notification. Read-only status shows that the release lapsed. The next guarded mutation records its expiry before authorizing further work. Before refreshing a registration, check its previous liveness and retain any lapse it caused. Refresh or re-registration after lapse cannot revive the release. A take and a cancel compete under the same lock and revision so only one can succeed.

The incoming session records ownership against the verified release or the documented operator decision using the repository's current revision. Changing the owner updates MACP records and preserves the worktree, Git refs and remote. On success the new owner can begin work within its authority. Other repositories and the active agent keep their existing state. If authority cannot be established, the session continues read-only and brings the specific issue to the operator.

Keep lasting notes in approved repositories, trackers or other designated project records. Store references and enough context to recover the transfer decision in the MACP ownership record. A conversation may use the mailbox, and a reconstructed handover may include reminders for the operator. There are no per-seat handover files or filing receipts. No session without a repository takes part in a project handover.

### 3.1. Taking from an agent whose writers have stopped

Use the read-only repository status and a canonical UTC cutoff. The operator confirms that the outgoing sessions and writers for this repository stopped by that time. MACP checks the outgoing agent's registration and non-watch activity for this repository under the same lock used to prepare the ownership transfer. It refuses malformed evidence, a live outgoing work claim that has not been explicitly covered, a later outgoing registration for the repo or a later non-watch write. A future cutoff is invalid.

A live claim kept fresh by watch scans can be covered by naming the exact outgoing registration with `--stopped-session` after the operator confirms that the session and its writers for this repo have stopped. The claim must belong to this repository and have reliable activity evidence for its current generation. A new generation or non-watch write after the cutoff is still a blocker. Refusals list the relevant addresses or damaged files without credentials. Activity in a different repository cannot block this transfer. Global active-agent changes are outside repository activity.

Record non-watch activity for each registration and repository before claiming work, publishing or claiming repository-linked messages, publishing protected changes or staging ownership changes. A named session can claim work in several repositories. Attribute each operation to its explicit or discovered repository, using the thread's repository for linked messages. A global message stays global. A watch refreshes registration liveness and reports host loss or release lapse without recording project write activity. Retain scoped evidence across mailbox and stale-session cleanup.

## 4. Runtime and command contract

Retain the shared filesystem lock, journal, named session registry, messaging and MACP 1.3 watch behavior. A registration stores its routing name, generation and liveness. Its repository set is derived from the live work claims for that generation. The set grows as the session takes on work and loses entries as its claims end. It keeps the same name when it works in another repository. A handover removes only the affected claim. Repository-linked threads record their repository key for routing and activity checks. Git directories, user identifiers and tokens remain local to the runtime.

| Runtime data | Purpose |
| --- | --- |
| `active-agent.json` | Active agent, revision, time and actor. |
| `projects/<key>/ownership.json` | Local Git identity, current owner or cooperative release, revision, and decision and notes references. |
| `projects/<key>/activity/` and `projects/<key>/claims/` | Non-watch activity and live work claims scoped to one repository and registration generation. |
| `transactions/<scope>/pending/` | Exact journal for one active-agent or repository operation awaiting recovery. |
| `agent-sessions/`, `messages/`, `state/` | Named routing, threads, registration liveness and generation-bound watch state. |

The authenticated mutation forms use `--as ADDR --token K` for the caller's current named registration. Repository commands discover from the current directory or an explicit `--project DIR`. Each ownership, release or active-agent mutation checks its expected revision; recovery uses the pending transaction ID.

| Command | Behavior |
| --- | --- |
| `macp who`, `macp repo status --json` | Report the relevant active agent, repository identity and owner, committed revision, live work claims and pending recovery. A read-only call creates no ownership. |
| `macp active set --agent AGENT --expect-revision R --operator-confirmed` | Change the active agent record alone. Either agent can record the operator's choice. |
| `macp repo claim --expect-revision R` | Record this registration's work claim, with atomic first ownership for an unowned repo. A live claim covers ordinary edits until it ends. |
| `macp repo unclaim --expect-revision R` | End this generation's work claim in this repository. |
| `macp repo activity --expect-revision R [--operation TEXT]` | Record publication activity for a protected operation under a current work claim. |
| `macp repo release --to ADDR --expect-revision R [--handover REF]` | Record the current owner's cooperative release and references for this repository. |
| `macp repo cancel-release --expect-revision R` | Cancel the current owner's untaken cooperative release. |
| `macp repo take --method METHOD --expect-revision R --operator-confirmed` | Commit the operator's repository-specific choice. Use the verified cooperative release or a stopped-writer cutoff, with named watch exceptions where applicable. |
| `macp repo recover --transaction ID --operator-confirmed` | Resume the scoped journal with its recorded registration or an eligible live replacement of the same agent. |
| `macp active recover --transaction ID --operator-confirmed` | Resume the active-agent or migration journal. |
| `macp migrate --expect-revision 0 --operator-confirmed` | Adopt a stable 1.x runtime after accounting for its legacy writers. |

Seat addresses, seat routing and coordinator commands retire for new operations. Named sessions and bare-agent messaging continue. Legacy threads, including old seat-addressed messages, stay readable for manual closure. Existing 1.3 watch behavior covers one-shot batches, host identity, restart reconciliation, and generation-bound delivery cursors.

## 5. Durable transitions and diagnostics

Use the MACP root lock for short checks, preparation and publication. Repository discovery and any conversation run outside that lock. Recheck the canonical repository identity, registered actor, expected revision and evidence before staging. Normal ownership status and the checks before external actions do not take the exclusive lock. Ordinary Git and network operations run under the session's current work claim, outside the MACP lock.

A guarded mutation stages its exact preimages, actor, next revision and intended files, then publishes a durable pending record before changing guarded state. Recovery accepts only recorded preimages or intended results and completes the same journal. Unknown bytes or contradictory state cause read-only diagnostics within the affected scope. Retry of a committed operation returns its existing result at the matching revision. Active-agent revisions and repository ownership revisions advance independently. Failed checks cannot allocate ownership or overwrite evidence.

Pending authority for a repository pauses writes there. Other repos remain available for their verified owners. A pending active-agent update pauses that choice while repository ownership stays readable. Report the pending operation and any damaged evidence together when both are known. A damaged repository, registry or activity record does not make unrelated repositories read-only.

A live recorded registration can recover its own repository journal. Once that registration generation has ended, expired, or been displaced, another current live registration of the same agent can run `macp repo recover --transaction ID --operator-confirmed` for that repository. This applies the transaction exactly as prepared and keeps the original actor in the journal and completion receipt. Active-agent and migration recovery still require the recorded registration.

If recovery reports an unexpected file state, pause writers in the affected scope. Save a private copy of its pending journal and the affected files. Use the diagnostic to identify the mismatched file. Restore only a preimage or intended result verified against the journal and a trusted backup, then retry the same transaction. Preserve the journal and keep the scope paused if the bytes cannot be verified.

## 6. Migration from 1.0 or 1.3

On explicit adoption, read a stable legacy owner line, record that agent as the active agent, and retain it separately as the legacy repository owner with the migration time. Resolve any legacy in-flight switch or pending transaction before conversion. Archive the legacy roster and handover evidence for read-only reference. Retire legacy ownership writers before enabling the new commands and verify that any old background writers are accounted for.

Migration scans no repositories and creates no per-repo records. On first access to an existing repo with no record, use the legacy owner as the effective owner. A session of the other agent asks the operator to choose a handover before its first write. The legacy owner can record its own work claim under that default. The effective default is separate from the active agent and survives later global changes.

A repository whose common directory was created after migration starts unowned. Runtimes without a recorded legacy owner also start with unowned repositories. Where creation time is unavailable or unreliable, apply the conservative legacy default to an otherwise unknown repository until the operator confirms it is new. Preserve supported messages and named routing. Re-register sessions for 2.0 using repository work claims. Preserve the old global activity as legacy evidence. A migration rehearsal uses a scratch home and includes rollback or operator reconciliation for an interrupted migration.

## 7. Verification before implementation is accepted

- Resolve the same key from a main worktree, a linked worktree and their subdirectories. Distinguish a clone, a submodule and a non-repo directory. Exercise identity drift and two agents racing to make the first write.
- Change the active agent with two differently owned repositories. Confirm that the inactive agent can still write its own repo. Give one named registration work claims in two repositories. Hand over one and verify the other claim and its activity remain independent.
- Exercise conversational, reconstructed and direct handovers. Check live claims, wrong actor or target, stale revision, bad UTC, later non-watch activity, named watchers, changed registration generation and activity in a different repo. Verify a crashed session's claim clears on host loss or stale liveness without operator cleanup. Verify an untaken release can be cancelled or can lapse, notifies the outgoing owner and stays expired after the target returns.
- Interrupt each durable publication boundary for an active-agent change and a repository transfer. Verify exact recovery, no double owner, monotonic scoped revisions, and read-only diagnostics in the affected scope. Verify that a replacement can recover only after the original registration loses liveness, and that symlinked guarded directories are refused.
- Rehearse migration from both supported legacy layouts. Verify old evidence and threads remain readable, an existing legacy-owned repo prompts the other agent, a new repo is claimed on first authorized write, and legacy writers are retired.
- Rename a host-bound session with an open thread and live repository claims. Verify both addresses, cursor continuity, stopped-writer evidence, collisions, stale aliases and an independent name with no host ID. Verify auto-registration uses the exact calling thread in the local index.
- Rerun the messaging and watch tests, Ruff, strict mypy, at least 90% coverage and the macOS/Linux Python 3.10–3.14 CI matrix.

## 8. Messaging and watching

### 8.1. Threads and addresses

A thread is `messages/<timestamp>__<from>__<to>__<topic>/`. A message is `<timestamp>__<sender>__<sequence>.md` inside it. Filename timestamps use UTC `YYYYMMDDTHHMMSSZ`; sequence counts that sender's messages in the thread. The tool checks for collisions, including a thread recently closed and cleaned at the same timestamp, and retries in the next second if necessary. It writes and flushes `.<name>.<random>.tmp` before exclusively publishing the message. A sender never recreates a missing thread except when explicitly opening a new one.

New thread addresses are an agent such as `claude` or a registered name such as `codex:build-reviewer`. Names and topics use lowercase alphanumeric components separated by hyphens, at most 40 characters. The tool lowercases titles and replaces runs of other characters with a hyphen to form the slug. Threads in the legacy single-hyphen format and stored seat-addressed threads stay readable. For manual closure of a historical seat thread, use a current registration of the original initiating agent and `close --operator-confirmed`.

A bare-agent recipient must claim the thread before acknowledging or replying. An exclusive `claimed-by` file contains its address, registration token, and timestamp. Test-only sessions cannot claim. A stalled claim can be released by the initiator only after the operator confirms that the claimant and pending writers have stopped. Verify the existing claim when releasing it. A new claimant checks existing replies and lasting results before resuming.

### 8.2. Message fields

`macp open` associates the thread with its discovered repository or the repository named by `--project DIR`. Its opening message records `Project: KEY` using the runtime's repository key. `--global` opens an unscoped thread. Reply and claim commands use the stored project association for activity checks. A global thread has no project activity.

```text
From: claude:reviewer
To: codex:builder
Re: 20300101T090000Z__codex:builder__1.md
MACP: 2.0
Type: progress
Complete: false
Sent: 2030-01-01T09:05:00Z
Next-by: 2030-01-01T09:20:00Z

The targeted tests are running.
```

Use `Re: —` for the opening request. The `Type` values `request`, `question`, `answer` and `close` require `Complete: true`. An `ack` or `progress` requires `Complete: false`. A progress update supplies a UTC `Next-by` within 30 minutes. A missing `MACP` header means 1.0. A 2.0 reader accepts 1.x typed messages with the same message fields. Report an untyped legacy message for manual handling. Handle messages and registry entries with a newer advertised protocol by hand. Compare numeric version components before type-specific parsing.

### 8.3. Request lifecycle and timers

1. The first message is a `request`. The initiator can send follow-up requests in the same thread.
2. The recipient acknowledges a new ask before starting work. The ACK body begins with `Received: ` and restates the ask.
3. After an ACK, send an answer or a progress update within 30 minutes. After progress, the next update or answer is due by `Next-by`.
4. Record lasting results before sending `Type: answer`. A question back is a separate `Type: question` with its own ACK and answer. The original timer pauses while that question is open and resumes for 30 minutes after its answer.
5. If an ACK is absent at five minutes, the asker records a local notice. At 30 minutes, or after a missed response deadline, the asker informs the operator.

The tool must distinguish a completed response from a question back even though both carry `Complete: true`.

### 8.4. Close and cleanup

Only the initiator closes a thread. It publishes `Type: close` with a body ending `Closed. No reply needed.` then atomically renames the folder to `<name>.closed`. The recipient cleans the closed folder after seeing the close. The initiator can clean it after 60 minutes. An interrupted close is reported to the initiator and can be completed by `clean`. Late publishing to a closed thread fails.

### 8.5. Non-owner bookkeeping

Both agents may write protocol messages, maintain their registry and watcher state, and clean eligible threads. Repository ownership and host permissions govern project writes separately.

### 8.6. Watching

Scan at startup, when the operator asks to check messages, and every five seconds during an active wait. At startup or after a host restart, run `macp watch --minutes 0` for the current registration and handle unresolved work. Then run `macp watch --until-event`, handle its output, and rearm it. A host can rearm a detached wait if it can wake the agent on process exit. Codex can keep its turn active and handle output there.

An ordinary wait caps at 60 minutes and emits the timeout notice `Stopped watching messages. Type 'check messages' to resume.` Supply `--host-pid PID` when the launcher can identify a session host process. The wait binds the PID to the original process identity and effective user. It keeps watching without the time cap and emits `host-exited` if the host exits, the PID is reused, or the process identity cannot be verified. Use either a host PID or `--minutes` for one invocation.

With `--until-event` or `--host-pid`, exit status 0 means a fresh batch, 124 means timeout, 4 means the host exited, 1 means the registration was displaced, and 3 means a runtime error. Invalid arguments exit 2. Plain watch keeps its existing statuses of 0 for timeout and 1 for displacement or runtime error.

The cursor is specific to one registration generation. It persists the IDs successfully emitted to stdout without the raw registration token. A restart reads the mailbox again, so an event published between waits can still be delivered. Previously delivered replies, close notifications and deadline events keep their IDs and do not trigger the next wait. Pending requests, owed answers and unfinished local closes are replayed with `replay: true` at startup, and replay by itself does not end an `--until-event` wait. Overlapping watches for one registration serialize delivery. A zero-minute check can time out while another poll holds that registration's delivery lock. An interrupted cursor write may replay an event, so handlers use its ID and the durable protocol files to reconcile work.

Repository release or claim loss can add a scoped watch event alongside ordinary messages. Handling a project event still requires checking the repository's committed status before writing.

### 8.7. Registry

A registry file uses the agent and name slug. Keep each token private. A same-token refresh keeps its original start time and marks any interruption in liveness before updating the last scan. Refresh does not record repository activity. An optional `host-session` field stores an opaque identity locally. Route messages using registered names. A newer registration displaces the old generation. `macp unregister` ends the current registration and its claims. An expired or displaced generation cannot take ownership on an old cooperative release.

Use `macp register --as ADDR --title TITLE [--project DIR] [--host-session ID]` to register. Registering a different name for a live registration of the same agent and host identity updates its primary name and keeps the old name as an alias. The token, original start, liveness generation, work claims, activity and watcher cursor carry over. This metadata change does not count as project activity. A proposed name held by another live registration is refused. A stale, displaced or retired registration no longer exposes its aliases. A new name supplied without a host identity follows ordinary registration rules.

On a Codex host that exposes local thread metadata, `macp register --as codex --detect-host --json` reads the calling `CODEX_THREAD_ID`, or `CODEX_SESSION_ID` when the thread ID is absent. It selects the latest matching name in the local Codex `session_index.jsonl`. The opt-in JSON response includes the name to use for routing and its private token. An explicit `--title` can supply a missing index title. For a host without an ID in its tool environment, use an explicit title and, when available, a verified `--host-session` value. A discovered Git repository can give the session initial routing context. Repository work claims are added when authorized work begins. A session can communicate by name with or without a discovered repo.
