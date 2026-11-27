# Multi-Agent Cooperation Protocol 1.1

## 1. Purpose

MACP coordinates two coding agents using a shared local filesystem. It provides message delivery, named sessions, and a manual transfer of write ownership. The operator decides when to transfer ownership and resolves ambiguous state.

## 2. Terms

- An **agent** is one of the two systems, identified as `claude` or `codex` in addresses.
- A **seat** is a named role with a repository and a configured approval mode for each agent.
- A **working session** is the operator-designated session for an agent and seat. A replacement needs confirmation that the previous session and its pending writers have stopped.
- The **owner** is the only agent allowed to perform ordinary workspace writes across the seats.
- A **switch** transfers ownership. Its **coordinator** is the one session on each side the operator designates to release or take over.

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
| `state/` | Per-session token and deadline bookkeeping |

Mutable files are published using a temporary file and atomic rename. Immutable messages and claims use exclusive publication. Published messages are never edited.

### 4.1. Ownership line

The coordinator checks the expected full line before writing a new one. The operator designates one coordinator at a time, including on retries.

```text
owner: claude · switch 0 · since 2030-01-01T09:00Z
releasing: claude -> codex · switch 1 · coordinator ALPHA · since 2030-01-01T10:00Z
ready: claude -> codex · switch 1 · since 2030-01-01T10:15Z
owner: codex · switch 1 · coordinator BETA · since 2030-01-01T10:20Z
```

### 4.2. Handover

The handover begins with `switch: <n> · seat: <seat> · <old> -> <new> · status: released`, or with status `no live session, confirmed by the operator at <time>`. Include the branch, worktree, uncommitted changes, relevant issue or review links, outside runs and observers, decisions, open questions, reusable lessons, the next step, and test results. State explicitly when a section has no open items. When replacing an unread handover, preserve its body beneath an unread-switch heading.

### 4.3. Roster

Use a fixed roster during a switch. A line has the form `ALPHA | ~/dev/project-a | claude: normal | codex: manual`. The label describes an actual, verified approval path. Test the relevant repository and protocol writes before relying on it. Approval for a server action comes from the operator for that specific action.

## 5. Session start and status

Read the current seat state before changing the workspace. A verified working session of the owner can act after receiving any pending handover. The non-owner and unlisted sessions read only aside from the protocol bookkeeping in §13.5. While releasing, existing owner sessions finish release work. While ready, the incoming coordinator waits for the operator to authorize takeover. Before acting on a switch notification, reread the seat line and verify its phase, direction and switch number.

`macp who` reads the current ownership state without changing it. With a registered address it can also report seat context. Workspace authority still depends on the operator's working-session designation.

## 6. Release

1. The operator authorizes the release and names the coordinator. Increment the switch number and record `releasing`.
2. Ask each working seat to finish at a clean point, stop or account for pending writers, publish its handover and go read-only.
3. For a seat without a live session, the operator confirms that it is inactive. The coordinator checks pending work and writes the handover.
4. Verify the current switch header for every roster seat, reread the original `releasing` line, then publish `ready`.

Record outside jobs that may continue with their identifiers and who will observe them. A sent message or a silent session cannot stand in for a completed handover.

## 7. Takeover

The operator authorizes one incoming coordinator. The coordinator checks the `ready` line and all handover headers, then records the incoming owner and informs the working seats. Each receiving seat checks its handover against the actual branch, files and job status. It files any lasting entry with a stable switch-and-seat identifier before deleting the handover. A retry checks for that identifier before writing again.

## 8. Recovery

Before replacing a coordinator or working session, confirm that its previous instance and pending writes have stopped. Resume from the published phase and artifacts. Outdated switch messages have no effect. If a seat is unaccounted for, the switch remains in `releasing`.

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

A thread is `messages/<timestamp>__<from>__<to>__<topic>/`. A message is `<timestamp>__<sender>__<sequence>.md` inside it. Filename timestamps use UTC `YYYYMMDDTHHMMSSZ`; sequence counts that sender's messages in the thread. The tool checks for collisions and retries in the next second if necessary. It writes and flushes `.<name>.<random>.tmp` before exclusively publishing the message. A sender never recreates a missing thread except when explicitly opening a new one.

Addresses are an agent, a seat such as `claude.ALPHA`, or a registered name such as `codex:build-reviewer`. Seats use one to eight uppercase letters or digits. Names and topics use lowercase alphanumeric components separated by hyphens, at most 40 characters. The tool lowercases titles and replaces runs of other characters with a hyphen to form the slug. A thread opened with the legacy single-hyphen convention remains readable through closure.

