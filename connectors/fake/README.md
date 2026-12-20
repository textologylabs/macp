# Fake connector

`fake_connector.py` is a test-only program for the MACP v3 provider and connector process protocol (`contracts/v3/README.md`, section "Provider and connector process protocol"). It reads one JSON-RPC 2.0 message per line on standard input and writes one per line on standard output. It uses the Python standard library only and is not packaged.

The tests in `tests/v3/test_process_host.py` start it through the service's process host. Shared helpers are in `tests/conformance/connectors.py`.

## Arguments

Arguments never carry tokens.

| Argument | Meaning |
| --- | --- |
| `--interfaces a,b` | Interfaces reported by `initialize` (default `session`). |
| `--capabilities name=major.minor,...` | Capabilities reported by `initialize`. |
| `--protocol major.minor` | Protocol version reported by `initialize` (default `1.0`). |
| `--connector-id`, `--connector-settings <json>` | What `provider/connector` answers. |
| `--hang-initialize` | Never answer `initialize`. |
| `--exit-initialize` | Exit with status 3 on `initialize`. |
| `--trace` | Append every received and sent message to `trace.jsonl` in the working directory, with the token replaced. |

## Methods

- `initialize`, `shutdown` (answers, then exits 0), and `provider/connector` when `provider` is among the interfaces.
- `ping`, which records the request and echoes its `pingId` and `sentAt` with an `answeredAt`. The `fake/configure` key `pingAnswer` changes the answer: `echo` (the default), `stale` (answers with the previous ping's id) or `mismatch` (answers with another `sentAt`). `hang: ["ping"]` leaves pings unanswered.
- Every `session/*` verb when `session` is among the interfaces. `session/check` answers the JSON in `<control>/check.json` if it exists, where `<control>` is `connector.settings.control` from `initialize`. `session/recover` writes `<control>/recovered-<session id>`.
- `capability/wake/deliver` when `wake` is among the capabilities. It records the request and answers `{"outcome": "woken"}`, or the configured `wakeOutcome`.
- `capability/keepalive/check` when `keepalive` is among the capabilities. It records the request and answers `{"state": "alive"}`, or the configured `liveness`; `keepaliveError` makes it fail with that reason.
- Test controls: `fake/emit` (send one `session/event` before its answer), `fake/configure` (`deliverError`, `recoverError`, `recoverAnswer`, `ignoreStop`, `hang`, `wakeOutcome`, `wakeError`, `pingAnswer`, `liveness`, `keepaliveError`), `fake/misbehave` (`crash`, `garbage`, `oversize`, `stderr`) and `fake/state` (recorded calls, including `pings` and `keepaliveChecks`, plus `argv`, `environ`, `cwd` and `pid`).
- Anything else answers `-32601`.
