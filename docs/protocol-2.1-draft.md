# MACP 2.1 draft — Stable session IDs

This proposal separates stable session identity from human titles and handles threads left behind by unavailable participants. The MACP 2.0 active agent, repository ownership, work claims, handover, and recovery rules continue to apply. This draft is for Claude's review before implementation.

## 1. Address and registration

A session has a canonical address `AGENT:<64 lowercase hex digits>`, a human title, and a current registration generation. The canonical address is its permanent routing identity. It is safe for use in current MACP filenames and public command arguments. The generation, private registration token, and liveness epoch establish the authority described in MACP 2.0.

| Source | ID allocation |
| --- | --- |
| Host with a verified stable conversation ID | Compute SHA-256 over a fixed `macp:session-id:v2.1` domain tag followed by the agent, provider namespace and opaque host ID. Each field is UTF-8 with a NUL boundary. Reject NUL in input. Keep the provider namespace stable across versions of its adapter. |
| Host without a verified stable conversation ID | Allocate 32 random bytes with the OS cryptographic generator. Return the ID when registering and preserve it for authenticated renewal of that registration. |

Record a permanent reservation for every allocated address. A generated value that collides with a reservation is resampled. A hosted value that would bind a different host at the same address is an error for operator reconciliation. Retiring a generation preserves its ID reservation and the evidence needed to identify an orphan.

Keep raw provider IDs and private tokens in the local runtime. Put only canonical MACP addresses in message headers, folder names, event output, and regular session listings. A public MACP ID and a caller-supplied host ID confer no credential or repository authority. Keep the current 40-character topic grammar and the historical slug validator for old addresses. Use a distinct validator for the new address.

An authenticated rename preserves the address, token, generation, liveness epoch, work claims, activity, and watch cursor. A verified reopening of the same hosted conversation after liveness loss can use its existing address with a new registration generation. The new generation gets its own token and cursor and must obtain current work claims. A different conversation with the same title gets its own address. An unbound host that registers anew gets a fresh ID. Its old generated ID stays reserved and its old threads follow §4.

### Registration and listing commands

| Command | Behavior |
| --- | --- |
| `macp register --as AGENT [--detect-host \| --host-session HOST] [--title TITLE] [--project DIR] [--json]` | Register the exact verified host or allocate a generated ID. Return the canonical address and the credential privately on successful first issuance. An existing live registration requires its existing credential or a separately reviewed authenticated host continuation. |
| `macp register --as AGENT:ID --token K [--title TITLE]` | Update the authenticated registration. A title-only change leaves repository activity and the liveness epoch intact. Renewal after a liveness discontinuity follows the 2.0 epoch rules. |
| `macp sessions [--json]` | List canonical address, title, agent and liveness status. Duplicate titles appear as separate rows. JSON does not contain tokens or raw provider IDs. |

Authenticated commands use the canonical address and token. Existing name-based authentication remains available to the explicit adoption and recovery paths in §5. Keeping credentials between invocations is a host or session responsibility. A manual `--host-session` value by itself must never return a live registration's token.

## 2. Titles and addressing a new thread

Use the display title as a label. For lookup, use Unicode NFC and trim outer whitespace. Match case and interior whitespace exactly. Reject empty titles, control characters and line breaks. Titles may share a lookup key and may contain spaces. A look-alike title remains a separate label. Human-facing diagnostics show the title and canonical address together.

```text
macp open --to codex:<ID> ...
macp open --to-title "Build review" [--to-agent codex] ...
macp open --to codex ...
```

`--to` accepts a live canonical ID or the bare agent. `--to-title` is mutually exclusive with `--to`. An optional `--to-agent` narrows title lookup. Title lookup uses the current live registrations. It succeeds for exactly one eligible match. Zero matches yield a diagnostic. Multiple matches list their titles and canonical addresses so the caller can use `--to`. Explicit ID routing never searches titles. A bare-agent recipient continues to use the normal mail claim path.

