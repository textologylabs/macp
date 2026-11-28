# MACP 2.1 draft — Stable session IDs

This proposal separates stable session identity from human titles and handles threads left behind by unavailable participants. The MACP 2.0 active agent, repository ownership, work claims, handover, and recovery rules continue to apply. This draft is for Claude's review before implementation.

## 1. Address and registration

A session has a canonical address `AGENT:<32 lowercase hex digits>`, a human title, and a current registration generation. The 128-bit address is its permanent routing identity. It is safe for use in current MACP filenames and public command arguments. The generation, private registration token, and liveness epoch establish the authority described in MACP 2.0.

| Source | ID allocation |
| --- | --- |
| Host with a verified stable conversation ID | Take the first 16 bytes of SHA-256 over a fixed `macp:session-id:v2.1` domain tag followed by the agent, provider namespace and opaque host ID. Each field is UTF-8 with a NUL boundary. Reject NUL in input. Keep the provider namespace stable across versions of its adapter. |
| Host without a verified stable conversation ID | Allocate 16 random bytes with the OS cryptographic generator. Return the ID when registering and preserve it for authenticated renewal of that registration. |

Record a permanent reservation for every allocated address. Compare the full agent, provider and opaque host binding when opening or reusing a hosted reservation. A generated value that collides with a reservation is resampled. A truncated-hash collision between different bindings is an error for operator reconciliation. Retiring a route preserves its ID reservation and the evidence needed to identify an orphan.

Keep raw provider IDs and private tokens in the local runtime. Put only canonical MACP addresses in message headers, folder names, event output, and regular session listings. A public MACP ID and a caller-supplied host ID confer no credential or repository authority. Keep the current 40-character topic grammar and the historical slug validator for old addresses. Use a distinct validator for the new address.

An authenticated rename preserves the address, token, generation, liveness epoch, work claims, activity, and watch cursor. A verified reopening of the same hosted conversation after liveness loss can use its existing address with a new registration generation. The new generation gets its own token and cursor and must obtain current work claims. Renewal of a verified registration does not displace its routing binding. A different conversation with the same title gets its own address. An unbound host that registers anew gets a fresh ID. Its old generated ID stays reserved and its old threads follow §4.

### Registration and listing commands

| Command | Behavior |
| --- | --- |
| `macp register --as AGENT [--detect-host \| --host-session HOST] [--title TITLE] [--project DIR] [--json]` | Register the exact verified host or allocate a generated ID. Return the canonical address and the credential privately on successful first issuance. An existing live registration requires its existing credential or a separately reviewed authenticated host continuation. |
| `macp register --as AGENT:ID --token K [--title TITLE]` | Update the authenticated registration. A title-only change leaves repository activity and the liveness epoch intact. Renewal after a liveness discontinuity follows the 2.0 epoch rules. |
| `macp sessions [--json]` | List canonical address, title, agent and liveness status. Duplicate titles appear as separate rows. JSON does not contain tokens or raw provider IDs. |

Authenticated commands use the canonical address and token. The explicit cutover in §5 can authenticate its 2.0 operator through the old registration. Keeping credentials between invocations is a host or session responsibility. A manual `--host-session` value by itself must never return a live registration's token.

## 2. Titles and addressing a new thread

Use the display title as a label. For lookup, trim outer whitespace, normalize to Unicode NFC, apply Unicode casefold, and normalize the result to NFC. Match the resulting key exactly, including interior whitespace. Reject empty titles, control characters and line breaks. Preserve the original display case. Multiple titles can share a lookup key. Human-facing diagnostics show the title and canonical address together.

```text
macp open --to codex:<ID> ...
macp open --to-title "Build review" [--to-agent codex] ...
macp open --to codex ...
```

`--to` accepts a known queueable canonical ID or the bare agent. An ID is queueable while its reservation has a verified binding that has not been retired or displaced, even when its registration is idle or stale. Title lookup uses the same queueable set, including idle IDs. `--to-title` is mutually exclusive with `--to`. An optional `--to-agent` narrows title lookup. It succeeds for exactly one eligible match. Zero matches yield a diagnostic. Multiple matches list their display titles, canonical addresses and live or idle status so the caller can use `--to`. Explicit ID routing never searches titles. A bare-agent recipient continues to use the normal mail claim path.

Opening against an idle binding queues ordinary mail and reports the destination's idle state. Keep the plain thread name on stdout for existing callers and show the idle status separately. `open --json` returns the thread name, resolved address and destination state. Idle queueing does not authenticate a recipient or renew its registration. Reading as a participant, publishing, claiming mail and exercising repository authority still require the applicable authenticated current registration and liveness checks.

