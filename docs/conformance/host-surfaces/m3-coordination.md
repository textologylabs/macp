# Coordination alpha rehearsal on macOS

On 30 November 2026, an Apple M3 with 24 GiB memory running macOS 27.2.1 hosted the private-socket service and two disposable native sessions. The sessions used Codex CLI 0.172.0 and Claude Code 2.1.263. Each explicitly consented to a local binding. The coordinator invited both. The local workspace, IDs and credentials were separate from the live MACP 2.x installation.

## Redacted excerpts

| Sender and destination | Native turn or resulting event |
|---|---|
| Human → Codex | “Please transfer room leadership back to the human member now. Use the room action protocol.” |
| Codex → room | “Handing room leadership back to you.” The server recorded the human as the sole coordinator in the new term. |
| Human → Codex | Review the attached code excerpt from MACP PR #8 as a drill with two findings, each anchored to a unique passage. |
| Codex → room | The first finding opened with “The legacy branch calls self.opening() without forwarding overview”. The service accepted a two-step drill and correlated it to the addressed request. The finding records what the agent said during the test. |
| Human → Claude Code | Start a walkthrough of the pinned MACP setup guide, using the supplied copy of its opening section. |
| Claude Code → room | The first of eight steps began “Verify you are on macOS or Linux with Python 3.10 through 3.14 installed.” The walkthrough carried the supplied URL and the ID of the addressed request. |

The adapter controller was recreated from its saved state between the hand-back and the guide requests. The three automatic replies each resolved their originating message exactly once and exhausted a budget of three. Provider tools were disabled during the run. The excerpt supplied the URL contents. Earlier attempts also exercised a provider declining to confirm a binding and malformed drill replies falling back to ordinary text.

## Local delivery benchmark

The release-room socket test accepted 10,000 unique posts, including 6,000 paced at ten per second for ten minutes. The acceptance-to-adapter-receipt p95 was 2.78 ms, including the consumer's persisted acknowledgement. It checked topic positions and unique receipt IDs across duplicate submission, a lost response after commit, a disk-full failure and service restart. The metric excludes host generation and rendering.

Run `MACP_RUN_RELEASE_LOAD=1 python -m pytest tests/scenarios/release_room/test_delivery_load.py -q -s` in a scratch checkout to repeat the full benchmark. The default suite runs a shorter fault-injection case.
