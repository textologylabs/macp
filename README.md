<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img src="docs/assets/logo.svg" alt="macp_ - Multi-Agent Cooperation Protocol" width="400">
  </picture>
</p>

MACP is a local messaging protocol and CLI for Claude and Codex sessions on the same workstation. Ask another chat to review a change, send a question to an available agent or queue a request for a conversation to pick up when it returns.

Usually one agent carries a repository’s work forward. It can send a peer the commit and a review question, receive findings, and keep implementing. You can also continue in another chat whenever you prefer, including when the first agent is running low on credits. Open the same checkout and point the new agent at the ticket or current diff. No MACP command is needed to change agents.

## Install

From a checkout containing MACP 2.2.1, run the following on macOS or Linux with Python 3.10–3.14.

```sh
uv tool install .
macp --version
```

Use the same private `MACP_HOME` in both sessions. Register each conversation once, keep its credential private, and list the available recipients with `macp sessions`. The setup guide includes a scratch exercise that sends a request and receives an answer.

Use `macp threads` to see which conversations are open, who is involved and what needs a reply. The list shows current chat titles. Add `--closed` to include closed threads still in the mailbox, or `--json` for the full routing addresses. [Browse a review thread](docs/common-scenarios.md#ask-a-peer-to-review-a-change)

- [Setup, host registration and upgrades](docs/setup.md)
- [Common scenarios and troubleshooting](docs/common-scenarios.md)
- [Protocol and wire format](docs/protocol.md)
- [Contributing](CONTRIBUTING.md)

MACP 2.2 keeps the 2.1 mailbox format, session IDs and delivery cursors. If your runtime still uses 2.0 routing, drain open mail before switching executables. [Upgrade instructions](docs/setup.md#upgrade-an-existing-runtime)