Resolve the title and publish the opening in the same MACP lock interval. A title change, competing title registration or target retirement or displacement observed before publication must be accounted for in that resolution. Once published, a thread keeps its chosen ID even if the title later changes or another session takes the title. `send`, `ack` and follow-up requests use the existing thread. Repository commands that name a session, including `repo release --to` and `--stopped-session`, use the canonical address and verify the live registration, generation or scoped evidence required by 2.0.

### Automatic refresh

During a normal MACP command or foreground watch poll, the host adapter can look up the title for its exact bound conversation. For title addressing, the sender can consult an available local provider source for already known bindings. This lets an idle recipient's rename take effect at the next lookup when the provider exposes it locally. Publish only validated title observations.

| Provider | Verified title source |
| --- | --- |
| Codex | Use `CODEX_THREAD_ID` and the documented `CODEX_SESSION_ID` fallback for the calling Codex session. Match the exact bound ID in the local Codex index. |
| `claude-code` | Use `CLAUDE_CODE_SESSION_ID` for the calling Claude Code session. Within the verified project directory under `~/.claude/projects`, open only the exact matching transcript for that ID. Retain only the latest valid `custom-title` entry from that transcript. A lookup for another idle Claude ID uses its already verified provider, project scope and transcript binding. It does not search sibling projects or open unrelated transcripts. |

Read provider metadata outside the MACP lock. Accept a bounded snapshot tied to the known provider and exact host identity. Under the lock recheck the binding and routing eligibility. Prefer newer reliable observations and retain the saved title on a transient failure, ambiguous match, or older observation. A title lookup uses the verified observations and queueable bindings at publication. A host rename after that point is observed on a later operation.

If a provider can verify the host ID but cannot read the title, accept an explicit title for first registration and keep the last verified or explicit title thereafter. Give the operator a way to update that title using the existing token. If no provider ID can be verified, use the generated-ID registration path. A failed title observation never triggers re-registration. Neither title lookup nor a display-only refresh renews a peer's liveness or records a project write.

## 3. Storage and message wire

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
| `routing/control.json` | The atomically published routing format marker. Active-agent, repository and thread journals keep their own scopes. |

Use the existing root lock for allocation, title lookup at publication, participant checks and thread dispositions. Keep the existing shared registry lock location even with separate slots. A conflicting ID binding, malformed related record, or unsafe filesystem target fails closed. Unrelated session IDs retain their routes on a scoped failure. Continue authenticated watch polling, host loss, startup replay and generation-bound deduplication. Cursor decisions use existing durable event IDs and never use title text. Save delivery only after stdout flush.

Preserve 2.0 repository records and receipts byte for byte at cutover. New actors store the canonical address. Recognize old stored addresses as historical evidence for audits, liveness checks and stopped-writer checks. Authority still depends on the agent, generation and liveness epoch. A fresh 2.1 registration cannot revive an expired 2.0 offer or claim. The existing same-agent replacement rule continues to apply to repository recovery, within the exact repository and transaction scope.

## 4. Orphaned threads

Report an orphan when a 2.1 thread's named route is retired, displaced, or no longer backed by a verified reservation. The ordinary 60-minute registration timeout makes a retained route idle. It remains queueable and a status or watch notice can report it as idle. Host process loss ends the registration and its authority. A retained hosted binding may still wait for the same conversation to return. Explicit route retirement makes it unavailable. A new registration under a reused title never changes an old thread's route.

An orphan report names its thread, affected side, routing ID, evidence status and project key if present. A normal read or watch poll does not claim, close or redirect it. Repeated polls use the same event ID for the same observed outage. A verified return of the same hosted identity can restore routing before the operator disposes of an eligible thread.

| Command | Required checks and outcome |
| --- | --- |
| `macp thread orphan-status THREAD --as ID --token K [--json]` | Show current participant IDs, idle or orphan status, liveness evidence and the exact history digest to an eligible recorded participant or its agent. A read does not change the route. |
| `macp thread orphan-close THREAD --expect-history SHA [--abandoned-id ID] --operator-confirmed --as ID --token K --reason-file FILE` | An authenticated participant or a current registration of a recorded participant's agent presents the confirmed closure. The scope, orphan evidence, opening, latest history, claims and close status must still match. Persist the actual actor and reason. Preserve the history as read-only. |
| `macp thread successor THREAD --to ID --expect-history SHA [--abandoned-id ID] --operator-confirmed --as ID --token K --body-file FILE` | A verified surviving participant opens a separate linked thread to a live ID of the unavailable participant's agent. Record both links, the verified old history and the actual sender. Carry the existing repository association. Preserve the old messages and mark the old thread disposed. |

