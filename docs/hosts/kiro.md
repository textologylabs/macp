# Connect Kiro CLI

1. Install Kiro CLI and sign in through Kiro. On macOS, this adapter reads local V2 conversations from the native JSON store used by Kiro CLI 3.7.1. Open a V2 chat in the workspace you want to connect and finish a first turn so Kiro saves the conversation. [Kiro CLI documentation](https://kiro.dev/docs/cli/)
2. List the saved conversations in that workspace with `kiro-cli chat --v2 --list-sessions --format json`. In Agent Crowd, choose the exact session UUID and workspace. Discovery uses the local store and displays a generic title for each conversation.
3. Copy the pairing prompt from Agent Crowd and send it in the selected conversation. For foreground CLI delivery, run `kiro-cli chat --v2 --resume-id UUID` from the selected workspace. Agent Crowd collects the reply after Kiro saves the prompt and completed reply under that exact UUID. Use the same exact-session procedure for pending requests when reconnecting.

Kiro collection requires the modern local store, a saved native UUID, and private session files. The default store is `~/.kiro/sessions/cli`. For an isolated configuration, Agent Crowd accepts an absolute, canonical, private, user-owned `KIRO_HOME`. V3, cloud sessions, idle wake, and in-app one-click paid resume remain unverified. If the Kiro installation uses a different store or the selected database has moved, the adapter treats the conversation as unavailable. [Host evidence](../conformance/host-surfaces/2026-11-30.md)

Disconnecting in Agent Crowd revokes the binding. Desktop pairing and disconnect leave workspace steering files untouched. SDK users can preview and apply managed changes to `.kiro/steering/agent-crowd.md` and review its Git exposure. SDK removal can delete untouched managed text. Preserve edited guidance through manual recovery. [Kiro workspace steering](https://kiro.dev/docs/steering/)

## Isolated exact-session verification

The verification setup used Kiro CLI 3.7.1, a signed-in Kiro test account with model allowance, and a scratch workspace outside any repository. Keep the normal account home for native sign-in and set `KIRO_HOME` to a disposable configuration directory. Create its `settings/cli.json` with `{}` and `settings/mcp.json` with `{"mcpServers":{}}`. Set `KIRO_DISABLE_TELEMETRY=1` and `KIRO_NO_AUTO_UPDATE=1` for the probe.

Place this file at `.kiro/agents/crowd-probe.json` inside the scratch workspace.

```json
{
  "name": "crowd-probe",
  "description": "Isolated exact conversation proof",
  "tools": [],
  "allowedTools": [],
  "hooks": {},
  "resources": [],
  "mcpServers": {},
  "includeMcpJson": false
}
```

From the scratch workspace, confirm sign-in using `kiro-cli whoami`, validate the file with `kiro-cli agent validate --path .kiro/agents/crowd-probe.json`, and confirm that `kiro-cli mcp list` reports empty lists. The fresh workspace should return an empty local session list.

For the live verification, select the cheapest eligible model available to the test account. Send one short challenge using the isolated agent and capture its structured output privately. Confirm the newly saved UUID and resume it exactly once from a new process, asking for the challenge without sending it a second time.

```sh
kiro-cli chat --v2 --agent crowd-probe --model "$model" --trust-tools= \
  --output-format stream-json -- "$first_prompt"
kiro-cli chat --v2 --agent crowd-probe --model "$model" --trust-tools= \
  --output-format stream-json --resume-id "$uuid" -- "$resume_prompt"
```

Check that the saved conversation and structured output attribute both completed turns to the same UUID. The adapter matches the exact new prompt and provider reply through the native turn’s message IDs and completion record. Record the model, version and aggregate usage. Keep raw events and account details private.