Resolve the title and publish the opening in the same MACP lock interval. A title change, competing title registration or target displacement observed before publication must be accounted for in that resolution. Once published, a thread keeps its chosen ID even if the title later changes or another session takes the title. `send`, `ack` and follow-up requests use the existing thread. Repository commands that name a session, including `repo release --to` and `--stopped-session`, use the canonical address and verify the same generation or scoped evidence required by 2.0.

### Automatic refresh

During a normal MACP command or foreground watch poll, the host adapter can look up the title for its exact bound conversation. For title addressing, the sender can also consult an available local provider index for the relevant registered IDs. This lets an idle recipient's rename take effect at the next lookup when the provider exposes it locally. Use `CODEX_THREAD_ID` and the documented `CODEX_SESSION_ID` fallback for the calling Codex session. Match exact IDs in the local index. Publish only validated title observations. A provider-specific adapter needs a verified local source before it can refresh titles automatically.

Read provider metadata outside the MACP lock. Accept a bounded snapshot tied to the known provider and exact host identity. Under the lock recheck the binding and current registration. Prefer newer reliable observations and retain the saved title on a transient failure, ambiguous match, or older observation. A title lookup is linearized against the verified observations and current MACP registrations at publication. A host rename after that point is observed on a later operation.

If a provider can verify the host ID but cannot read the title, accept an explicit title for first registration and keep the last verified or explicit title thereafter. Give the operator a way to update that title using the existing token. If no provider ID can be verified, use the generated-ID registration path. A failed title observation never triggers re-registration. Neither title lookup nor a display-only refresh renews a peer's liveness or records a project write.

## 3. Storage and message wire

New folders and message files retain the 2.0 timestamp and sequence rules. The participant components use canonical IDs. Only the target may be a bare agent.

```text
messages/<timestamp>__<initiator-id>__<recipient-id-or-agent>__<topic>/
<timestamp>__<sender-id>__<sequence>.md
```

Use `MACP: 2.1` on new publications. `From` and `To` carry the routing address. `From-Title` and `To-Title` are optional, single-line display snapshots taken at publication. Omit `To-Title` for a bare agent without a verified named claimant. Retain the original snapshots when showing older messages. The header, filename, participant mapping and message reference establish routing. A title header cannot change any of those items. Invalid or contradictory routing evidence makes the affected item read-only and diagnosable.

For new bare-agent claims, persist canonical address, token fingerprint, liveness epoch and claim time under the existing exclusive claim operation. The live registration is checked with the supplied token before the fingerprint is written. Use canonical claim evidence or its digest for an operator-confirmed release of a stalled claim. Never ask the operator to copy a raw token from a historical `claimed-by` file. A claim from an ended generation remains unresolved until the existing authorized release or the orphan procedure accounts for it.

| Runtime location | Contract |
| --- | --- |
| `routing/ids/<agent>-<id>.json` | Durable ID reservation and guarded pointer to the current physical registration slot. New slots may use the ID. An adopted 2.0 slot can keep its original filename. |
| `agent-sessions/` | Token, generation, liveness, and title metadata for the active physical registration slot. The slot survives ordinary renames. |
| `state/<registration-slot>.json` | Existing generation-bound foreground cursor. Adopted cursors retain their exact IDs and path. Newly allocated generations start with an empty cursor. |
| `routing/threads/<legacy-thread-key>.json` | Guarded participant mappings for legacy folders and any explicit orphan disposition or successor link. Key the entry by digest of the exact original folder basename without `.closed`. Record the basename in the entry. |
| `routing/control.json`, `transactions/routing/pending/` | Routing format revision and its exact adoption journal. This is separate from active-agent and per-project journals. |

Use the existing root lock for allocation, title lookup at publication, participant checks and mapping mutations. A conflicting ID binding, malformed related record, or unsafe filesystem target fails closed. Unrelated session IDs retain their routes on a scoped failure. Continue authenticated watch polling, host loss, startup replay and generation-bound deduplication. Cursor decisions use existing durable event IDs and never use title text. Save delivery only after stdout flush. Changing the routing identity format does not consume any foreground event.