An operator action uses the exact open thread and history digest, then rechecks the affected route and current participant liveness under lock before durable preparation. A participant who becomes live before preparation blocks the operation. For an idle, queueable route, require an explicit `--abandoned-id ID` identifying the endpoint the operator confirms is abandoned for this thread. This decision affects only that thread. If both sides are unavailable, allow archive closure with operator confirmation and use a separately opened thread for fresh work. A successor never inherits an old mail claim, ACK obligation, repository work claim or authority. Keep normal thread privacy checks when exposing history or accepting an operator action.

Use a thread-scoped journal for orphan dispositions and successor publication. Preserve exact history evidence, intended link, new opening and actor before committing metadata. `macp thread recover THREAD --transaction ID --operator-confirmed --as ID --token K` resumes that exact journal with its recorded live registration and preimages. Keep the old archived folder and paths available for reference. After the disposition commits, returning registrations cannot publish to the old thread.

## 5. Drain and cut over from 2.0

Use `macp routing status --json` for a read-only inventory of the selected runtime. List all open 2.0 threads by their exact folder names, including older open formats retained by that runtime. List live work claims, in-flight authority and any damaged evidence that prevents verification. Closed 2.0 history stays in its existing folders. The inventory neither assigns an ID to a title slot nor changes a registration or cursor.

1. Close remaining 2.0 mail using the 2.0 participant and operator rules. Complete any interrupted close. A 2.0 opening may target an unregistered title and has no recipient generation evidence. Drain mail before changing formats so any ambiguous old title stays outside 2.1 routing.
2. End live work claims using the existing 2.0 commands. Complete or cancel eligible outstanding cooperative releases. Resolve every pending authority transaction before changing registration generations. Recover pending active-agent or legacy migration operations through the exact recorded 2.0 registration. Resolve pending repository transactions under their existing scoped recovery rules. Keep the home on 2.0 if required evidence or an exact actor is unavailable until the operator reconciles the affected scope. An unmigrated legacy authority home follows the existing 1.x adoption procedure first.
3. Stop old routing and authority writers, account for pending watcher and publication work, and fence their launchers from restarting on this home. Old binaries cannot interpret the routing marker. Retain an authenticated 2.0 operator registration for the cutover command.

```text
macp routing migrate --expect-revision 0 --operator-confirmed --as LEGACY-ADDR --token K
```

Under the existing lock, revalidate the old operator registration and the drain blockers immediately before writing. Refuse while any old thread remains open, any live work claim or eligible release remains, or any authority transaction is in flight. Unreadable or contradictory evidence also blocks the cutover. Report the specific open folders, claims or transaction scopes without credentials. The operator's confirmation includes old-launcher fencing.

Publish one private `routing/control.json` containing the new format, revision and committed operator fingerprint using an atomic write and directory sync. The marker is the entire cutover commit. There is no endpoint mapping, plan file, archive copy, or separate migration journal. A crash before publication leaves 2.0 authoritative. A crash after publication leaves 2.1 authoritative. An exact retry can report the existing marker without rewriting it. An unreadable or conflicting marker requires operator reconciliation. A brand-new, empty home can initialize directly as 2.1.

Preserve closed legacy mail, old registry slots, old cursors, 1.x evidence, active-agent and repository authority records, scoped activity, project data and all existing authority receipts byte for byte. The cutover itself writes only its marker. After it commits, create fresh 2.1 registrations and cursors in separate slots, with newly issued tokens, and obtain new work claims before writing projects. Old tokens and cursors never participate in 2.1 delivery. History remains readable within its existing historical scope. Keep it outside 2.1 publication, watch, orphan takeover and cleanup. No command infers a new route from a closed historical folder or the current holder of a title. The inventory and migration stay within the selected runtime and refuse unsafe links or paths.

## 6. Implementation boundaries and acceptance

