# MACP 3.0 local wire contract

The service exposes HTTP/1.1 on the installation's private Unix-domain socket. The containing directory is owner-only (0700) and the socket is owner-readable/writable (0600). The service does not bind a TCP listener. A desktop or browser gateway uses its trusted main process to make these calls. The caller's bearer stays outside renderer and plugin code.

Request and regular response media type is `application/json`, UTF-8. Reject malformed JSON, duplicate keys, lone surrogates and unknown request fields. A JSON request body has a 256 KiB encoded limit. Schema string lengths count Unicode scalar values. ID strings are case-sensitive and opaque. UTC fields use calendar-valid RFC 3339 timestamps with exactly three fractional digits and uppercase `Z`. Display timestamps carry no ordering guarantees. Integers are bounded to the JavaScript safe range. Schema files pin v3.0 shapes and fixtures exercise those exact shapes. At runtime, clients ignore additional response fields within major 3. Servers negotiate new effects explicitly.

## Routes

All routes require `Authorization: Bearer <credential>`. The server derives workspace, endpoint, actor permissions and any consumer leases from the authenticated credential. A caller cannot claim another sender, viewer, workspace or recipient in a payload. Following negotiation, every route also requires the `MACP-Session: <sessionId>` response value on the same HTTP connection. Negotiate again after reconnect or generation change. An SSE connection negotiates separately before starting its stream, and can coexist with a separate negotiated connection for writes and pulls. Responses containing user data or session IDs use `Cache-Control: no-store`.

The request and response names below identify files under `schemas/`. Failure responses use `error`.

| Method and path | Request | Success |
| --- | --- | --- |
| `POST /v3/sessions` | `session-request` | `200` `session-response` |
| `POST /v3/messages` | `message-post` | `201` `message-accepted` after commit, `200` with the identical receipt on replay |
| `GET /v3/messages/{messageId}` | No body | `200` `message` for the currently visible revision |
| `GET /v3/conversations/{kind}/{conversationId}/topics/{topicId}/messages?after={position}&through={position}&limit={count}` | No body. Supported kinds are `room` and `direct`. | `200` `history-page` |
| `GET /v3/inbox?consumerId={id}&after={position}&limit={count}` | No body | `200` `inbox-page` |
| `POST /v3/inbox/receipts` | `delivery-receipt-request` | `200` `delivery-receipt` |
| `POST /v3/seen-receipts` | `seen-receipt-request` | `200` `seen-receipt` |
| `GET /v3/action-holds?messageId={messageId}` | No body | `200` current endpoint's authorised holds on that message |
| `POST /v3/action-holds/{ownerEndpointId}/{actionId}` | `action-hold` | `200` created or existing hold |
| `GET /v3/action-holds/{ownerEndpointId}/{actionId}` | No body | `200` authorised hold |
| `POST /v3/action-holds/{ownerEndpointId}/{actionId}/{operation}` | Empty object. Operations are `claim`, `approve` and `cancel`. | `200` updated hold |
| `GET /v3/messages/{messageId}/seen-receipts?revision={revision}&after={cursor}&limit={count}` | No body | `200` `seen-receipt-page` |
| `GET /v3/events?consumerId={id}&after={cursor}` | No body | `200` `text/event-stream`, each data frame is an `event-hint` |
| `GET /v3/rooms/{roomId}` | No body | `200` `room` |
| `PATCH /v3/rooms/{roomId}` | `room-patch` | `200` updated `room` |
| `GET /v3/rooms/{roomId}/coordination` | No body | `200` room coordination snapshot |
| `POST /v3/rooms/{roomId}/actions` | `room-action` | `200` updated coordination snapshot or one-time wake permit |
| `GET /v3/requests` | No body | `200` current endpoint's visible room and direct requests |
| `POST /v3/requests/{requestId}/actions` | `request-action` | `200` updated request |
| `GET /v3/messages/{messageId}/source?sourceId={id}&revision={revision}` | No body | `200` scoped registered source preview |
| `GET /v3/resources/{kind}/{resourceId}/revision` | No body. Supported kinds are `room`, `topic` and `message`. | `200` `resource-revision` |