Preserve 2.0 repository records and journals byte for byte during routing adoption. New actors store the canonical address. The resolver for a historical actor first verifies its stored agent, generation and liveness epoch and then finds the corresponding adopted physical slot. It never grants authority from a title or a routing ID alone. Existing generations retain their exact repository permissions and pending recoveries. A new generation cannot revive an expired offer, claim, or ownership authority. The existing same-agent replacement rule for repository recovery continues to apply.

## 4. Orphaned threads

Report an orphan when a thread's bound participant is missing, terminally ended or stale under the existing 60-minute registration liveness rule. Also report migrated threads whose binding could not be established. An orphan report names its thread, affected side, visible routing ID or historical address, evidence status and project key if present. A normal read or watch poll does not claim, close or redirect it. Repeated polls use the same event ID for the same observed outage. A verified return of the same hosted identity can restore routing before the operator disposes of the thread. Registration under the same title alone leaves the orphan intact.

| Command | Required checks and outcome |
| --- | --- |
| `macp thread orphan-status THREAD --as ID --token K [--json]` | Show relevant legacy or current participant IDs, liveness evidence and the exact history digest to an eligible recorded participant or its agent. A read does not create a mapping. |
| `macp thread orphan-close THREAD --expect-history SHA --operator-confirmed --as ID --token K --reason-file FILE` | An authenticated participant or a current registration of a recorded participant's agent presents the confirmed closure. The scope, orphan evidence, opening, latest history, claims and close status must still match. Persist the actual actor and reason. Preserve the history as read-only. |
| `macp thread successor THREAD --to ID --expect-history SHA --operator-confirmed --as ID --token K --body-file FILE` | A verified surviving participant opens a separate linked thread to a live ID of the unavailable participant's agent. Record both links, the verified old history and the actual sender. Carry the existing repository association. Preserve the old messages and mark the old thread disposed. |

An operator action uses the exact open thread and history digest, then rechecks current participant liveness under lock before durable preparation. A previously available session can race the action only before preparation. If the participant is now eligible, refuse the orphan operation. An unresolved legacy side stays quarantined until its adoption evidence or explicit disposition is available. If both sides are unavailable, allow archive closure with operator confirmation and use a separately opened thread for fresh work. A successor never inherits an old mail claim, ACK obligation, repository work claim or authority. Keep normal thread privacy checks when exposing history or accepting an operator action.

Use a thread-scoped journal for orphan dispositions and successor publication. Preserve exact history evidence, intended link, new opening and actor before committing metadata. `macp thread recover THREAD --transaction ID --operator-confirmed --as ID --token K` resumes that exact journal with its recorded live registration and preimages. Keep the old archived folder and paths available for reference. After the disposition commits, returning registrations cannot publish to the old thread.

## 5. Explicit 2.0 routing adoption

Adopt a quiesced 2.0 runtime explicitly. Stop old routing writers, account for pending watcher or publication work, and fence their launchers from restarting against the adopted home. Old binaries cannot interpret the routing marker, so the marker protects only 2.1 readers and writers. Provide a read-only `macp routing status --json` preview. A routing migration may coexist with previously staged project or active-agent recovery evidence. Preserve those journals, ownership, claims, repository activity, active-agent state and 1.x migration evidence. Restrict routing writes while the routing journal is pending. Apply the existing recovery rules to unrelated authority scopes after adoption commits.

Collect current registrations, pre-existing cursors, and legacy thread folders within this MACP runtime. Record exact source paths and digests. Use a versioned JSON plan with the source snapshot digest, a binding decision per registration slot and an endpoint decision per side of each unclosed historical folder. Each thread entry names the exact original folder and opening digest. Each endpoint specifies its evidence and canonical ID or its explicit orphan disposition. A binding must preserve the historical endpoint's agent. An untagged 2.0 `host-session` needs a verified provider namespace before deriving its hosted ID. Allocate and stage each generated ID once. Keep the old slot, token fingerprint, liveness epoch and existing cursor for a live adopted generation. Inactive rows serve as historical evidence. Adopting them creates no live authority.

