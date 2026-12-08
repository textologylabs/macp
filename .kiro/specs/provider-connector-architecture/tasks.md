# Tasks: provider and connector architecture

Work on `main` (owner decision, 6 December 2026: no integration branch). After every task run the gates: `uv run --extra dev pytest -q`, `uv run --extra dev ruff check .`, `uv run --extra dev ruff format --check .` and `npm run test:contracts`. Each task's ClickUp card moves to `in progress` when started and `complete` when merged.

- [ ] 0. Restore the formatting gate
  - Run `ruff format` on the 40 files the merged connectors work left unformatted; no other change.
  - _Requirements: none (housekeeping so every later gate starts green)_

- [ ] 1. Process protocol contract (plan R1)
  - [ ] 1.1 Write JSON schemas under `contracts/v3/schemas/process/` for `initialize`, `shutdown`, `provider/*`, `identity/*`, `capability/modes/*`, `capability/wake/*`, `session/*` and `session/event`.
  - [ ] 1.2 Add positive and negative fixtures and run them from the Python and TypeScript contract checks.
  - [ ] 1.3 Write the provider manifest schema `contracts/v3/schemas/provider-manifest.json`, including `connector`, `command` and `processScope`.
  - _Requirements: 2.2, 3.1, 3.2, 3.5, 3.6, 3.7_

- [ ] 2. Process host (plan R2)
  - [ ] 2.1 Build the fake connector program under `connectors/fake` speaking the protocol.
  - [ ] 2.2 Build the process host: start from the manifest, minimal environment, scratch folder, `initialize` check, one channel per process.
  - [ ] 2.3 Add per-request timeouts and size limits; stop and mark unavailable on timeout, crash or protocol error; restart on next need.
  - [ ] 2.4 Support `processScope` `provider` (default) and `session`; stop idle processes.
  - [ ] 2.5 Add the isolation interface with a macOS stub that logs a warning.
  - [ ] 2.6 Point the session manager at a connector client through the host, mapping to the existing `SessionAdapter` types; run the existing session tests against the fake connector.
  - _Requirements: 3.2, 3.3, 3.4, 4.1–4.7, 5.1–5.4, 11.1–11.3, 12.2_

- [ ] 3. Generic ACP connector with Modes (plan R3)
  - [ ] 3.1 Move the ACP driver (`acp.py`, `_acp_events.py`, `_acp_rpc.py`) into `connectors/acp` behind the protocol; it takes its launch command from `initialize`.
  - [ ] 3.2 Move the ACP tests and conformance scenarios with it and make them pass through the host.
  - [ ] 3.3 Add Modes: list, current mode, `session/set_mode`.
  - [ ] 3.4 Remove the in-process driver registry.
  - _Requirements: 5.2, 5.3, 6.1–6.4, 7.3_

- [ ] 4. Provider manifests and registry (plan R4)
  - [ ] 4.1 Write manifests for Claude Code, Kiro and Codex under `providers/`, each naming the ACP connector and its launch command.
  - [ ] 4.2 Replace connector discovery with the provider registry; delete `_BINARIES` and `_DRIVERS`.
  - [ ] 4.3 Add the capability router and the "what can this endpoint do" answer.
  - [ ] 4.4 Retire the old `connectors/macp.*` manifests and `api/builtin-*.json`.
  - _Requirements: 1.4, 2.1–2.5, 7.1, 7.2, 7.4_

- [ ] 5. Open registration and trust (plan R5; can run alongside 1 to 4)
  - [ ] 5.1 Change the endpoint record: `label`, `host_ref`, `trust`, `attested_by`, `fork_of`; replace `Principal.kind`.
  - [ ] 5.2 Open registration with re-registration by token and fork recording.
  - [ ] 5.3 Join requests: short code, owner acceptance, expiry.
  - [ ] 5.4 Attestation records and `identity/attest`; verified at birth for sessions the core starts.
  - [ ] 5.5 Enforce guest scope on directory reads and unprompted sends; standing trust per label; Away presence.
  - _Requirements: 9.1–9.6, 10.1–10.8_

- [ ] 6. Wake on demand
  - [ ] 6.1 On new mail for an endpoint whose provider has Wake, start the provider if needed and call `capability/wake/deliver`; suppress duplicates.
  - [ ] 6.2 Test with the fake connector acting as a provider with Wake.
  - _Requirements: 8.1–8.3_

- [ ] 7. Remove agent knowledge from the core (plan R6)
  - [ ] 7.1 Move or delete `adapters/native_sessions.py`, `adapters/kiro_host.py` and `adapters/connected_host.py`; audit the top-level `adapters/` and `sdk/adapters/` folders.
  - [ ] 7.2 Remove agent names from `api/session_routes.py`, `store/workspace.py`, `ledger/permissions.py` and anything else the test finds.
  - [ ] 7.3 Add the neutrality test: no core import of provider or connector packages, no agent tool names in the core.
  - _Requirements: 1.1–1.3, 12.1_

- [ ] 8. Live acceptance (plan R7)
  - [ ] 8.1 Run the live five-prompt test against a real Claude Code agent through the host and the ACP connector.
  - [ ] 8.2 Run a live Kiro turn over ACP.
  - [ ] 8.3 Probe a Codex ACP adapter and record the result.
  - [ ] 8.4 Record the results in `docs/development/` and tell the owner what landed.
  - _Requirements: 6.4, 12.3_