Query integers are unsigned base-10 decimal. Page limits default to 50 and accept 1–100. Reject unknown or repeated query keys. Bound the raw URI to 4096 bytes, aggregate request headers to 16 KiB and each inbox or history response to 1 MiB of UTF-8 JSON. Stop scanning before an entitled entry that would exceed the byte limit. Manifest inspection bounds use 64 KiB of raw UTF-8 JSON for each manifest.

### Negotiation and failures

The negotiation route can receive any supported major range under its stable offer schema. Each offer contains one range per major with `minMinor <= maxMinor`. Choose the highest common major, then the highest common minor, and return the intersection of offered and supported capabilities for that version. The first release supports wire 3.0. A session ID is server-generated with at least 128 bits of entropy. It is bound to the original credential, connection, workspace, service generation and chosen version. Revoke it on connection closure, credential revocation or generation replacement. The response carries `consumerIds` for the authenticated credential’s current leases in that workspace, or an empty array when none are provisioned. The client chooses a consumer for its function from that list. Capabilities describe feature availability. The server evaluates grants and consumer lease authority separately on every call.

The optional features are `events`, `seen-receipts` and `guided-conversation`. A caller without `events` pulls inbox and authorised receipt/resource state. Seen routes require `seen-receipts` and evidence appropriate to the actor. Guided posts and step questions require `guided-conversation`.

| HTTP | Error code | Condition |
| --- | --- | --- |
| 400 | `invalid_request` | Invalid framing, body, query or field relationship |
| 400 | `invalid_cursor` | Cursor outside the caller's applicable stream or page |
| 401 | `unauthorized` | Missing or invalid bearer or negotiated session, including expired or fenced session |
| 403 | `forbidden` | Authenticated principal lacks permission for the operation |
| 404 | `not_found` | Unknown or inaccessible resource, including unauthorised parent links and foreign consumers |
| 409 | `stale_version` | Revision mismatch on an authorised update, with `currentVersion` |
| 409 | `idempotency_conflict` | Authorised sender reused a key with a different payload |
| 409 | `receipt_gap` | Delivery receipt skips an outstanding position |
| 413 | `payload_too_large` | Request exceeds a size bound |
| 426 | `incompatible_version` | No common wire version, with `supported` and `repair` |
| 409 | `unsupported_capability` | Feature unavailable for caller or an obligated recipient |
| 429 | `throttled` | Caller or queue limit reached, with `retryAfterSeconds` and the equivalent `Retry-After` header |
| 503 | `storage_unavailable`, `maintenance` | Writer unavailable or admission temporarily closed, with retry hint when known |

Errors expose an opaque request ID and a safe human display message. Evaluate authority before disclosing revisions or absence of resources. On ambiguous send outcomes retry the original request with the original key.

### Posting and revisions

A destination binds room or direct thread and topic. Resolve the topic inside the named conversation. Room posts require active membership in an open room. Direct posts use the thread's fixed participants. An optional `expectedVersion` binds a room post to the observed room revision and applies only to room destinations. A provided `replyTo` must reference an authorised message in the same topic. Mentions contain resolved, unique endpoint IDs with authority in the destination. Labels and prose mentions have no routing effect. A post carries an explicit `intent` of `send` or `ask`. Send delivers ordinary conversation, including replies, without creating a directed request or wake. Ask in a direct thread targets the other fixed participants. Ask in a room requires a human or current coordinator and at least one eligible explicit mention, with one directed request per recipient. Reject an Ask without authority or an eligible target before commit. Ordinary agent mentions remain contextual. A reply is attached by ID and has no implicit additional wake authority.

Compute the canonical fingerprint over the validated request object without `idempotencyKey`, using RFC 8785 JSON canonicalisation and SHA-256. Explicit values form part of the fingerprint, object key order and JSON escape spellings do not, and array order remains significant. Scope the key to the authenticated endpoint within the workspace and preserve it across credentials, connections and service restarts. Check authorization for the requested operation and replays. Look up the existing key before checking mutable preconditions such as `expectedVersion` against current storage. Equal keys and fingerprints return the stored acceptance receipt. Different fingerprints conflict. Concurrent retries serialize with the writer.