Separate the evidence for each endpoint. A 2.0 `open` could target a name without an existing recipient registration. The ordinary `From` and `To` headers and title-based filename carry no registration generation. A current title, alias or timestamp match cannot establish a historical endpoint. A bare-agent claim can prove its claimant when its stored token matches the exact verified generation and the claim agrees with the thread, actor, and lifecycle. Compare the credential privately and store its fingerprint in the mapping. A proof for one side cannot establish the other side. Independent immutable generation evidence that identifies the exact thread and side may establish a mapping. Otherwise require an operator-supplied old-thread and endpoint mapping to an explicit ID, or an explicit orphan disposition. A reviewed plan may quarantine a batch of enumerated ambiguous folders. Never infer a successor from the current holder of a reused title.

```text
macp routing migrate --plan-file FILE --expect-revision 0 --operator-confirmed --as LEGACY-ADDR --token K
macp routing recover --transaction ID --operator-confirmed --as ADDR --token K
```

Stage a restartable archive and exact routing journal under the root lock after verifying the plan's source fingerprints. The archive records original paths, exact digests, source protocol, sanitized registration and claim evidence, and each binding or orphan decision. Keep historical message files, registry slots and cursors in place. Preserve their bytes during adoption. Keep credential-bearing originals in their existing private locations and exclude raw tokens from the plan, journal, archive summaries and diagnostics. Record public archive metadata and new mapping files as exact intended bytes. Once the committed overlay verifies the adopted slot, agent and generation, an eligible 2.0 registry row is usable through its 2.1 address with its stored `macp` field intact. Continue to check its current liveness epoch and token as usual. An adopted registry or cursor can later change through its normal authenticated refresh or delivery transition.

Publish the archive and mappings before the committed routing marker. Recovery reads the same journal and requires the recorded live registration and exact transaction. It can authenticate that actor through its legacy slot or a verified 2.1 binding to the same generation. Unexpected bytes in a guarded source or target block recovery and retain the pending journal for reconciliation. A partial adoption never authorizes guessed legacy routing. Committed replay returns the existing result. Before commit, rollback is a manual operator reconciliation using exact staged preimages and removal of only verified staged targets. After commit, use a separately verified rollback of the whole routing runtime if required. The command does not downgrade 2.1 mail to 2.0.

Continue to reference an adopted historical thread by its original folder and message IDs. A verified adopted route can append 2.1 messages in that existing folder using its sidecar participant binding. Leave earlier headers, references and cursor IDs intact. Keep pre-2.0 seat-addressed history in its existing manual closure mode. Keep closed history readable within its existing scope. Neither preview nor migration opens messages outside the selected runtime, follows symlinked guarded evidence or reads another user's host metadata.

## 6. Implementation boundaries and acceptance

| Owner area | Proposed interface and boundary |
| --- | --- |
| Session identity and host adapters | Add a small identity module for canonical ID allocation, title normalization and binding lookup. Extend `codex_session.py` with exact-ID title snapshots. An adapter returns a verified host identity and optional title observation. It does not return authority. |
| CLI, messages and watch | Own parser wiring, headers, canonical route resolution, legacy thread sidecars, alias-free delivery, title refresh and orphan commands. The routing resolver returns the verified physical registration slot and current display metadata. |
| Durable routing migration | Own routing archive, sidecar creation, root marker, scoped journal and recovery. Reuse atomic publication and exact-preimage helpers from `project_store.py`. Keep routing targets outside existing project and active authority schemas. |
| Repository integration | Own the actor resolution seam in `projects.py` and `project_store.py`. Accept historical stored addresses as evidence and new canonical addresses on new activity. Keep generation and liveness checks unchanged. |
| Verification | Add focused session-ID and routing-migration fixtures. Exercise legacy recovery, watch, project, and CLI behavior on the supported platform matrix. |

