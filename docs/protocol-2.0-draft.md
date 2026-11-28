# Multi-Agent Cooperation Protocol 2.0 draft

This proposal keeps MACP local to the runtime shared by Claude and Codex. It separates the agent the operator is working with from the agent authorized to write in each Git repository.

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

Illustrative CLI shapes are listed below. The authenticated mutation forms take the caller's current named registration. Repository commands discover from the current directory or an explicit `--project DIR`. Each ownership, release or active-agent mutation checks its expected revision; recovery uses the pending transaction ID.

| Command | Behavior |
| --- | --- |
| `macp who`, `macp repo status --json` | Report the relevant active agent, repository identity and owner, committed revision, live work claims and pending recovery. A read-only call creates no ownership. |
| `macp active set --agent AGENT --expect-revision R --operator-confirmed` | Change the active agent record alone. Either agent can record the operator's choice. |
| `macp repo claim --expect-revision R` | Record this registration's work claim, with atomic first ownership for an unowned repo. A live claim covers ordinary edits until it ends. |
| `macp repo release --to ADDR --expect-revision R` | Record the current owner's cooperative release and references for this repository. |
| `macp repo cancel-release --expect-revision R` | Cancel the current owner's untaken cooperative release. |
| `macp repo take --method METHOD --expect-revision R --operator-confirmed` | Commit the operator's repository-specific choice. Use the verified cooperative release or a stopped-writer cutoff, with named watch exceptions where applicable. |
| `macp repo recover --transaction ID` | Resume the scoped journal for its authorized actor role. Report any discrepancy that needs operator reconciliation. |

Seat addresses, seat routing and coordinator commands retire for new operations. Named sessions and bare-agent messaging continue. Legacy threads, including old seat-addressed messages, stay readable for manual closure. Existing 1.3 watch behavior covers one-shot batches, host identity, restart reconciliation, and generation-bound delivery cursors.

## 5. Durable transitions and diagnostics

Use the MACP root lock for short checks, preparation and publication. Repository discovery and any conversation run outside that lock. Recheck the canonical repository identity, registered actor, expected revision and evidence before staging. Normal ownership status and the checks before external actions do not take the exclusive lock. Ordinary Git and network operations run under the session's current work claim, outside the MACP lock.

A guarded mutation stages its exact preimages, actor, next revision and intended files, then publishes a durable pending record before changing guarded state. Recovery accepts only recorded preimages or intended results and completes the same journal. Unknown bytes or contradictory state cause read-only diagnostics within the affected scope. Retry of a committed operation returns its existing result at the matching revision. Active-agent revisions and repository ownership revisions advance independently. Failed checks cannot allocate ownership or overwrite evidence.

Pending authority for a repository pauses writes there. Other repos remain available for their verified owners. A pending active-agent update pauses that choice while repository ownership stays readable. Report the pending operation and any damaged evidence together when both are known. A damaged repository, registry or activity record does not make unrelated repositories read-only. If the required actor can no longer recover a prepared operation, preserve its journal for the operator to reconcile.

## 6. Migration from 1.0 or 1.3

On explicit adoption, read a stable legacy owner line, record that agent as the active agent, and retain it separately as the legacy repository owner with the migration time. Resolve any legacy in-flight switch or pending transaction before conversion. Archive the legacy roster and handover evidence for read-only reference. Retire legacy ownership writers before enabling the new commands and verify that any old background writers are accounted for.

Migration scans no repositories and creates no per-repo records. On first access to an existing repo with no record, use the legacy owner as the effective owner. A session of the other agent asks the operator to choose a handover before its first write. The legacy owner can record its own work claim under that default. The effective default is separate from the active agent and survives later global changes.

A repository whose common directory was created after migration starts unowned. Runtimes without a recorded legacy owner also start with unowned repositories. Where creation time is unavailable or unreliable, apply the conservative legacy default to an otherwise unknown repository until the operator confirms it is new. Preserve supported messages and named routing. Re-register sessions for 2.0 using repository work claims. Preserve the old global activity as legacy evidence. A migration rehearsal uses a scratch home and includes rollback or operator reconciliation for an interrupted migration.

## 7. Verification before implementation is accepted

- Resolve the same key from a main worktree, a linked worktree and their subdirectories. Distinguish a clone, a submodule and a non-repo directory. Exercise identity drift and two agents racing to make the first write.
- Change the active agent with two differently owned repositories. Confirm that the inactive agent can still write its own repo. Give one named registration work claims in two repositories. Hand over one and verify the other claim and its activity remain independent.
- Exercise conversational, reconstructed and direct handovers. Check live claims, wrong actor or target, stale revision, bad UTC, later non-watch activity, named watchers, changed registration generation and activity in a different repo. Verify a crashed session's claim clears on host loss or stale liveness without operator cleanup. Verify an untaken release can be cancelled or can lapse, notifies the outgoing owner and stays expired after the target returns.
- Interrupt each durable publication boundary for an active-agent change and a repository transfer. Verify exact recovery, no double owner, monotonic scoped revisions, and read-only diagnostics in the affected scope.
- Rehearse migration from both supported legacy layouts. Verify old evidence and threads remain readable, an existing legacy-owned repo prompts the other agent, a new repo is claimed on first authorized write, and legacy writers are retired.
- Rerun the messaging and watch tests, Ruff, strict mypy, at least 90% coverage and the macOS/Linux Python 3.10–3.14 CI matrix.
