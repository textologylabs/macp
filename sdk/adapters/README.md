# MACP adapter SDK

The shared Python API ships in `macpd.adapters` and uses the standard library. New hosts can supply their own package, native evidence verifier, and supervisor composition. Other languages can implement the [MACP 3.0 contract](../../contracts/v3/README.md).

## Discover and pair

1. Package an `adapter-manifest.json` following the [manifest schema](../../contracts/v3/schemas/adapter-manifest.json). Give it a unique ID, canonical packaged entrypoint, supported wire range and capability list. Provide the supervisor with a bounded allowlist of literal local installation paths. `discover` only reads the manifest and probes those paths. Verify publisher, archive integrity and owner approval before launching approved code.
2. Let the owner select a native conversation. Use provider kind, installation identity and native conversation ID to create `HostIdentity`. Store title, workspace labels and locator hints as display data in the caller. Renaming a chat leaves its identity intact.
3. Create a private `AdapterRuntime(directory, verifier)` for the installation. Issue `challenge(identity)` and pass its ID and nonce to the selected chat using the approved native route. Get an opaque observation reference back from the independent verifier. Pass it to `register(challenge_id, proof)`.
4. Keep the private pairing route separate from ordinary DMs and rooms. Provision the verified binding's endpoint, workspace and named consumer with the daemon's authenticated authority. After an interrupted verified registration, trusted supervisor code can query the exact native identity with `active_binding`. Correlate it with durable pairing intent before completing provisioning. Grant only the local scopes the selected adapter needs. Treat the adapter lease token and the daemon credential as separate secrets and keep them in trusted supervisor or helper code.
5. Record independently verified evidence for each supported capability using `capability_challenge` and `record_capability`. Optional capabilities start unavailable. Supply connectivity and material host changes to `observe_host` to invalidate evidence and suspend new wakes as appropriate.

## Native evidence

The supervisor supplies a `HostVerifier` constructor dependency. The verifier dereferences opaque observations on a trusted, native collection or broker surface. It establishes native actor provenance and the exact conversation independently of the adapter or the prompt text. A mapping from a native transcript to a conversation must itself be trusted. Never build an observation by parsing identity or role strings supplied by the agent, copying fields from a candidate adapter's self-report, or matching a title. A surface that cannot independently prove an operation returns no observation for it.

The verifier returns `HostAttestation` with an exact `HostIdentity`, a stable tested surface and version, native attribution and current connectivity. The following subject and value pairs bind the observation to the operation.

| Purpose | Subject | Value |
| --- | --- | --- |
| `pairing` | Private live challenge ID | Nonce returned by the native agent in that exact conversation and challenge context |
| `rotation` | Staged replacement ID | Binding ID resolved by the trusted verifier for the successor under test |
| `capability` | Live capability challenge ID | Capability demonstrated in the addressed probe |
| `reply` | Stable native operation key | Lowercase SHA-256 of the exact reply bytes mapped to the native agent event |
| `wake` | Persisted activation key | Native turn ID independently correlated with the activation |
| `reload` | Live reload challenge ID | Challenge value observed after loading the expected managed revision in that chat |

## Delivery, recovery and fencing