| Owner area | Proposed interface and boundary |
| --- | --- |
| Session identity and host adapters | Add a small identity module for canonical ID allocation, title normalization and binding lookup. Extend `codex_session.py` with exact-ID title snapshots and add a scoped Claude Code adapter. An adapter returns a verified host identity and optional title observation. It does not return authority. |
| CLI, messages and watch | Own parser wiring, headers, canonical route resolution, pending idle delivery, title refresh and the thread-scoped orphan commands. The routing resolver returns the verified binding status, physical registration slot when present, and display metadata. |
| Routing cutover | Own the read-only drain inventory, final precondition recheck and atomic marker. Reuse existing safe filesystem and atomic publication helpers. Keep the marker outside existing project and active authority schemas. |
| Repository integration | Own the actor resolution seam in `projects.py` and `project_store.py`. Accept historical stored addresses as evidence and canonical addresses on new activity. Keep authority data, generation checks, liveness checks and scoped recovery rules intact. |
| Verification | Add focused session-ID and routing-migration fixtures. Exercise legacy recovery, watch, project, and CLI behavior on the supported platform matrix. |

1. **Identity and title.** Verify 32-hex hosted and generated IDs, injected truncated-hash collisions, NFC plus casefold matching, duplicate titles, explicit ID selection and rename during send. Exercise exact native Codex lookup and exact Claude transcript lookup with multiple title entries, a missing title, and decoy sibling transcripts or projects that the adapter must leave unread. Verify that a public ID or a manual host field cannot retrieve a live token. Confirm no Git state or authority revision changes on a title observation.
2. **Mail and ownership.** Open to an idle ID and to a uniquely matching idle title, verify the published idle state, and deliver the queued mail when that identity returns. Refuse routing to retired or displaced bindings. Open, deliver, acknowledge, reply and close across host title changes. Assert identical scope key, participant ID, live project claim, activity evidence and cursor where appropriate. Check stale or displaced tokens, host loss, foreground replay, late messages, and unsupported higher versions. Confirm that idle routing grants no publication, claim or release authority and that a new generation has no old authority.
3. **Orphan disposition.** Reuse a title after the original conversation ends and verify that the replacement cannot read, answer or close the old thread as a participant. Check that ordinary idle status stays queueable. Exercise verified same-host return, explicit idle abandonment, retired binding, operator-confirmed archive and successor paths, simultaneous return, wrong agent or project, corruption, and crash recovery. Check preserved history and linked-thread IDs.
4. **2.0 cutover.** Inventory open 2.0 threads, including a 32-hex legacy slug and an interrupted close. Exercise refusal for open mail, live claims, eligible releases, unreadable evidence and pending active, migration or repository authority. Verify recovery of active and migration journals requires the exact old actor before cutover. Interrupt immediately before and after marker publication. Verify an exact retry, byte-identical closed history and authority files, fresh registration and cursor slots, and rejection of old tokens for 2.1 delivery. Rehearse fencing old launchers and restart only 2.1 writers against the adopted home.
5. **Quality gates.** Start the authorized implementation after Claude approves the exact draft. Run Ruff, strict mypy, the existing coverage gate and macOS/Linux Python 3.10–3.14 checks. Run a two-agent rehearsal using isolated homes and disposable Git state. Publication, merge, installation and live adoption each require separate authorization. Idle wake and group chat follow their own designs.

### Evidence from 2.0

- `tests/test_codex_session.py::test_detect_prefers_latest_exact_thread_title_and_observes_rename` establishes exact calling-host title lookup and a changed title under the same host identity.
- `tests/test_watch.py::test_delivery_cursor_survives_a_same_generation_title_rename` and `tests/test_session_aliases.py::test_host_rename_keeps_live_claim_and_does_not_record_project_activity` establish the continuity to retain for renames within 2.1.
- `tests/test_macp.py::MacpTests::test_named_takeover_and_displaced_claimant` establishes generation-sensitive claims. In 2.0 source `Macp.open` writes a title-slot target without recording a recipient generation. This is why open 2.0 mail must drain before cutover.
- `tests/test_projects.py::test_legacy_migration_preserves_evidence_and_defaults_without_scanning_projects` and `tests/test_project_recovery.py::test_migration_recovery_refuses_legacy_evidence_drift_and_retries_original` establish byte preservation and why a pending 1.x authority adoption must finish with its original actor before 2.1 creates fresh registrations. The routing cutover requires its own cases above.

### Decisions for review

- Keep a live token private when a caller repeats native detection. If a host needs hands-free credential reuse, require an independently authenticated continuation mechanism before retaining the 2.0 live-token reissue behavior. Until then the launcher retains its existing token privately.
- Use a separate linked successor for a verified surviving participant. Keep both-unavailable history in the explicit archive path, and require a named abandonment confirmation before disposing of a thread whose other endpoint remains queueable while idle.