1. **Identity and title.** Verify exact native host detection, generated IDs, duplicate titles, explicit ID selection, rename during send, absent or stale provider data, and two independent hosts with the same title. Verify that an ID or a manual host field cannot retrieve a live token. Confirm no Git state or authority revision changes on a title observation.
2. **Mail and ownership.** Open, deliver, acknowledge, reply and close across host title changes. Assert identical scope key, participant ID, live project claim, activity evidence and existing cursor where appropriate. Check stale/displaced tokens, host loss, foreground replay, late messages, and unsupported higher versions. Confirm that a new generation has no old authority.
3. **Orphan disposition.** Reuse a title after the original conversation ends and verify that the replacement cannot read, answer or close the old thread as a participant. Exercise verified same-host return, operator-confirmed archive and successor paths, simultaneous return, wrong agent or project, corruption, and crash recovery. Check preserved history and linked-thread IDs.
4. **2.0 adoption.** Rehearse a stable hosted slot and independent generated slot, known and ambiguous endpoints, a verified bare claimant, stale and wrong-token claims, older seat history, and pre-existing cursor events. Interrupt cutover before and after archive, mapping, control, and journal clearance. Verify exact replay, refusal on third states, byte preservation, and continued 2.0 authority after recovery. Run the exact adoption twice against the same plan and ensure no duplicate IDs or new owner.
5. **Quality gates.** Start the authorized implementation after Claude approves the exact draft. Run Ruff, strict mypy, the existing coverage gate and macOS/Linux Python 3.10–3.14 checks. Run a two-agent rehearsal using isolated homes and disposable Git state. Publication, merge, installation and live adoption each require separate authorization. Idle wake and group chat follow their own designs.

### Evidence from 2.0

- `tests/test_codex_session.py::test_detect_prefers_latest_exact_thread_title_and_observes_rename` establishes exact calling-host title lookup and a changed title under the same host identity.
- `tests/test_watch.py::test_delivery_cursor_survives_a_same_generation_title_rename` and `tests/test_session_aliases.py::test_host_rename_keeps_live_claim_and_does_not_record_project_activity` establish the storage, authority and activity continuity to retain.
- `tests/test_macp.py::MacpTests::test_named_takeover_and_displaced_claimant` establishes generation-sensitive claims. In 2.0 source `Macp.open` writes a title-slot target independent of recipient registration. `Thread.claim` retains exact token evidence for a bare claimant. The former supplies no recipient generation proof.
- `tests/test_projects.py::test_legacy_migration_preserves_evidence_and_defaults_without_scanning_projects` and `tests/test_project_recovery.py::test_migration_recovery_refuses_legacy_evidence_drift_and_retries_original` establish the byte-preservation and scoped recovery model available for reuse. They cover 1.x authority adoption. The new routing adoption requires its own cases above.

### Decisions for review

- Use exact case-sensitive NFC title lookup. The operator can disambiguate with canonical ID. Keep case-folding or fuzzy lookup outside the first implementation.
- Require a live named destination when opening a new thread. A known reservation can continue to identify old history while its session is absent. Confirm separately if offline queuing to a reserved but unavailable ID is needed.
- Preserve an old route only when its actual hosted conversation identity is verified. The same title on a new conversation and a new unbound registration remain separate.
- Keep a live token private when a caller repeats native detection. If a host needs hands-free credential reuse, require an independently authenticated continuation mechanism before retaining the 2.0 live-token reissue behavior. Until then the launcher retains its existing token privately.
- Use a separate linked successor for a verified surviving participant. Keep both-unavailable or ambiguously addressed history in the explicit archive path. These choices keep first-release migration and recovery small enough to rehearse end to end.
