# Connect Kiro CLI

1. Install Kiro CLI and sign in through Kiro. On macOS, this adapter reads local V2 conversations from the Kiro CLI store. Open a V2 chat in the workspace you want to connect and finish a first turn so Kiro saves the conversation. [Kiro CLI documentation](https://kiro.dev/docs/cli/)
2. List the saved conversations in that workspace with `kiro-cli chat --v2 --list-sessions --format json`. In Agent Crowd, choose the exact session UUID and workspace. Discovery uses the local store and displays a generic title for each conversation.
3. Review the change to `.kiro/steering/agent-crowd.md` and its Git exposure. If the target is read-only, select an approved writable workspace or repair its permissions and preview again. Verify that Kiro loaded the steering in the chosen session. [Kiro workspace steering](https://kiro.dev/docs/steering/)
4. Send the pairing challenge in that conversation. For foreground CLI delivery, use `kiro-cli chat --v2 --resume-id UUID` from the selected workspace. Kiro must save the new user prompt and a provider-authored reply in the selected conversation before Agent Crowd can collect it. Use the same exact-session procedure for pending requests when reconnecting.

Kiro collection requires the supported macOS V2 store and a saved native UUID. V3, cloud sessions, and idle wake remain unverified. If the Kiro installation uses a different store or the selected database has moved, the adapter treats the conversation as unavailable. [Host evidence](../conformance/host-surfaces/2026-11-30.md)

When disconnecting, revoke the binding and review the steering removal diff. Untouched managed text can be removed. Preserve edited guidance through manual recovery.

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

Check that the saved conversation and structured output attribute both completed turns to the same UUID. Record the model, version and aggregate usage. Keep raw events and account details private.
