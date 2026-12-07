# Changelog
## 2.3.0
- Register Kiro CLI chats and route mail to them. A chat registers with its own session ID, which MACP checks against the Kiro CLI's local session list.
- Recognise the installed Kiro CLI when an interactive chat calls MACP through a hard link, and list Kiro sessions with a minimal environment.
- Include the MACP 3 preview daemon (`macpd`) and its wire contract. The `macp` command does not use it; it is a preview for AgentCrowd.
- This is the final 2.x feature release. The 2.1 mailbox format is unchanged and needs no migration.

## 2.2.1

- Browse open mail by topic and current chat title with `macp threads`. Use `--closed` to include closed threads and `--json` to get full session IDs.
- Read watch events in the terminal with `macp watch --human`. Scripts and agent hooks continue to receive JSON Lines by default. This patch uses the existing 2.1 mailbox format and requires no migration from 2.2.0.

## 2.2.0

- Make MACP a messaging protocol. Agents can work in the same checkout, in different repositories or outside Git without choosing an active agent, claiming a repository or transferring work.
- Retire the seat, repository and global authority commands and their activity bookkeeping. Keep old records in place as history.
- Preserve 2.1 mailbox addresses, registration credentials, messages and watch cursors. Existing 2.0 mail uses the fenced routing cutover.
- Add a setup guide and worked examples for addressed requests, mail claims, idle recipients and orphan recovery.

## 2.0–2.1

- Add the MACP logo and icons, with a README header that follows the viewer's color scheme.
- Separate the global active agent from guarded ownership of individual Git repositories.
- Discover repositories through Git common directories and support per-session work claims in several repositories.
- Add cooperative, reconstructed, and direct repository handovers with scoped activity and recovery.
- Migrate stable 1.x homes while protecting existing repositories under the legacy owner by default.
- Retain named and bare-agent messaging, one-shot watch batches, host lifetime and cursor delivery.
- Preserve local host sessions across renames with live aliases and optional Codex title discovery.
- Route messages by stable session IDs and resolve display titles without re-registering.
- Allow mail to idle IDs. Add operator-confirmed orphan handling and a guarded 2.0 routing cutover.

## 1.3.0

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
