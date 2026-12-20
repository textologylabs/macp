# Design: provider and connector architecture

The agreed design and its 13 owner decisions are in `docs/development/connector-architecture.md`. This file adds what implementation needs: components, data, messages, errors and tests. It does not repeat the rationale.

## Overview

```
macpd (core, agent-neutral)
  store            endpoints, rooms, messages, receipts, requests
  identity         open registration, trust levels, attestations, join codes
  provider registry  reads manifests from provider packages
  process host     starts, handshakes, supervises and stops programs
  capability router  routes capability/* calls to the right program
  session manager  existing manager, talks to connectors through the host
        |  JSON-RPC 2.0 over stdio
  provider programs   optional; identity and capabilities for one agent tool
  connector programs  sessions for one way of connecting
    connectors/acp      generic ACP connector
    connectors/fake     test connector
```

Built-in providers are manifests under `providers/` (Claude Code, Kiro, Codex). Built-in connectors are packages under `connectors/`. Each is its own package, outside `src/macpd`.

## Components

### Provider registry

- Replaces `src/macpd/connectors/discovery.py`. Keeps its bounded, regular-file, no-follow manifest read and its setup URL checks.
- Deletes the hard-coded `_BINARIES` and `_DRIVERS` tables.
- Reads providers from the built-in folder and, later, from installed packages.
- Validates the manifest against a new schema `contracts/v3/schemas/provider-manifest.json`.

### Process host

- Replaces the in-process registry in `src/macpd/sessions/drivers/__init__.py`.
- Starts a program from its manifest's `command`, with a minimal environment, a scratch folder and the isolation interface applied.
- Sends `initialize`, checks the answer against the manifest, and keeps one JSON-RPC channel per process.
- Applies per-request timeouts and message size limits. Kills and marks unavailable on timeout, crash or protocol error.
- Pings every program as a keepalive (`ping`, every 30 seconds, 10 seconds to answer). A pong must echo the ping's id and `sentAt`. After 2 missed pongs in a row the program is stopped with reason `timeout`. Pings are not activity and never reach the agent tool.
- Keys processes by provider, or by session when `processScope` is `session`. Stops idle processes.
- Exposes, for each running program, a client that the session manager and the capability router call.

### Connector client in the session manager

- The session manager (`src/macpd/sessions/manager.py`) keeps its behaviour. It calls a connector client instead of an in-process `SessionAdapter`.
- The client maps `session/*` requests and event notifications to today's `SessionAdapter` types in `src/macpd/sessions/adapter.py`, so the manager's tests carry over.
- Permission requests stay held in the ledger until the owner decides, then are settled with `session/settle_permission`.

### Generic ACP connector

- Built from `src/macpd/sessions/drivers/acp.py`, `_acp_events.py` and `_acp_rpc.py`, moved to `connectors/acp`.
- Reads the ACP launch command and its settings from the `initialize` parameters, which the core takes from the manifest's `connector` block.
- Adds Modes: lists modes from the ACP session, reports the current mode, switches with ACP `session/set_mode`.
- Adds Keepalive: answers `capability/keepalive/check` from its own connection state and sends nothing to the agent.

### Identity

- Built from the pairing parts of `src/macpd/adapters/runtime.py` (challenge, register) and the endpoint records in `src/macpd/store/kernel.py`.
- Open registration, the join code, owner acceptance, attestations and standing trust.
- `Principal.kind` becomes `label` (free text) plus `trust` (guest, member, verified).

### Isolation interface

- One interface, `isolate(command, environment, scratch) -> command`, with one implementation per platform.
- macOS implementation is chosen by the isolation research task. Until then it is a stub that logs a warning.

## Data model changes

Endpoint record (store schema):

| Field | Meaning |
|---|---|
| `label` | Free text from the registration or the provider manifest |
| `title` | Free text |
| `host_ref` | Opaque string, optional; used for re-registration and fork detection |
| `trust` | `guest`, `member` or `verified` |
| `attested_by` | Provider id for `verified`, `owner` for an accepted member, empty for a guest |
| `fork_of` | Address of the endpoint this one may be a fork of, optional |
| `presence` | Ready, Working, Away, Closed (existing states) |

Attestation record: endpoint, attester, evidence (opaque), time. Join request: endpoint, code hash, expiry, state.

v3 starts fresh, so the store schema changes in place with no migration.

## Protocol messages

| Method | Direction | Purpose |
|---|---|---|
| `initialize` | core to program | version, scoped token, connector settings; reply lists interfaces and capabilities |
| `shutdown` | core to program | stop cleanly |
| `ping` | core to program | keepalive; the program answers itself, echoing `pingId` and `sentAt` with its `answeredAt` |
| `provider/connector` | core to provider | which connector to use for a session |
| `identity/attest` | core to provider | evidence that an endpoint is a real session; reply verified or not |
| `capability/modes/list`, `capability/modes/set` | core to connector | Modes |
| `capability/wake/deliver` | core to provider | wake a session for a message |
| `capability/keepalive/check` | core to connector | Keepalive: whether a ready session's agent session is still alive, answered from the connector's own state |
| `capability/discovery/list` | core to provider | existing sessions (attached-agents work, later) |
| `session/check`, `open`, `deliver`, `interrupt`, `recover`, `close`, `settle_permission` | core to connector | sessions |
| `session/event` | connector to core | notification carrying one session event |

Every request and reply has a JSON schema in `contracts/v3/schemas/process/`, with fixtures shared by the Python and TypeScript checks.

## Error handling

- Malformed manifest: provider not listed, reason recorded for Doctor.
- Handshake mismatch, timeout, crash, oversized or malformed message: program stopped, marked unavailable, sessions Away, restart on next need.
- Unknown method or capability: JSON-RPC "method not found", reported to the caller as "capability absent".
- Registration with an unknown token for a live host reference: new address, recorded as a possible fork.

## Testing strategy

- **Contract tests:** the protocol fixtures pass in Python and TypeScript.
- **Process host tests:** with the fake connector: handshake, timeouts, crash, restart and recover, both process scopes, idle stop.
- **Session manager tests:** existing tests run against the fake connector through the host.
- **ACP connector tests:** existing ACP conformance scenarios against the moved connector; the live five-prompt test against a real Claude Code agent; a live Kiro turn; a probe of a Codex ACP adapter.
- **Identity tests:** each way in, guest scope, join codes, fork detection, standing trust.
- **Neutrality test:** fails on any core import of a provider or connector package, and on any agent tool name in the core.
- **Existing gates:** full `pytest`, `ruff check`, `ruff format --check` and `npm run test:contracts` stay green after every task.
