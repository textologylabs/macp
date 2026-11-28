# Multi-Agent Cooperation Protocol 2.0 draft

This proposal keeps MACP local to the runtime shared by Claude and Codex. It separates the agent the operator is working with from the agent authorized to write in each Git repository.

## 1. Active agent

The active agent is a single global record. The operator can change it by directing either agent in its chat. That agent records the choice with its current named registration, the expected active-agent revision, and the operator's confirmation. There is no work transfer, repo scan, or handover when this record changes.

The active agent handles projects the operator opens and asks about a transfer when the repository has a different owner. Each repository retains its own owner until a project-specific operation changes it. An owner can continue authorized work in its repositories after a global change. Independent background projects can have different owners.

`macp who` reports the active agent and, when the current directory identifies a repository, that repository's owner and write status as separate fields. Outside a repository, a named session can still use global operations and messaging.

## 2. Repository identity and ownership

Identify the repository with Git discovery from the selected directory. Resolve the repository's Git common directory to a canonical absolute path. Linked worktrees, their subdirectories and aliases of the same path use one identity. Separate clones and submodules with different common directories have separate identities, even if they share a remote. Git discovery must establish the actual repository at the selected path. Inherited environment overrides cannot silently redirect an ownership check elsewhere.

The runtime creates an ownership record on the first authorized write in a repository. Status, registration, reading, review and read-only checks leave an unowned repository unowned. There is no roster, seat or predefined project list. A session with no discovered repository has no project ownership or handover.

Keep identity metadata in the MACP runtime. Recording ownership requires no identity file in the Git common directory. The record uses an opaque local key, the canonical common directory, and filesystem identity where available. A mismatch on a recorded directory or a recognized move requires operator reconciliation before writes resume. A move between filesystems or a copy that should retain existing ownership also needs explicit reconciliation. A separate clone is a new repository.

One agent can own any number of repositories, and each repository has at most one owning agent. Repository ownership governs edits, commits, pushes, pull request changes, tracker writes, deployments and other writes made on behalf of that repository. When an external destination has no working directory, the session identifies the repository it is acting for and checks that ownership before writing. The operator and host still control permission for external and irreversible actions. Reading, reviewing and MACP messages are open to both agents.

### 2.1. Checking and tracking writes

Before beginning a write, a session resolves the repository, checks the committed owner and revision, and records a write intent for its current named registration in that repository. Starting the first permitted write can claim an unowned repository and record the intent in one guarded operation. If two agents race to claim it, one receives authority and the other observes the committed owner.

The intent identifies the repository, ownership revision, actor, operation and start time. It stays open until the work completes or its writer has stopped and the operator reconciles it. Include subprocesses and jobs that can still cause repository, tracker or deployment writes. Ordinary writes can proceed only under the verified owner's current revision. A transfer waits for open writes to finish or for the operator to account for their stopped writers. An old timestamp or a vanished registration alone leaves an open write unresolved.

One agent can have several sessions in a repository. They follow its usual Git and collaboration rules and record their writes separately. MACP is a cooperative protocol. Host permissions and process controls protect against writers that ignore it.

## 3. Explicit handover

If the session needs to write in a repository owned by the other agent, it asks the operator for that repository and waits for the choice. The operator chooses one of three paths.

| Choice | What the incoming session does |
| --- | --- |
| Conversational handover | Find a named current session of the owning agent registered for the same repository. Ask through MACP to hand over that repository. The outgoing session verifies repository state, accounts for open writes and records a cooperative release for the named incoming registration. |
| Reconstruct from the repository | Inspect branch and worktree state, pending jobs and last recorded notes in approved project locations. Record what was found and what remains uncertain. Use the operator-confirmed stopped-writer path when there is no cooperative release. |
| Take ownership directly | Record the operator's explicit decision and use the same stopped-writer guard when there is no cooperative release. Keep the existing repository state available to the new owner. |

A cooperative release binds the repository and its current revision, the outgoing and intended incoming registrations, and any durable notes or message references. It blocks further outgoing writes for that repository until completion or operator-authorized cancellation. It needs no stopped-writer timestamp from the operator because the outgoing session actively confirms that its side finished or stopped its writers. The operator still chooses the handover and its recipient. Ambiguous registrations, outstanding writes and stale releases cause refusal.

The incoming session records ownership against the verified release or the documented operator decision using the repository's current revision. Changing the owner updates MACP records and preserves the worktree, Git refs and remote. On success the new owner can begin work within its authority. Other repositories and the active agent keep their existing state. If authority cannot be established, the session continues read-only and brings the specific issue to the operator.

Keep lasting notes in approved repositories, trackers or other designated project records. Store references and enough context to recover the transfer decision in the MACP ownership record. A conversation may use the mailbox, and a reconstructed handover may include reminders for the operator. There are no per-seat handover files or filing receipts. No session without a repository takes part in a project handover.

### 3.1. Taking from an agent whose writers have stopped

Use the read-only repository status and a canonical UTC cutoff. The operator confirms that the outgoing sessions and writers for this repository stopped by that time. MACP checks the outgoing agent's registration and non-watch activity for this repository under the same lock used to prepare the ownership transfer. It refuses malformed evidence, outstanding writes, a later outgoing registration or a later non-watch write. A future cutoff is invalid.

A scan-only refresh after the confirmed time can be covered by naming the exact outgoing registration with `--stopped-session`. It must belong to this repository and have reliable write tracking for its current generation. A new generation or non-watch write after the cutoff is still a blocker. Refusals list the relevant addresses or damaged files without credentials. Activity in a different repository cannot block this transfer. Global active-agent changes are outside repository activity.