A bare-agent recipient must claim the thread before acknowledging or replying. An exclusive `claimed-by` file contains its address, registration token, and timestamp. Test-only sessions cannot claim. A stalled claim can be released by the initiator only after the operator confirms that the claimant and pending writers have stopped. Verify the existing claim when releasing it. A new claimant checks existing replies and lasting results before resuming.

### 13.2. Message fields

```text
From: claude:reviewer
To: codex:builder
Re: 20300101T090000Z__codex:builder__1.md
MACP: 1.1
Type: progress
Complete: false
Sent: 2030-01-01T09:05:00Z
Next-by: 2030-01-01T09:20:00Z

The targeted tests are running.
```

Use `Re: —` for the opening request. The `Type` values `request`, `question`, `answer` and `close` require `Complete: true`. An `ack` or `progress` requires `Complete: false`. A progress update supplies a UTC `Next-by` within 30 minutes. A missing `MACP` header means 1.0. Report an untyped legacy message for manual handling. Handle messages and registry entries with a newer advertised protocol by hand. Compare numeric version components before type-specific parsing.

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

Scan at startup, when the operator asks to check messages, and every five seconds during the wait. The agent must be able to handle a reported event. A detached watcher outside a turn records changes for later unless the host can resume the agent on its output. Stop a Codex wait after 60 minutes and show `Stopped watching messages. Type 'check messages' to resume.` A host that supports waking the agent can rearm its wait.

### 13.7. Registry

A registry file is named `<agent>-<name-slug>`. It records `agent`, `name`, `macp`, `seat`, `project`, `started`, `last-scan`, a random registration `token`, and whether registration is `test-only`. Keep the token out of reports and use the address for routing. Refresh keeps the original `started`. A short exclusive registry lock protects updates. A lock marker older than 10 seconds can be reclaimed when the coordinating lock is free.

The newest registration wins a name. A displaced watcher stops, and a displaced token cannot publish. For seat routing, choose the active, non-test entry with the newest start time. An unresolved seat produces a conflict event. The seat router is distinct from working-session authority in §2. Registrations older than 60 minutes since their last scan are inactive. Stale records and their state can be removed after 24 hours.

## 14. Adoption checks

Before real use, verify file operations from each host, create a scratch roster and owner line, test the session startup instructions, and rehearse a full switch each way using a temporary `MACP_HOME`. Include a handover carried from a closed seat, a review round trip in each direction, idle delivery, claim races, an ACK and answer in one second, an interrupted close, a resumed owed answer, and expired deadlines without any incoming message. Confirm the real hosts' approval modes before adopting the protocol for live work.

## 15. Shared CLI

Run `macp --help` for the command interface. The console tool uses Python's standard library on macOS and Linux. It handles messages and the session registry. Seat and handover changes follow the manual steps in §§6–7.

| Command | Effect |
| --- | --- |
| `--version` | Tool and implemented protocol version |
| `who`, `sessions` | Read owner state or list registered sessions and liveness |
| `register` | Register a title and project, or refresh with its existing token |
| `open` | Publish a new thread and opening request |
| `claim`, `release-claim` | Exclusively claim or release a confirmed bare-agent claim |
| `ack`, `send` | Publish a response with an explicit reference |
| `close`, `clean` | Close as initiator, recover interrupted closes, or clean eligible files |
| `watch` | Stream JSON line events with stable IDs |

Publication requires a current token and the role of initiator, named or seat recipient, or current bare-agent claimant. Refuse unrelated or displaced senders. Replayed ACKs and identical sends are idempotent. The initiator's `release-claim` compares the expected token or exact legacy claim label and requires explicit operator confirmation via `--operator-confirmed`.

Watch delivery is at least once. Within a watch, emit an event ID once. After a restart, report unresolved work from the files. An ACK clears `request`, and only `Type: answer` clears `owed`. A final answer can supersede replay of earlier ACK and progress notices. A missing closed folder clears `close`. Do not persist stdout delivery as proof of action.

Event names are `request`, `owed`, `reply`, `close`, `untyped`, `malformed`, `version`, `no-ack-5`, `missed`, `displaced`, `seat-conflict`, `error`, and `timeout`. Close events can carry `stage: unfinished`. Deadline events identify the request and the message that established the current deadline. For an untyped, malformed, or future-protocol event, read the message and handle it under the operator's rules.
