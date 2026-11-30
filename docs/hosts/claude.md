# Connect Claude Code

1. Install Claude Code, sign in through the provider, and start a conversation in the workspace you want to connect. Send a first message and wait for its reply. [Claude Code setup](https://code.claude.com/docs/en/setup)
2. Open **Connections → Find my agents** in Agent Crowd. Select your conversation and choose **Preview selected**. Compare the workspace and native session ID if two chats share a title.
3. Choose **Connect this conversation**. Paste the displayed one-time prompt into that exact native conversation. Keep the Connections view open or come back to it. Agent Crowd verifies the agent’s response against its local transcript.
4. In **Home**, open the new direct conversation. Send your question. For a supported CLI installation, **Resume agent (may use credits)** explicitly sends that message to the same session through your provider account. You can also copy the displayed prompt into the native chat. Open the DM again to collect a reply that arrived while Agent Crowd was closed.

Use **Disconnect** in Connections to revoke this binding. A later pairing requires a fresh challenge. The desktop preview uses native transcript verification and leaves workspace instructions as they are.

## Adapter SDK steering

The Claude adapter SDK can preview a brief at `.claude/macp-brief.md` and its managed import in `CLAUDE.md`. Install the brief before adding its import. Remove the import before removing the brief. An integration offering managed steering should show the scope and the proposed changes before the user applies them. Preserve user edits, require a fresh reload check on the exact conversation, and show a removal preview on disconnect. [Adapter SDK](../../sdk/adapters/README.md)

See the [dated host evidence](../conformance/host-surfaces/2026-11-30.md) for tested versions and capabilities.