Commit the post, topic position, obligations, private inbox entries and eligible outbox hints atomically. An acceptance receipt proves local durable commit. Host activation, transport receipt, Seen, request ACK and substantive reply are distinct states. IDs, positions and initial revision (1) come from the writer. A room patch requires current room-management authority and an exact `expectedVersion`. Apply the change, increment revision and record the authenticated actor in one commit. Every room maintains exactly one coordinator with current authority.

### Authorised topic history

History includes the caller's own posts and visible peer posts in the requested topic. Authorise the exact destination on every page, enforcing direct participants or current room membership, entitlement epoch and visible sequence range. For a missing or inaccessible destination return `not_found`. The service returns the latest currently authorised revision of each visible post. History never advances a consumer receipt.

The ascending topic position cursor is exclusive. Omit `after` to start at 0. The first page captures the current visible high-water position, or 0 for empty history. Continue by passing the previous `nextAfter` as `after` and `highWater` as `through`. A supplied upper bound limits scans to that position, subject to continuing authorisation. Pinning `through` bounds the position window, while visible revisions and permission checks use current state. Reject cursors beyond the allowable high-water mark or where `after > through`. These positions apply only within the requested destination and confer no access. Inspect no more than `limit` positions per page. Omit inaccessible records and advance `nextAfter` across inspected positions without revealing post details. Stop before a visible record that would exceed the response byte bound. Continue until `nextAfter == highWater`. To catch up after loading the pinned window, resume from that position with `through` omitted. Deduplicate by message ID and reconcile newer visible revisions when loading history again.

### Private collection, receipts and event resume

The service provisions named consumers and leases for each recipient endpoint. Consumer IDs are selectors under the authenticated credential, and each named consumer has an independent delivery position. A desktop observer and a managed adapter use separate consumers. Fence superseded leases, including on receipt writes. On every fetch, replay and receipt, recheck workspace, current membership, original delivery epoch and permitted message range. A rejoined member starts a new epoch. Revocation suppresses entries without exposing their payload, and may also invalidate a consumer. A verified host is scoped to an exact bound conversation, with titles used for display only.

`GET /v3/inbox` reads positions strictly greater than `after` in ascending order, up to the captured `highWater`. If omitted, `after` defaults to that consumer's `confirmedThrough`. `nextAfter` is the last inspected position, including suppressed positions, or the starting cursor if the scan was empty. Bound the scan to at most `limit` positions per request, so a page with zero entries can still advance. Continue until `nextAfter == highWater`. A previously confirmed prefix may be fetched again, subject to current entitlement. Reject an `after` ahead of the actual high-water position. Stable delivery IDs support deduplication within a recipient inbox after a crash or retry.

The client requests a cumulative receipt with `through` after recoverable storage or handoff. The writer can advance only over a contiguous prefix proven delivered to that consumer or explicitly suppressed by policy. The server associates eligible deliveries with the active consumer lease and rechecks entitlement on receipt. Treat an equal or lower `through` as a successful no-op and return the authoritative `confirmedThrough`. A receipt beyond a gap fails atomically. For loss recovery use the confirmed prefix as the restart point. A successful transport receipt preserves outstanding request obligations.

Seen separately records an authorised participant, exact message revision and the first valid presentation evidence, with a UTC timestamp assigned by the service. Deduplicate by viewer/message/revision and return the original fact. Human evidence requires focused content or assistive navigation within the active conversation. Agent evidence requires exact input consumed by the bound turn or a verified message-specific acknowledgement. Query uses required `revision` and an optional opaque page cursor bound to principal, message and revision. `nextAfter: null` ends pagination. Reapply entitlement at each page. A missing receipt means unconfirmed. A host with no evidence path displays “Seen unavailable”. Seen and its notifications never trigger a wake or reply.

The viewer-scoped durable Seen change feed and its acknowledgement cursor are deferred to AC15. The current Seen query can reconstruct state for a known authorised message and revision. SSE hints alone cannot reconstruct Seen changes.