Record non-watch intentions before changing repo-linked registrations, publishing or claiming repo-linked messages, beginning protected writes or staging ownership changes. Message activity is scoped to the actor's registered repository. A watch refreshes liveness only. Activity and open-write evidence belong to the repository and agent and survive mailbox and stale-session cleanup. An agent operating in another repository proves its authority there separately.

## 4. Runtime and command contract

Retain the shared filesystem lock, journal, named session registry, messaging and MACP 1.3 watch behavior. A registration stores the discovered repository identity or no repository, its routing name and liveness. The project is fixed for a registration generation. A project change uses a registration for the new repository. Git directories, user identifiers and tokens remain local to the runtime.

| Runtime data | Purpose |
| --- | --- |
| `active-agent.json` | Active agent, revision, time and actor. |
| `projects/<key>/ownership.json` | Local Git identity, current owner or cooperative release, revision, and decision and notes references. |
| `projects/<key>/activity/` and `projects/<key>/writes/` | Per-agent non-watch evidence and tracked writers for this repository. |
| `transactions/<scope>/pending/` | Exact journal for one active-agent or repository operation awaiting recovery. |
| `agent-sessions/`, `messages/`, `state/` | Named routing, threads, registration liveness and generation-bound watch state. |

Illustrative CLI shapes are listed below. The authenticated mutation forms take the caller's current named registration. Repository commands discover from the current directory or an explicit `--project DIR`. Each ownership, release or active-agent mutation checks its expected revision; recovery uses the pending transaction ID.

| Command | Behavior |
| --- | --- |
| `macp who`, `macp repo status --json` | Report the relevant active agent, repository identity and owner, committed revision, unresolved writes and pending recovery. A read-only call creates no ownership. |
| `macp active set --agent AGENT --expect-revision R --operator-confirmed` | Change the active agent record alone. Either agent can record the operator's choice. |
| `macp repo write-begin --expect-revision R` and `macp repo write-end --write ID` | Guard and record a write under current ownership, with atomic first claim when appropriate. Finish the specific writer and keep durable activity evidence. |
| `macp repo release --to ADDR --expect-revision R` | Record the current owner's cooperative release and references for this repository. |
| `macp repo take --method METHOD --expect-revision R --operator-confirmed` | Commit the operator's repository-specific choice. Use the verified cooperative release or a stopped-writer cutoff, with named watch exceptions where applicable. |
| `macp repo recover --transaction ID` | Resume the scoped journal for its authorized actor role. Report any discrepancy that needs operator reconciliation. |

Seat addresses, seat routing and coordinator commands retire for new operations. Named sessions and bare-agent messaging continue. Legacy threads, including old seat-addressed messages, stay readable for manual closure. Existing 1.3 watch behavior covers one-shot batches, host identity, restart reconciliation, and generation-bound delivery cursors.

## 5. Durable transitions and diagnostics

Use the MACP root lock for short checks, preparation and publication. Repository discovery and any conversation run outside that lock. Recheck the canonical repository identity, registered actor, expected revision and evidence before staging. Ordinary Git or network operations do not hold the MACP lock. Their write intents stay open for the relevant repository until the operation finishes.

A guarded mutation stages its exact preimages, actor, next revision and intended files, then publishes a durable pending record before changing guarded state. Recovery accepts only recorded preimages or intended results and completes the same journal. Unknown bytes or contradictory state cause read-only diagnostics within the affected scope. Retry of a committed operation returns its existing result at the matching revision. Active-agent revisions and repository ownership revisions advance independently. Failed checks cannot allocate ownership or overwrite evidence.

Pending authority for a repository pauses writes there. Other repos remain available for their verified owners. A pending active-agent update pauses that choice while repository ownership stays readable. Report the pending operation and any damaged evidence together when both are known. A damaged repository, registry or activity record does not make unrelated repositories read-only. If the required actor can no longer recover a prepared operation, preserve its journal for the operator to reconcile.

## 6. Migration from 1.0 or 1.3

On explicit adoption, read a stable legacy owner line and record that agent as the active agent. Resolve any legacy in-flight switch or pending transaction before conversion. Archive the legacy roster and handover evidence for read-only reference. Retire legacy ownership writers before enabling the new commands and verify that any old background writers are accounted for.

Repositories start unowned and acquire an owner on each first authorized write. Migration scans no repositories and infers no repository ownership from the old global seat. Keep messages and supported named registrations available. Re-register sessions using discovered repository identity for new project operations. New repository activity is recorded against those registrations. Preserve the old global activity as legacy evidence. A migration rehearsal uses a scratch home and includes rollback or operator reconciliation for an interrupted migration.

## 7. Verification before implementation is accepted

- Resolve the same key from a main worktree, a linked worktree and their subdirectories. Distinguish a clone, a submodule and a non-repo directory. Exercise identity drift and two agents racing to make the first write.
- Change the active agent with two differently owned repositories. Confirm that ownership and open writes stay unchanged. Transfer one repository and prove the other stays writable by its owner.
- Exercise conversational, reconstructed and direct handovers. Check outstanding writers, wrong actor or target, stale revision, bad UTC, later non-watch activity, named watchers, changed registration generation and activity in a different repo.
- Interrupt each durable publication boundary for an active-agent change and a repository transfer. Verify exact recovery, no double owner, monotonic scoped revisions, and read-only diagnostics in the affected scope.
- Rehearse migration from both supported legacy layouts. Verify old authority evidence and threads remain readable, repositories start unowned, first claims require an authorized write, and legacy writers are retired.
- Rerun the messaging and watch tests, Ruff, strict mypy, at least 90% coverage and the macOS/Linux Python 3.10–3.14 CI matrix.