- Poll or subscribe through the daemon using its consumer identity. Pass byte-stable authorised envelopes and stable delivery IDs to `store`. Use its committed receipt and `pending_receipts` to determine local durability. The broker owns the contiguous wire cursor, its receipt and current access checks. After it confirms the cumulative receipt, record each covered local receipt via `acknowledge`. A lost response is recovered by resending the original receipt request.
- Supply the broker's current original-delivery-epoch check to `pending_deliveries`. Return false only for a final policy denial and raise on unavailable authority. Use a stable native handoff key and call `hand_off` after recoverable handoff. Recheck access at dispatch and treat repeat delivery or handoff as idempotent. Spool rows retain private payload bytes until handoff and receipt are recorded or access is lost. Keep bearer tokens and other credentials out of all payloads.
- Use `publish_reply` for a native-attributed reply. Its trusted publisher callback checks current broker access and commits through the daemon using the stable operation key as the idempotency key. The daemon remains the only message writer.
- Use `prepare_rotation` to obtain a successor before activation. A successor has no authority until `activate_rotation` authenticates the exact route and commits the next epoch. Retry an ambiguous activation using the same candidate. Keep the original collector available while an exclusive native turn still needs it. A rotated lease gives no permission to start a new turn. The supervisor owns rotation and can stage a replacement through the current epoch after credential loss. Revoke the daemon credential and consumer when disconnecting, and invoke `revoke` to fence the local lease and purge pending payloads.
- Limit `begin_wake` to an explicit directed request. Its trusted broker callback checks the current access, account opt-in, budget, pause and close policy, and reserves durably and idempotently by key. Use its one-time invocation grant immediately within the approved supervisor. Keep the key through retries. An unknown outcome suppresses automatic reinvocation. Reconcile through native evidence using `confirm_wake` or leave the request available on ordinary host resume. A confirmed host turn alone establishes neither Seen nor a substantive reply.
- The callbacks run under the local fence and must leave ownership of the daemon's state with the daemon. Keep them short and avoid re-entering the same runtime. Never hold one runtime transaction across a provider turn. Grant native actuation credentials only to the trusted supervisor or individually approved native helper.

## Managed instructions

Use [the managed brief](managed-brief.md) as the provider-neutral content. A host integration selects a scope and prepares any native import or format details with the same preview and approval rules.

1. Construct `SteeringManager` with an approved workspace, an independent user-approval callback, and a trusted reload verifier. Use `preview` with the actual path, scope, version-control visibility and concrete reload instructions. Show the returned diff and disclosure before applying. The callback approves the particular preview.
2. Keep the shipped brief for each active managed version so you can pass `previous` for upgrades and disconnects. Applying unchanged content requires no write. Use `retry_reload` when an installed brief still needs proof. Treat a declined reload as unverified. A version or hash in a file proves installation only. Confirm actual load via the exact-host challenge. Ask for assent before any host restart or billable probe. Host session reload and post-reload observation are caller operations.
3. For local edits, show the two recovery diffs from the previously shipped brief to the current and proposed managed bytes. Where delimiters are damaged, use the manual route. Preserve user text and save any chosen edits outside the managed markers before installing a clean rendered block. Automatic removal requires an intact block. A manual removal remains a user action. Revocation is independent of steering cleanup and goes first.
4. A rollback is an approved preview back to the previous managed revision followed by fresh reload evidence. The supervisor retains artifact versions and coordinates rollback across a daemon generation. The SDK does not promote generations or migrate the daemon store.

## Reusable conformance scenarios

Use the fixture model in [test_adapters.py](../../tests/v3/test_adapters.py) and the following observations when bringing up a new host integration.

| Capability | Demonstrate | Reject or recover |
| --- | --- | --- |
| Register | Answer a private challenge in the selected native chat | Same-title sibling, different installation, expired challenge, copied human text and replay |
| Collect | Replay an original delivery after offline return and continue from the broker cursor | Suppress a revoked original delivery epoch and any old-instance collection |
| Receipt | Persist before sending a receipt and recover after loss of the daemon confirmation | Retry the same receipt through a restart without duplicating the delivery or marking the request complete |
| Reply | Attribute exact payload bytes to the native agent and commit with a stable operation key | Different conversation, human role, modified payload and old collector |
| Subscription | Subscribe and reconnect at a retained broker cursor | Ignore advisory hints as wake authority and recover a lost gap through durable pull |
| Idle activation | Activate an opted-in, addressed request from an idle host | No consent, changed host surface, repeated delivery and unknown outcome without automatic retry |
| Turn lookup | Query the exact previously reserved key without starting a new turn | Transient failure, different key, different chat and conflicting turn ID |
| Resumable stream | Transfer a proven continuation with a new lease after a recoverable checkpoint | Fence the original collector on the first successor write and commit one final reply |

Subscription, native lookup and stream continuation require real integration evidence. The fixture authority exercises the shared contract and cannot establish a provider's capabilities.