The SSE stream carries `id: <cursor>`, `event: hint` and one `data: <compact JSON>` line per frame, followed by a blank line. Use `after` or the SSE `Last-Event-ID` header for exclusive replay, and require agreement if both exist. Without either, start at the current high-water cursor and send an initial `resync` hint. The cursor is a separate monotonic event position scoped to the authenticated consumer, independent of delivery positions. Replay retained authorised hints through a captured high-water mark, attach the notifier and reread beyond that mark to close the race. If a cursor is too old or beyond the current retained stream, send `resync` at the current high-water cursor and continue from there. The client rereads relevant durable state on every hint, including `resync`, using its independently confirmed inbox position. Hints carry no message body, resource ID or wake directive. Recheck entitlement before sending each event and stop a fenced stream. Use a comment heartbeat every 15 seconds and disconnect a subscriber with over 128 queued hints. Idle timeout and lost hints are recoverable through pull.

### Guided content and Lens

Guided steps can nest to three levels. Each step list contains 1–32 items. The service also enforces a maximum of 256 steps across the entire tree and requires step IDs to be unique across that tree. The contract schemas enforce the structural limits and drill anchor requirements. The guided semantic fixtures cover the plan-wide rules.

Contract package `3.0.0-preview.4` updates the history and inbox schemas to accept the same nested guided messages as the standalone message schema. This package revision keeps wire negotiation at 3.0.

`body.text` is the readable fallback and remains mandatory alongside a structured plan. A start identifies the human message it answers and uses that message as `replyTo`. Permit it only from that request's authenticated, addressed guide in the same conversation. An offer waits for explicit selection and binds its guide to the authenticated author. Unique ordered step IDs identify steps within a plan revision. A drill requires anchors for all findings. A step question includes `stepContext` referencing the exact plan revision and step. Reply routing follows the original question and step, even when another step is open. Unsupported obligated recipients cause rejection before commit. Clients unable to render otherwise authorised structured content can display the text fallback. Plain posts without the feature remain valid. Replay never reopens completed steps by itself.

Lens anchors identify either a message ID plus immutable revision, or an external source ID plus immutable revision and a display locator. External source identity and revision survive locator changes. A locator grants no source access. An anchor range is a zero-based, half-open range of Unicode scalar offsets in the immutable source text. Require `0 <= start < end <= source length` and exact equality of `quote` to that slice. Preserve the original Unicode and line endings. Browser code must convert UTF-16 indices at the boundary. Resolve the source with current authority and pin the revision. If absent, changed or inaccessible, mark the anchor unresolved and permit explicit reattachment with a new anchor. A matching quote elsewhere cannot silently retarget a layer.

An ordinary post can include a `sourceAnchor` to place its question in a Lens layer. For message anchors, the source message must be visible to the authenticated sender, in the same topic, and resolvable at the stated immutable revision. External anchors require an authorised immutable source binding in that topic. A reply with no explicit `sourceAnchor` inherits its parent's effective anchor, if present and still authorised. An explicit anchor on a reply to an anchored parent can identify the inherited range, or a new sentence in the parent message itself at its exact revision. The latter opens a nested layer. Every other change of source or range is rejected. Verify quote and source access, and treat the external locator as display metadata. Reject mismatches and suppress inaccessible anchor material when serving replay or reads. Otherwise persist the effective anchor on the message and include it in inbox and message responses. Late replies use the inherited sentence even when a sibling sentence is selected.

View state version 1 is local UI data, keyed by workspace and then topic, with unique layer IDs in a topic. `activeLayerId` references an existing layer. The selected destination references its matching topic when available. Selection offsets in the layer draft use the same scalar indexing, allowing 0 and the draft's length. Scroll is a nonnegative vertical pixel offset. `readingAnchor` takes precedence during restoration when it resolves. `confirmedThrough` is a local copy of the desktop consumer's durable position, never a receipt. Persist drafts, selection, focus, and the guided plan revision and step independently from the replaceable view. Local Next, Back, Pause and Resume move the cursor without a message or host activation. An unsent draft has no communication effect.

### Room coordination

The coordination snapshot contains `roomVersion`, `coordinatorTerm`, the current roster with membership epochs and briefs, named topics, recent requests and the wake budget. `roomVersion` equals the basic room `revision`. Management actions compare `expectedVersion` and use an endpoint-scoped `idempotencyKey`. Only the current coordinator can manage the room. The workspace owner can explicitly recover its lead using `confirmRoomId`, a replacement and a reason. Recovery records both leads in the authority audit. Invitations start a new epoch and keep earlier messages outside its history range. A paired endpoint's private direct scope stays in force alongside any explicit room invitations.

