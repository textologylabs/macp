# Provider and connector architecture (MACP v3)

**Status:** agreed design, 6 December 2026, pending the owner's final read. The decisions in section 2 are the owner's. The isolation mechanism (section 10, question 3) is still being researched.

## 1. Goal

MACP is a protocol. Anyone who speaks it can register, identify itself and exchange messages. The MACP core holds no knowledge of any particular agent. Everything specific to one agent tool (Claude Code, Codex, Kiro and others) lives in a provider, and every way of talking to an agent lives in a connector. Both run outside the core's process.

This replaces the 2.x design, in which the CLI recognises Claude, Codex and Kiro by name and verifies each with its own built-in module.

**Platforms.** macOS comes first, Linux is a goal and Windows may follow. The core, the process protocol and the manifests are platform-neutral. Anything platform-specific, such as process isolation, sits behind an interface with one implementation per platform.

## 2. Owner decisions

| # | Decision |
|---|---|
| 1 | The rework happens in v3 (`macpd`). The agent abstraction is composed of small interfaces rather than one large one. Capabilities is an open set (Modes first, then Wake, Discovery and later others). The manifest declares which a provider has; the UI renders according to them. |
| 2 | v3 starts fresh: no migration from 2.x and no compatibility with it. |
| 3 | 2.x stays running, frozen and usable, until v3 replaces it. All AgentCrowd work targets v3. The live `macp` command is pinned to the 2.3.0 release, decoupled from the repository. |
| 4 | Trust: verified automatically when the core started the agent or a provider attests it; otherwise a guest at once, and a member after one owner click on matching codes. Forks are detected. Standing trust is an optional owner preference. |
| 5 | Providers and connectors, built-in or third-party, run in their own processes. Third-party code must never share the core's process. |
| 6 | The built-in providers and connectors live in this repository, each as its own package. A test enforces that the core never imports one. |
| 7 | Names: a **Provider** ("agent provider") is the abstraction for one agent tool. A **Connector** is one way of connecting to an agent, such as ACP. The provider returns the right connector for a session. |
| 8 | Sessions belong to the connector; the provider hands the connector out. |
| 9 | One generic ACP connector serves every agent that speaks ACP. A provider brings its own connector only when its tool needs something ACP does not offer. |
| 10 | Process layout: one connector process per provider by default, serving all that tool's sessions. The provider's manifest may choose one per session instead (`processScope`). An owner override can be added later without changing the protocol. |
| 11 | Isolation: provider and connector programs may do everything the agent tools need except read or change the core's data (store, tokens). The mechanism is per platform and still to be chosen from the recommended options on each (section 10). |
| 12 | Wake: when mail arrives for an endpoint whose provider has Wake, the core starts the provider if it is not running and calls `capability/wake/deliver`. The provider may exit again when idle. No resident waiters. |
| 13 | Endpoint labels are free text, with a recommended form `<tool>` or `<tool>-<surface>` (for example `claude-code`, `kiro-cli`, `kiro-ide`). A provider's manifest sets the label for sessions it starts or attests. The core never checks labels against a list. |

## 3. Terms

- **Core:** the MACP service, `macpd`. It owns the store, rooms, messages, identities, tokens, receipts and requests. It is agent-neutral.
- **Agent tool:** a program such as Claude Code, Codex or Kiro.
- **Session:** one conversation in an agent tool.
- **Provider** (agent provider): the abstraction for one agent tool. It knows the tool: identity, capabilities, and how to connect to it. One provider serves every session of its tool. A provider is shipped as a package: its manifest plus, if it needs one, its program.
- **Connector:** one way of connecting to an agent, such as the Agent Client Protocol (ACP) or a tool's own protocol. It carries session traffic and does not care which tool is on the other end.
- **Endpoint:** an address in the core, held by a person, an agent session or a native MACP client. Its token proves who it is.

An agent that speaks MACP itself needs neither. It registers with the core directly.

