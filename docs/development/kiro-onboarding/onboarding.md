# Kiro CLI V3 terminal onboarding

Rehearse from the onboarding worktree with a fresh private `MACP_HOME`
shared by the test participants. Leave the normal mailbox, installed hooks
and steering alone. Run the focused suite from that checkout.

```sh
PYTHONPATH=src python -m pytest tests/test_kiro_session.py tests/test_kiro_routing.py
```

The suite uses synthetic identity and exercises routing with Claude and
Codex. Real terminal hook ancestry and foreground operation still need
rehearsal. The IDE and Windows are outside this terminal workflow.

## Registration

- **macOS explicit ID.** In the intended V3 terminal chat, type `/session-id`.
  Supply that exact ID, with its `sess_` prefix if shown. MACP requires a
  matching native CLI metadata record.
  [Kiro slash commands](https://kiro.dev/docs/cli/reference/slash-commands/#session-id)
- **macOS and Linux SessionStart.** After a hook rollout is approved, have the lifecycle
  wrapper pass the event directly on stdin. Ordinary `--detect-host`
  leaves stdin unread, and the root `KIRO_SESSION_ID` cannot register a chat.

```sh
# For a first registration, the wrapper supplies a fresh per-chat filename
# in an existing private directory. Run only the line for the chosen path.
umask 077
set -C
macp register --as kiro --host-session "$KIRO_CHAT_ID" --title "Rehearsal" --json > "$NEW_PRIVATE_REGISTRATION"
macp register --as kiro --detect-host --kiro-session-start --title "Rehearsal" --json > "$NEW_PRIVATE_REGISTRATION"
```

Draft profile fragment for separate rollout approval.
[Kiro hook configuration](https://kiro.dev/docs/cli/v3/agent-config/#hooks-field)

```json
{
  "hooks": [{
    "name": "macp-register",
    "trigger": "SessionStart",
    "action": {"type": "command", "command": "/absolute/operator-controlled/bin/macp-kiro-session-start"}
  }]
}
```

The wrapper captures registration JSON directly in private per-chat
storage. Keep credentials and event input out of hook output, history,
logs and mail. Evidence checks prevent accidental mix-ups under the local
trust model. An intentionally forged event or another existing chat's
explicit ID can still misdirect registration.

Verify distinct routes for separate or forked chats, refusal of missing
metadata on macOS, and a stable address after resuming. Renew a live
registration with its existing address and token. Duplicate enrollment
while live is refused. Return from idle rotates the token.

## Foreground delivery and rollback

```sh
macp watch --as "$MACP_ADDR" --token "$MACP_TOKEN" --minutes 0
macp watch --as "$MACP_ADDR" --token "$MACP_TOKEN" --until-event
```

Handle each batch and rearm. The foreground wait scans every five seconds
for up to 60 minutes. After timeout, ask the terminal agent to
`check messages`. PID attachment and automatic wake are unsupported.
[Steering draft](steering.md)

Record the platform, CLI version and rehearsal results before requesting
live rollout approval. Before rollout, stop test watchers and set aside
the scratch worktree and mailbox to roll back. After an approved rollout,
stop Kiro watchers and restore the previous executable and steering or
hook files changed by that rollout. Use the route's own credential if
retirement is required, and preserve existing mailbox history.