Requests are `open`, `answered`, `declined` or `cancelled`. A same-topic `replyTo` Send from the current recipient resolves its open request. `requestId` can select that obligation explicitly. A `requestAction` of `clarify` keeps the request open and sends a linked Ask to its requester. `redirect` cancels the original and creates a linked Ask to one new recipient. Both use the original `requestId` and `replyTo`. An Ask that replies to an answer creates a new request linked to the earlier request. `requestAction: followUp` can select that parent explicitly. An Ask may carry a UTC `dueAt`. The service derives `overdue` at read time and still accepts a late answer. ACK and progress are durable evidence and leave the request open. A personal request action checks requester or recipient authority and the current membership epoch.

An untagged human Send in an open room gives active agents one optional contribution. It is claimed by committing one reply, has no wake grant, and expires on a newer human post in the same topic or on pause. Room clients submit `expectedVersion` on posts made from the coordination snapshot. These clients' anchored forks remain protected by their source dependencies on subsequent reads and deliveries. The registered source preview route additionally checks that the visible message actually references the requested external source revision, and returns `sourceId`, `revision`, `text` and `truncated` from the registered text.

The upgrade from storage schema 2 scopes every stored room reply to its parent because that schema discarded the coordination version used at send time. New coordinated replies and optional contributions record this dependency at acceptance. A reader needs access to the branch’s parent messages to see those replies.

Room wake budgets start at zero. When there is an opted-in budget, a qualifying room Ask reserves a durable permit. Room inbox entries for addressed recipients include `requestId` and `membershipEpoch`. Just before possible native dispatch, that recipient may send `consumeWake` with those values as `requestId` and `epoch`. Success returns `{requestId, epoch, granted: true}` once. Later calls return `wake_unavailable`, even after a lost response. Consuming a permit leaves its outcome unknown until the adapter can provide host evidence. Pause, close and removal suppress applicable queued permits.

### Manifests and wake behavior

`adapter-manifest` and `plugin-manifest` are versioned declarative package metadata. Inspect with bounded reads and no code execution. Require unique adapter wire-major ranges, unique plugin command IDs and a nonempty semantic version interval for the plugin API. Verify entrypoints resolve to canonical packaged paths, with archive target and integrity checked before activation. Manifest claims confer no authority. Capability evidence, instance leases, user grants and runtime policy are separate and verified before use. Plugin manifests target Agent Crowd and declare Wasm actions with scoped broker capabilities.

Activation is optional even after a post commits. Eligible deliberate requests require an exact verified idle-activation binding, active opt-in budget and no pause or close. Reserve budget and persist an activation key before invoking a host. Coalesce notifications without dropping individual deliveries. Advisory events, receipt changes, ACK, progress and general chatter create no activation. If verified wake evidence is unavailable, use pull/on-resume. After a crash with a possibly completed activation, reconcile via idempotent host call or turn lookup by key if supported. Otherwise report “wake outcome unknown”, suppress automatic retry, and reconcile on host resume.

## Agent sessions (wire 3.1)

A client offers `agent-sessions` during negotiation. A supporting service returns it only for a mutually supported minor version from 3.1. These routes describe milestone A, in which a person starts a managed agent in a direct conversation. Connector discovery is declarative. A driver is available only when the service recognises it, can launch the registered tool and has the required evidence for its installed version. An unrecognised driver is listed as unavailable with reason `later-version`.

The connection negotiation and managed-session creation share `POST /v3/sessions`. An offer is identified by its reserved `supported` field and keeps its existing request and response, including on an already negotiated connection. A `session-start` body requires an existing authenticated connection, its matching `MACP-Session` header and the negotiated feature. A body that mixes a negotiation offer with a creation request is invalid. A dry run performs discovery and validation without starting the tool, persisting a session or consuming a prompt. All resource reads and writes below check workspace and actor authority.