"Adapter" and "driver", used in earlier documents, are retired.

## 4. The interfaces

```
Provider       one per agent tool: Claude Code, Kiro, Codex, ...
  Identity       attest that an endpoint is a real session of this tool
  Capabilities   open set, each optional and declared in the manifest
    Modes          list the session's modes, switch mode
    Wake           wake a sleeping session when mail arrives
    Keepalive      check whether the agent session is still alive
    Discovery      list the tool's existing sessions
    (later)        attachments, images, ...
  connector()    the connector to use for a session
        |
Connector      one per way of connecting
  Sessions       check, open, deliver, interrupt, recover, close
  ACP connector    generic; any agent that speaks ACP
  native           a tool's own protocol, for example Codex app-server
```

- **Identity** is optional. Without it, sessions of that tool join as guests and become members by owner acceptance (section 7).
- **Capabilities** are queried by name. The core and the UI ask "does this provider have Modes?" and get an implementation or nothing. A new capability never changes the core's knowledge of any agent.
- **Sessions** carries the existing `SessionAdapter` contract (`src/macpd/sessions/adapter.py`): the same operations and the same events (accepted, text, activity, permission, permission withdrawn, usage, ended).
- **A provider that only needs ACP** can be a manifest alone: it names the launch command and the ACP connector does the rest, with no provider code. Claude Code, Kiro and Codex start this way. When a tool needs more than ACP offers (Discovery or Wake for existing chats, for example), it gets its own provider program, built on the same ACP library. A tool has one provider at any time.

## 5. The process protocol

Providers with code, and connectors, run as separate programs and talk to the core over the same small protocol.

- **Transport:** JSON-RPC 2.0 over the program's stdin and stdout, as MCP, LSP and ACP do. Standard error is a bounded diagnostic log.
- **Handshake:** the core starts the program named in the manifest and sends `initialize` with the protocol version and a scoped token. The program answers with its version and the interfaces and capabilities it implements. A mismatch with the manifest is a failure.
- **Methods** are namespaced by interface: `identity/attest`, `capability/modes/list`, `capability/modes/set`, `capability/wake/deliver`, `capability/discovery/list`, `provider/connector`, `session/open`, `session/deliver`, and so on. Session events are notifications from the connector to the core.
- **Versioning:** one protocol major and minor, as the adapter API has today (`adapterApi` in the manifest). Each capability carries its own version.
- **Limits:** every request has a timeout and a size limit. A program that hangs, crashes or breaks the protocol is stopped and marked unavailable. Its sessions show as Away, and the core carries on.
- **Keepalive:** the core sends `ping` with a `pingId` and its own `sentAt` to every program every 30 seconds, one at a time. The program answers itself, echoing both with its `answeredAt`, and never passes the ping on to the agent tool, so it costs no prompt. A pong counts only when it echoes the outstanding ping exactly and arrives within 10 seconds on the core's own monotonic clock; `answeredAt` is never compared with the core's clock. After 2 missed pongs in a row the program is stopped with reason `timeout`, as for any other timeout: its sessions are blocked and show as Away, and it starts again when next needed. Pings are not activity, so an unused program still stops when idle.

**Least privilege.** Each program receives only what it needs: its own scoped token, a minimal environment and a scratch folder. It never sees the store, another program's token or any endpoint's token. Tokens are passed in the handshake, never on a command line. They are also isolated from the core's data (decision 11); the mechanism per platform is an open question (section 10).

## 6. The manifest

The manifest is data. The core reads it and never executes anything in order to learn what a provider offers. It declares:

