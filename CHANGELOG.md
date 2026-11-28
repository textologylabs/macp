# Changelog

## Unreleased

- Add `macp seat assume` for an operator-confirmed global take-over when the outgoing agent and its writers have stopped.
- Archive verified partial handovers when recovering an abandoned cooperative release.
- Allow explicitly confirmed outgoing sessions to keep watching while guarding against later write activity.
- Reuse guarded revisions, handover receipts and crash recovery for assumed switches.
- Add one-shot and host-bound watches with per-registration delivery across restarts.

## 1.2.0

- Add guarded ownership transitions with frozen rosters and revision checks.
- Generate and verify handovers, preserve unread material exactly, and record filing receipts before removing handovers.
- Archive and abort a switch before take-over, and recover interrupted mutations from their journal.

## 1.1.0

- Package the MACP 1.1 command-line tool for Python 3.10–3.14 on macOS and Linux.
- Add named session and seat routing, recoverable claims, at-least-once watch events, typed messages, and version negotiation.
- Preserve read access to legacy 1.0 threads and surface messages that need manual handling.
- Verify races, interrupted closes, registration displacement, deadlines, and replay in isolated CLI tests.