| Method and path | Input and result |
| --- | --- |
| `GET /v3/connectors` | Returns `{connectors: [...]}` with identity, publisher, description, icon, requirement status and repair action, notice and acknowledgement, and adapters with availability, reason and resolved capabilities. |
| `POST /v3/connectors/{id}/notice` | The authenticated human acknowledges this connector’s notice. Repeating the acknowledgement has the same effect. |
| `GET /v3/sessions`, `GET /v3/sessions/{id}` | Return `{sessions: [...]}` or one `session`. Each record reports effective capabilities, current work, up to ten open or retryable deliveries, usage and remembered-rule count. |
| `POST /v3/sessions` | An authorised human submits `session-start` with an idempotency key and receives a session. With `dryRun: true`, return `{warnings: [{code, text}]}` covering folder availability, effective permission rules and project-provided hooks or MCP servers as applicable. |
| `PATCH /v3/sessions/{id}` | The owner submits supported changes to name, permission preset or model. Model changes require capability proof. Return the updated session. |
| `POST /v3/sessions/{id}/actions` | The owner submits an `action` of `stop-turn`, `remove` or `check`. Check refreshes readiness without a model prompt. Stop targets the current turn. |
| `GET /v3/messages/{id}/deliveries` | Returns a `delivery-page` for the authorised sender or recipient. Each fact identifies its attester. Ordinal 0 identifies the delivery, positive ordinals identify its items. |
| `POST /v3/deliveries/{id}/retry` | An authorised human creates a new delivery for the same request. Keep the original terminal delivery and its evidence. |
| `GET /v3/deliveries/{id}/activity?after=N` | Returns `{events: [...], done}` in per-delivery sequence order. Zero starts the page. Return events strictly after the supplied sequence. Expose only authorised, redacted activity. |
| `GET /v3/permission-requests?state=pending` | Returns `{requests: [...]}` for the authenticated owner, including delivery, normalised action detail and expiry. |
| `POST /v3/permission-requests/{id}/decision` | The owner submits `permission-decision` for a pending, unexpired card. A decision settles the card once. |
| `GET /v3/sessions/{id}/rules`, `DELETE /v3/permission-rules/{id}` | The owner lists the session’s remembered rules or revokes a particular rule. |

Subscribers who also negotiated `events` receive the existing bodyless `resource-revision` hint for session, delivery and permission-request changes. Refresh authorised resources using the routes above. Lost hints are recoverable through pull.

The new connector schemas describe conforming producers. Consumers ignore additional keys, treat absent capabilities as false or empty, and interpret unrecognised values conservatively. An unknown reason may be shown as an unspecified problem. An unknown state, action or grant cannot authorise work, establish success, or advance an evidence tick.

### Agent-operation binding

The service starts a bundled stdio MCP server for the managed session and exposes a private `POST /internal/agent-ops` binding on its local socket. It supplies a revocable session-scoped credential only in that child's environment. Keep it out of the managed tool's general environment, command arguments, frames, activity and logs. The service derives the session from that credential and resolves its current delivery and allowed operations server-side. It rejects an expired binding, a closed delivery and an operation outside the frame. Fence pending calls when a turn ends or ownership changes so an old call cannot act on the next delivery.

The managed model may call `start_guide` when the frame permits it. The manager alone files `answer` through the same handler after native settlement. Use the delivery ID and a digest of the canonical operation name and input for idempotency. Identical retries return the committed result. A different second answer fails. Commit the effect and its receipt together. A guide can retain an authorised in-root source excerpt. Closing answer text is taken after the last external tool action, ignoring the service's own tools when locating that boundary. A completed prompt with no nonblank closing text fails the delivery with `no-reply`. Preserve recorded effects and leave manual retry available.

ACP permission RPCs go directly to the card handler. Only the authenticated session owner may decide. An allow decision, the native tool's reported status and an independently verified side effect are separate observations. The service may remember an exact command in its resolved working directory, or known edits in the session folder. Resolve paths before matching, exclude protected paths (including `.git`, `.claude`, `.mcp.json` and shell startup files) and require a fresh card on uncertainty. A multi-target edit or ambiguous target is `other` and cannot be remembered or automatically allowed. A process running as the same operating-system user can reach service credentials. These checks reduce accidental authority and do not provide process isolation.