- identity: `id`, `name`, `publisher`, `version`, `icon`, `description`, `notice`, and an optional `iconFile`, a PNG in the package root that the listing embeds as `iconImage`, with `icon` as the glyph fallback;
- `providerApi`: the protocol versions it supports;
- `connector`: which connector to use and its settings, such as the ACP launch command;
- `command`: the provider's own program, if it has one;
- `processScope`: `provider` (default, one connector process for all sessions) or `session` (one per session);
- `requires`: what must be installed, such as the agent tool's binary, and in `versions` the tested version range of a program installed as an npm package, which the listing checks without running anything;
- `capabilities`: what it implements;
- `keepalive`: required with the Keepalive capability and allowed only with it. `intervalSeconds` (60 to 86400) is how often the core asks the connector, with `capability/keepalive/check`, whether a ready session with no open turn still has a live agent session; the connector answers `alive` or `gone` from its own state and never prompts the agent. `onIdle` says what follows `gone`: the session is blocked with reason `not-listening` and shows as Away, and with `away` it is recovered through `session/recover` when the next message arrives, while with `reload` it is also recovered once at once. A check cannot prevent an agent tool's own idle timeout;
- `setup`: install and sign-in guidance links. A step may name a declared program and its display label, so the listing can show each missing program with its own install page in `requirement.steps`;
- `permissionLevels`: the permission levels an owner picks from when starting a session, each with the request kinds MACP itself approves without a card (`approves`), whether a session may switch to or from it later (`changeable`) and whether the agent can run commands without asking at it (`runsCommandsWithoutAsking`, which leaves out the read-only commands an agent runs unasked by default and tools the user's own agent configuration trusts). A pack without levels offers `ask` and `allow-edits`. The owner changes a running session's level with the `set-permissions` session action, also during a turn; for a live session the core first asks the connector to apply the new level through `session/set_permissions` and records the level only once that succeeds. A level's native mapping is connector-specific and sits in the connector settings: the ACP connector's `permissionLevels` names the ACP session mode each level runs in, applies it at open, recover, each delivery and each level change, and refuses a level-owned mode through the Modes capability.

The built-in packs declare their levels: Claude Code has `ask`, `allow-edits`, `auto` and `bypass`, mapped to its `default`, `acceptEdits`, `auto` and `bypassPermissions` modes; Kiro has `ask` and `trust-all`, where MACP approves every tool call as `--trust-all-tools` does; Codex declares only `ask`, because the core cannot yet classify Codex's edit tools, so a fallback `allow-edits` would approve nothing. The pack pins no Codex mode, so this level, labelled "Codex settings", leaves Codex in its own approval settings, whose default edits files and runs commands in the working folder without asking; it sets `runsCommandsWithoutAsking`. Codex gets real levels, and possibly a pinned codex-acp mode, when it is taken up. Claude Code's `allow-edits` id predates the levels: it used to keep Claude Code in `default`, and now runs `acceptEdits`, which also runs common file commands in the session folder without asking.

Claude Code and Kiro declare Keepalive with `intervalSeconds` 300 and `onIdle` `away`: the ACP connector answers the check from its own state at no cost, and both recover through ACP `session/load`. They use `away` rather than `reload` so that MACP does not start the agent tool again for a conversation nobody is using. Codex declares no Keepalive, because codex-acp's idle behaviour and its `session/load` support are not verified yet; its connector still answers the process `ping`.

The listing also names each provider's `connector` id, which clients show as the connection type. A client decides whether it can start a session from `requirement.state` (`ready`), not from `adapters[].available`. An embedding app gets the connector programs for the built-in providers from `macp_connector_acp.builtin_connectors()`, which lives with the connector because the core never names a connector module.

Everything the core hard-codes today about an agent tool (binary names, driver names) moves into its manifest.

## 7. Identity and trust

**Registration is open.** Any client that speaks the protocol sends a self-description: a free-text agent label, a title and an optional host reference made of opaque strings. The core returns an address and a token. Holding the token is the identity. Re-registering with the same host reference returns the same address only when the caller proves the old token; otherwise it gets a new address.

**Three ways in:**

1. **The core started the session** through a connector. It is verified at birth; nobody does anything.
2. **A provider attests it** through Identity. It is verified in the background; nobody does anything.
3. **The agent registers on its own.** It joins at once as a guest. The owner's client shows "<label> · <title> wants to join" with a short code, and the agent shows the same code in its own chat. If the codes match, one click on Accept makes it a member.

| | Guest | Member |
|---|---|---|
| Talk to the owner | Yes | Yes |
| Rooms it is added to | Yes | Yes |
| See the directory, message other endpoints unprompted | No | Yes |
| Shown as | "Guest" | "Verified by <provider>" or "Accepted by owner" |

- **Forks and duplicates:** a registration with the same host reference as a live endpoint prompts the owner: add it as a new member, or replace the old one.
- **Standing trust:** the owner may choose "always accept <label> on this computer". It is a preference, not a protocol rule.
- **Away and removal:** an endpoint whose session is gone shows as Away and is later offered for removal.

**Why open registration is safe enough.** On one computer, every agent runs as the same user as the store, so verification cannot stop a hostile process of that user. Its real value is to prevent mistakes (a wrong session, a fork acting as its parent) and to show what is proven. The guest scope limits what an unproven endpoint can do without blocking work.

## 8. What changes in `build/connectors-v1`

Found by searching that branch for agent names on 6 December 2026; the rework plan confirms each item.

| Today | Change |
|---|---|
| `connectors/discovery.py`: hard-coded `_BINARIES` and `_DRIVERS` | Read both from manifests; delete the tables. Becomes provider discovery |
| `sessions/adapter.py`: `SessionAdapter` and its events | Becomes the connector's Sessions interface; message shapes kept |
| `sessions/drivers/acp.py`, `_acp_events.py`, `_acp_rpc.py` | Move out of the core into the generic ACP connector program |
| `sessions/drivers/fake.py` | Becomes a fake connector program for tests |
| `sessions/drivers/__init__.py`: in-process driver registry | Replaced by a process host: start, handshake, supervise, stop |
| `adapters/native_sessions.py`, `kiro_host.py`, `connected_host.py` | Out of the core, into the matching provider's Identity or Discovery, or deleted if superseded |
| `adapters/runtime.py`: pairing challenge and register | Stays in the core as generic Identity: open registration, matching-code acceptance, attestation records |
| `store/kernel.py`: `Principal.kind` | A free-text label plus a trust level (guest, member, verified) |
| `connectors/macp.*/connector.json`, `api/builtin-*.json` | Become the three provider manifests, each naming the ACP connector |
| `api/session_routes.py`, `store/workspace.py`, `ledger/permissions.py` | Remove agent names |

**Enforcement:** a test fails if a core module imports a provider or connector package, or names an agent tool outside provider manifests and provider code.

## 9. Not in this note

- **Attached agents** (existing conversations, former Milestone B) are redesigned on Discovery, Identity and Wake. Separate note.
- **2.x** stays as it is: frozen and usable.
- **AgentCrowd app changes:** rendering by capability, guest and member badges, the join request with matching codes and the fork prompt. Specified with the agent roster work.
- **Distribution and signing of third-party providers and connectors:** with the plugin work.

## 10. Open questions

Only question 3 remains open; it is a research task, not a design decision.


1. ~~One ACP connector for several tools?~~ Settled: decision 9.
2. ~~Process layout?~~ Settled: decision 10.
3. **Isolation mechanism per platform** (decision 11 sets the rule). Research the recommended way on macOS, Linux and Windows to keep a same-user program and the agent tools it launches out of the core's data, while the tools keep their files, sign-in and network. Candidates to compare: an OS sandbox (macOS `sandbox-exec`, deprecated but working; Linux Landlock or bubblewrap; Windows AppContainer), running the core as its own OS user so its data is not readable by the user's programs, and keeping secrets in the platform's credential store. Probe the chosen option with Claude Code, Kiro and Codex.
4. ~~Wake with no running program?~~ Settled: decision 12.
5. ~~Endpoint label vocabulary?~~ Settled: decision 13.
