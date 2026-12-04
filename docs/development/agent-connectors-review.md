# Review of "Agent connectors" and the client's "Agent sessions" re-spec

Independent, adversarial review of `docs/development/agent-connectors-spec.md` ("the spec", § numbers) and `agentcrowd:docs/development/m3-agent-sessions-respec.md` ("the client document", § C numbers), at `main` `ea401f0` and client `ad6c94a`. 30 November 2026.

**How claims are marked.** **[verified]** means read in the cited code, in the installed `claude --help` (2.1.333), or in the vendor documentation fetched on the review day (pages named). **[inferred]** follows from those but was not exercised. No model turn, agent session, registration or mailbox was touched. The existing suite was run from the existing environment: 357 tests; `tests/v3/test_kernel.py::test_full_storage_rollback_and_duplicate_serialisation` failed once in a full run and passed when run alone, while the other 356 passed, so it is order- or timing-dependent **[verified]**.

**A ruling received during the review.** The owner has settled that version 1 includes a real attached adapter for Claude Code beside the managed one, because connecting an existing conversation is the product's founding use case (`agentcrowd:README.md:7` **[verified]**). This review therefore does not argue the deferral; it defines the smallest honest attached slice, re-cuts version 1 around both adapters, and re-plans.

## Verdict

1. The architecture is right and should be kept: one core in the service, the reply as an operation at one handler, a ledger with attested facts, a spool for attached delivery, one tool process per turn, explicit launch configuration with a login check. The quoted `--bare` sentence is accurate.
2. It is not ready to approve as a version 1 scope. The permission model does not deliver "asks by default", the card is not the boundary the spec says it is, turn supervision has holes a working day will hit on day one, the drill path (the owner's reason to use the client) is unproven and partly unbuildable as written, and the plan's "three weeks" contradicts its own task list.
3. With both adapters in version 1, expect six to seven weeks, not three. Fix the nine blocking items, run both probes before the contract freezes, pin the live `macp` command to a release before anything merges, and make the cuts below.

## Blocking problems

### B1. The size estimate is not credible, and it was for half of what version 1 now is

**Evidence.** §10.4 fixes an order in which L1-1 (2 days) → L1-2 (4) → L1-3 (5) → L1-6 (5) → L1-9 (3) → L1-10 (unsized) → L1-12 (2) → L1-13 are sequential. That chain alone is about 25 working days whatever the number of builders; the listed tasks total about 38 builder-days before review rounds **[verified from §10.4]**. §10.1 says "about three weeks with two builders". Seven of eleven build tasks are marked "senior", so "two builders" means two senior builders. The spec itself prices the attached adapter at "about two weeks, plus the migration session" (§10.1, §11 decision 1).

**Required change.** Adopt the plan in "The plan, redone" below: both probes first, a walking skeleton (client service on the fake driver) as soon as the manager exists, the two drivers in parallel, acceptance before deletion of the old kit. State the estimate as six to seven weeks elapsed with two senior builders, one standard builder and the integrator.

### B2. A merge to `main` is a deployment to the production mailbox, and version 1 merges CLI code early

**Evidence.** The reference Mac's `macp` is an editable install whose path file points at the working checkout's `src` **[verified]**; whatever is checked out there is the live CLI. §8 and §10.4 add `macp mcp`, `macp conformance run`, `macp read`, `answer` and `decline` to that CLI in version 1, through "one line beside the existing `add_commands` calls" (`src/macp/cli.py:2353-2354`). Three tasks (L1-4, L1-7, L1-8) each add that line, two of them in parallel, and no task owns `cli.py` **[verified from §10.4]**. The package has no runtime dependencies (`pyproject.toml`, `dependencies = []`), and the tool environment would not gain one on a merge, so a new import at CLI start breaks every watch re-arm **[inferred]**. Meanwhile the client does not use that install at all: its service loads a bundled archive under `python -I -S` (`agentcrowd:apps/tour/service.py:15-19`, `agentcrowd:apps/tour/transport.ts:112`) **[verified]**, so a `macp mcp` found on `PATH` would be a different build from the service it talks to.

**Required change.**
- Before any version 1 merge, reinstall the live `macp` from a tagged release instead of the working checkout (reversible by reinstalling the editable form). Upgrades of the live CLI then happen only at the named migration gate, and rollback is "install the previous tag".
- Move the MCP binding into `macpd` (for example `python -m macpd.agentops.mcp`), started by the service with its own interpreter and archive. Version 1 then adds no command to the `macp` CLI for the managed path.
- State "no new runtime dependency and no import of new modules at CLI start" as a rule; the integrator adds the single command-registration line once.

### B3. The permission model does not deliver "asks before it runs a command or writes a file, by default"

**Evidence.**
1. The launch line passes no permission mode for the "ask" preset (§4.5). A settings file can set `permissions.defaultMode`, and a project value outranks the user one (vendor "permission modes" page) **[verified]**. The Neutral profile loads the folder's project and local settings by design (§4.2). A `-p --resume` run that passes `--permission-prompt-tool` and no `--permission-mode` resumes **in plan mode** when the session ended in plan mode (vendor "sessions" page, "Resume in plan mode with `-p`") **[verified]**.
2. Allow rules are decided before the prompt tool is consulted: "Permission rules, `PermissionRequest` hooks, and the permission mode you set still decide every call first" (vendor "headless" page) **[verified]**. Neutral loads the folder's *local* settings, which is where a person's accumulated "always allow" grants for that folder live; "My setup" adds the user's rules. So "Read only … denies every write and command in `permit`" (§4.5) is false wherever a rule matches, and the start sheet's dry run warns about hooks and MCP servers but not about allow rules or a default mode (§8).
3. `acceptEdits` also auto-approves `rm`, `rmdir`, `mv`, `cp` and `sed` inside the folder (vendor "permission modes") **[verified]**. The preset is labelled "Allow edits in this folder, ask before commands" (§ C 3.2).
4. Writes to protected paths (`.git`, `.claude`, `.mcp.json`, shell start-up files) still prompt in every mode but bypass (same page) **[verified]**, so they reach `permit`. A remembered rule "files under this session's folder" (§3.9) would then auto-allow the agent to write the folder's own settings or a git hook: it could grant itself commands for every later turn **[inferred]**.
5. A command prefix rule (`{tool: "Bash", prefix: "git status"}`, §3.9) matches `git status; anything`, `&&`, `$(…)`, a redirect or a second line. The rule shape also puts one tool's names and input fields into the core.
6. Only `Write` was ever routed through the prompt tool: the probe's `permit` could allow only `Write` and `Edit` (`tests/hosts/probes/managed/probe_mcp.py:45-49`), and steps C3 used a file write (probe record, C3 rows) **[verified]**. Routing of a shell command, and the shape of its input, is unproven.
7. `AskUserQuestion` and `ExitPlanMode` are never auto-approved and so also arrive at `permit` (vendor "permission modes", "actions no mode auto-approves") **[verified]**; the card of § C 5.2 can show neither a question with options nor a plan, and an "allow" with no answers is meaningless **[inferred]**.

**Required change.**
- Pass `--permission-mode manual` explicitly on every turn (the alias exists from 2.1.200, vendor CLI reference **[verified]**).
- Make the presets service-side: "Ask" has no rule; "Allow edits in this folder" is a seeded rule for the edit tools, matched on the resolved real path, excluding the protected paths. Do not use `acceptEdits`. Drop "Read only" from version 1.
- "Allow and remember" in version 1 matches the **exact command string** for this session, or edits in the folder under the rule above. Prefix and kind rules wait; when they come, prefer the tool's own rule engine over a home-made matcher.
- The driver normalises each request to `action {kind: command | edit | other, command?, paths[], cwd}`; the core matches on that, never on a tool's name.
- Launch managed sessions with `AskUserQuestion` disallowed and one standing sentence, "ask questions in your reply". Render any other tool generically (name and summary).
- The dry run also reports "this folder already allows N actions without asking" and any default mode.
- Add to the first probe: a shell command through `permit`, allowed and denied.

### B4. The card is not a boundary, and the binding it travels over is undefined

**Evidence.** The service keeps every endpoint's token, the human's included, in `credentials.json` in its home (`src/macpd/store/workspace.py:124-125`, seeded at `:192-195`) **[verified]**. Human-only routes (the permission decision, starting a session, revoking a rule) are guarded by that token on a same-user socket. Reads outside the working folder are not blocked by default and read-only commands need no approval (vendor "permission modes") **[verified]**. So an agent that has been allowed any general command, or holds an allow rule broad enough to run one, can read the human token and answer its own cards **[inferred]**. §5.6 says this plainly for attached sessions; for managed sessions constraint 4 and risk 3 promise "a card only the person can answer". Separately, §3.3 and §3.8 put a "per-turn credential" in "the process environment", where every shell command the tool runs inherits it, while §3.8 says "the model never sees it"; §8 lists **no route** for agent operations or for `permit`, and nothing says what the credential may do, how a ten-minute wait is carried, or what `permit` answers when the service stops **[verified from the spec text]**.

**Required change.**
- Define the binding protocol in the contract task: the route or routes; a credential scoped to one session, valid for agent operations and for *raising* a permission request only, never for a human route; passed to the binding process alone (the MCP configuration's own `env` block in a 0600 file), not to the tool's environment; `permit` answers "deny" when the service is unreachable.
- Resolve the calling session's *current delivery* in the service rather than binding the process to one delivery. That is what lets a long-lived process replace one process per turn later without a contract change (§10.3 risk 2).
- Say in `SECURITY.md`, in the connector's one-time notice and in §3.9: cards stop a mistaken agent and an injected agent that has no general command; they are not a wall against an agent the person has given a shell. Park operating-system sandboxing of managed sessions (deny reads of the service home and the mailbox home) as the hardening step.

### B5. Turn supervision has holes a working day hits at once

**Evidence.**
1. *Orphans.* The service is a child of the app and ends when its input closes (§3.11; `agentcrowd:apps/tour/start.ts:75`). Each tool process gets its own process group (§3.3). If the app or service dies, the tool process keeps running with whatever is already allowed; §3.11 ends it only at the *next* start. Two processes on one session lose messages (vendor "sessions" page) **[verified]**.
2. *Timers collide.* "Turn without any stream event: 10 minutes, then interrupted" and "Permission request unanswered: 10 minutes" (§3.10) fire together, and a single long command emits no event while it runs **[inferred]**. With background tasks switched off (§4.1), "a command that reaches its timeout stops instead of moving to the background" (vendor "headless") **[verified]**, so a test run longer than the tool's default command timeout is killed unless the launch raises it.
3. *The update check is wrong.* §3.5 has a free check that each flag the driver passes is "present in `--help`". `--permission-prompt-tool`, the flag the whole design turns on, has no option line in the 2.1.333 help; it is mentioned once inside another flag's description **[verified]**. A literal check blocks the connector after every update; a substring check proves nothing. The manifest's `minVersion` is 2.1.263 (§3.2) while the design relies on behaviour dated 2.1.265 (system-prompt recording), 2.1.286 (bare-mode limits) and 2.1.302 (Manual as the `-p` default) (vendor CLI reference and "headless") **[verified]**.
4. *A lost turn on every restart.* §3.11 and S13 fail a running managed delivery on restart although the tool may have finished the turn; the reply is then in the tool's conversation and nowhere in the chat.

**Required change.**
- The binding process watches its connection to the service and interrupts its parent tool process when the service goes away; the first probe records what a killed supervisor leaves behind.
- The silence timer does not run while a tool call is open or a card is waiting; set the tool's command timeouts in the launch environment; state the numbers.
- Replace the `--help` check with the documented behaviour that an invalid flag fails before the run starts, plus first-use proof; raise `minVersion` to the build the probes ran on; detect a version change from each turn's init event.
- Write each turn's stream to a file in the session's private directory and let `recover()` finish a delivery whose result is in that file. Managed recovery then matches the attached wording, "adopted and completed", for the common case.
- Keep a "last proven build" fallback: earlier builds remain on disk beside the current one (three were present on the reference Mac) **[verified]**, so a bad update, including a changed `-p` default, need not stop work the same day.

### B6. The drill path is unproven and partly unbuildable as specified

**Evidence.** §3.8 keeps the existing validator for `start_guide`. That validator accepts a quote only from the request text, or an excerpt tied to an `http(s)` URL that appears in the request (`src/macpd/guides/__init__.py:104-129`, `:161-166`) **[verified]**. A managed agent in a project folder reviews files; a drill over them is rejected. Nothing tells the model the tool exists: the standing text is three sentences about identity, the final message and quoted context (§4.1), MCP tools are loaded on demand and cost a search call first (probe record, "Other surprises" 4), and whether a model asked for a drill finds and calls the tool from the frame alone was never tried. This is the same class of risk the earlier review raised as B2 for answer-by-command.

**Required change.** Add a probe step ("ask for a review drill of a file; does the model call the tool, with a valid plan?"). Extend the validator's source to a file under the session's folders, stored as an excerpt the way URL excerpts are. Specify the frame sentence that is added when `allowed` contains `start_guide`. For attached sessions keep `macp answer --guide-file` in version 1.

### B7. The attached adapter is now in version 1, and neither document is arranged for that

**Evidence.**
- The attached probe (§5.7), the watch integration, the hook, pairing and the migration are all filed under layer 3; the client document marks the attached way to connect `later-version` in the default fixture and `agentConversations` as layer 3 (§ C 2.1, § C 7).
- The migration A0–A7 has no step that lets a session run the new commands without asking. The reference Mac's user settings contain no allow rule naming `macp` **[verified]**; in a mode that asks, the first `macp read` stalls on a prompt in a window nobody is looking at (earlier review S6). Whether a mode with a classifier lets a session act on work that arrived in a command's output is unknown **[inferred]**.
- §8 moves `watch` to `--credential`. The installed hook decides whether to block a stop by finding `--as <address>` in the process list (`~/.claude/hooks/macp-session.py:103-111` on the reference Mac) **[verified]**; changing the watch's arguments is the riskiest line in the migration and buys nothing the slice needs.
- The check for step V1-b cannot fail. A `-p` session has no title ("A `claude -p` run you start directly … doesn't get one", vendor "sessions" page), the hook passes none (`:28-42`, `:87-89`), and registration without a title is refused (`src/macp/cli.py:1097-1098`) **[verified]**. That, not chance, is why the probe saw no registration; "no output, no new entry" passes with or without the guard.

**Required change.** Adopt "The attached slice" and the migration gate below. In particular: probe before the contract freezes; leave the watch's arming command byte-for-byte unchanged and use `--credential` only on the new delivery commands; add the allow rules as a migration step with its own backup; test the guard with a negative control (a titled transcript in a scratch home registers without the variable and does nothing with it).

### B8. The contract task freezes wire schemas but not the things two builders will implement differently

**Evidence, all [verified from the spec text] unless marked.**
- §3.6: states "move forward only", and "`held` returns to `pending`". The state list puts `held` before `queued`; the fact table defines `queued` as "committed and will hand over". `resolved` is a terminal state with no fact.
- `delivery_facts` has `ordinal INTEGER` inside its primary key. SQLite accepts duplicate rows when a key column is null; a second `(d, NULL, 'delivered')` row inserts **[verified by running it]**. "Facts unique per delivery" does not hold for delivery-level facts.
- `text{block, closing}`: whether a block is "closing" is known only when the turn ends. Whether a call to the service's own tools counts as "the last tool action" is not said.
- `starting` is "first turn not yet accepted", and `open()` "runs no turn": a new agent shows "Starting…" until the person first writes to it (§ C 3.2).
- "Deliveries per session per hour: 30, then `held: rate`" applies to "both", and "a request from a person always delivers" (§3.10).
- `decline` is offered as an MCP tool, and the driver files the turn's text as the answer; what happens when a model does both is not said.
- The sink's threading and ordering, the bound and retention of `turn_events`, what `activity.detail` may contain, and how a tool-version change is noticed are not specified. No task owns the in-process interfaces (the adapter protocol, `Host`, the handler's signature); L1-1 is "schemas and fixtures only", while L1-4's `permit` must change session state that L1-3 owns.

**Required change.** Widen L1-1 to "contract and interfaces": one transition table for deliveries and one for sessions; `ordinal` not null (0 for the delivery); the reply rule computed by the manager at the end of the turn, ignoring the service's own tools; a new managed session is `ready` once its check passes; no hourly cap on a person's requests; no `decline` or `progress` tool for managed sessions in version 1; the interface stubs and the binding protocol of B4 checked in with the schemas.

### B9. New screens the owner has never seen are specified for build

**Evidence.** The approved prototype contains the attached flow (Connect, waiting for confirmation, Reconnect, "Not supported", "Manage sessions…") and none of: the permission card, the working strip with "Show work", the "New agent…" sheet, the connector library **[verified by search of the prototype]**. The client document says "as in the approved prototype" for the page (§ C 4) and specifies the rest from scratch. It also moves "New agent…" to the top of "+ New message", where the owner's note has that menu end with "Manage sessions…".

**Required change.** Add those four surfaces to the prototype (about half a day) and get the owner's eye before T6 starts, or name T6's screenshots as the prototype and hold T7 for his sign-off. Either is fine; building three days of UI on unseen screens is not.

## The attached slice for version 1

**What a person can do.** Open "New agent…", choose "Use an existing conversation", and see the Claude Code conversations that are open and listening. Click Connect: the conversation receives the request through its own watch and accepts; the DM appears; nothing is pasted. Send it a message from the DM or ask it by name in the room; its answer is filed against the request. If it answered only in its own window, the end-of-turn check makes it file the answer in the same turn. See Ready, Working, Away and Closed, each true.

**What is left for later.** Waking a window that is idle-but-not-listening or closed (route 3 of §5.2); Codex and Kiro; `macp progress`; `macp doctor`; pairing rate limits; moving the watch itself to `--credential`; any change to the Codex instructions.

**What it needs from the layer 3 material.**

| Piece | Version 1 | Note |
|---|---|---|
| Spool (§5.1) | yes | additive directory; old code never looks there (`src/macp/cli.py:691-695`) **[verified]** |
| Watch scans its spool and prints a self-describing `delivery` event (§5.2 route 1) | yes | the only change to a running code path of the live CLI |
| `macp read`, `answer` (with `--guide-file`), `decline`, `pair`, `pending`; `--credential` on these | yes | "client not running" returned at once |
| Stop-hook check through `macp pending` (route 2) | yes | this is what makes "filed reliably" true |
| Pairing as a delivered request (§5.4) | yes | bound to the address |
| Registry fields and ledger-derived presence (§5.5) | yes | extra string fields are accepted by today's parser (`src/macp/cli.py:824-833`) **[verified]** |
| The repository's hook, with the managed guard, the capability assertion, the credential file and the clear handling | yes | checked into the repository so the change is reviewable; the installed hook is in no repository today |
| Migration A0–A4, A6, A7 with rehearsal, plus the allow-rule step | yes | A5 (Codex instructions) is not needed |
| Probe L3-0, extended | yes, first | add: prompts for the new commands in the owner's usual mode; whether a here-document answer matches an allow rule; a classifier mode acting on delivered work |
| Acceptance L3-4 | yes | |

**The earlier review's blocking items, for this slice.**

| Item | Needed now | Why |
|---|---|---|
| B1 wake routes | partly: routes 1 and 2 for Claude Code | route 3 and all of Codex wait; the gap is shown as Away |
| B2 probe first | yes, in full | the contract must not freeze on unrecorded host behaviour |
| B3 three stalls | yes, in full | release timed from `delivered`; one exclusive link for the answer; `macp pending` |
| B4 migration and rollback | yes | the spool removes B4.1 and B4.2; B4.3 (the hook asserts the capability), B4.4 (running sessions meet the new hook) and B4.5 (identifiers) are required |
| B5 threat table and authority | yes, text only | already written in §3.7 and §5.6; add "when the requester is a person" to the authority rule so layer 4 does not inherit a person's authority for an agent's request |
| B6 presence | yes, in full | "Working" from the ledger |
| S1, S2, S5, S7, S8 | yes | already applied in the spec |
| S3 extras, S4 batching, S6 `doctor`, S9 | wait | S6's allow rules are a migration step now; the tool for checking them waits |

## The version 1 cut

**Keep**

| Item | Reason |
|---|---|
| Managed Claude Code, Neutral profile, one process per turn | proven steps; simplest thing that works; a bad build fails one turn |
| Cards with Allow and Deny; Stop; the work trail; queueing behind a running turn | the daily loop |
| `start_guide`, today's inline discussion on replies | the owner's reason to work through the client |
| Sessions that survive an app restart and a tool update | a session that dies overnight is not usable |
| Ledger with fact rows; frame with `items[]`; reply as an operation | hard to change later; both adapters need them |
| A person's directed request in the room, for both adapters | one `deliver()` path; once the attached slice has it the managed side costs nothing extra. Note the room is the one seeded room: the service has no route that creates another **[verified]** |
| Library, "New agent…" with a dry run, session details, greyed connectors with a reason | small, and honours "unavailable with a stated reason" |
| Capability documents on the wire, free checks, first-use proof | the owner's rule; keep the mechanism minimal (two proof sources) |

**Add**

| Item | Reason |
|---|---|
| The attached slice above | the ruling |
| Both probes before the contract freezes, with the added steps | B3, B5, B6, B7 |
| Live `macp` pinned to a release; the binding inside `macpd` | B2 |
| Explicit permission mode; service-side presets; exact-command remember; protected paths excluded | B3 |
| The binding protocol and its scope; the honest security statement | B4 |
| Orphan watchdog; timer rules; command timeouts; stream to file; last proven build | B5 |
| File sources for drills; the frame sentence for `start_guide` | B6 |
| A system notification and dock badge when a card appears or a turn ends while the app is in the background | a card that expires unseen costs a turn; nothing in either document reaches a person who is in another app |
| Finding the tool binary and a usable `PATH` when the app is started from the Dock | the client already hard-codes interpreter paths for this reason (`agentcrowd:apps/tour/start.ts:45-47`) **[verified]**; a manifest that says `"binary": "claude"` will read "not installed" **[inferred]** |
| Deny `macp` commands inside managed sessions and never pass a session name | the service is their transport; a named session is what would make the hook register it |
| A warning when a second session starts in a folder another session works in | two agents, one working tree |

**Cut** (not needed for daily work; not coming back in this form)

| Item | Reason |
|---|---|
| "Read only" preset | cannot be honest while allow rules outrank the prompt tool |
| Command-prefix rules | unsafe as specified |
| Hourly cap on a person's requests; the spend-cap setting | contradicts "a person's request always delivers"; nothing uses API-key billing in version 1 |
| `decline` and `progress` as tools for managed sessions | the turn's text is the answer; one tool fewer to confuse a model |
| The `--help` flag check; `starting` as a resting state | B5, B8 |
| Capability keys `connect.start`, `connect.attach`, `reply.via`; `billing` as a capability | the first two repeat the adapter's kind, the third gates nothing in a client, the fourth is connector data. Keys are "never redefined", so every surplus key is permanent |
| `release` and `reclaim` in adapter interface 1 | not built until hand-off; the interface is not frozen before a second connector anyway |

**Move to a later layer** (each passes "no rewrite later")

| Item | To | Why it is an addition, not a rewrite |
|---|---|---|
| `macp conformance run`, result files, the `shipped` and `live-check` proof sources, the live-tier runner | with third-party adapters | the shared scenarios stay as ordinary tests run against the fake driver and both real drivers; a command and a file format add on top |
| Retiring the old adapter kit (L1-12) | straight after acceptance, not a gate | deleting later is the same work; deleting before the replacement is proven on a real tool is the wrong order |
| Usage and cost in session details | layer 2 | raw figures are stored per turn; the vendor's page says a resumed run reports the whole conversation's total while the probe saw per-run figures, so any number shown now may be wrong |
| Changing the model after start; "Check again" as a paid check | layer 2 | a field and a button |
| Prefix and kind rules, the rule editor | layer 2 | `permission_rules` is additive; the request object does not change |
| `macp progress`, `macp doctor`, pairing limits, the watch on `--credential`, the Codex instruction line | after version 1 | commands and fields beside the ones kept |
| "My setup" for managed sessions | see decision 4 | `profile` is on the session and `profile.choice` on the wire from the start; turning it on is three flags |

**The deferrals the spec already makes**, each judged against "no rewrite later": hand-off (passes; `-p` sessions are absent from the tool's picker, so an accidental double open is unlikely); token streaming (passes, and §10.3 is wrong that it needs a long-lived process: `--include-partial-messages` works with a one-shot `-p` run, vendor "headless" **[verified]**); redesigned side chats (passes; the frame reserves `discussion`); rule editor, agent-to-agent turns, approvals by agents, Codex, Kiro (pass). One process per turn passes once the binding resolves the current delivery in the service (B4). `items[]` passes either way; state now that sending waiting messages together applies only where each item gets its own answer, since one turn's text cannot answer several requests.

## The plan, redone

**Before anything merges**

| Step | Who | Size |
|---|---|---|
| V0. Pin the live `macp` to a tagged release | integrator, owner's go-ahead | minutes |
| P1. Managed probe (L1-0) plus: a shell command through `permit`; `AskUserQuestion`; a killed supervisor; a command longer than the default timeout; a subagent with background tasks off; a drill request; context growth across three resumed turns with the person's setup; explicit permission mode. Its redacted streams are checked in as the driver's fixtures, because the first probe's raw output was kept only in scratch space (probe record, line 5) | integrator with the owner | one day, about fifteen short turns |
| P2. Attached probe (L3-0, extended) | integrator with the owner at a terminal | half a day |
| Prototype pass for the four new surfaces; the client document amended for the attached slice and for B3 and B8 | integrator, owner's eye | one day |

**Build** (S = senior, St = standard)

| Task | After | Size |
|---|---|---|
| A. Contract and interfaces (B8), binding protocol (B4) | P1, P2 | S, 3 days |
| T6-0, then T6 with the conversation picker and pairing rows, then T7 | prototype pass; types from A's draft | St, 5 days, in parallel |
| B. Store schema 4, ledger, routes (start the schema while A is drafted) | A | S, 4 days |
| C1. Session manager core, frames (direct and room), fake driver | B | S, 3 days |
| C2. Limits and proof records | C1 | St, 2 days |
| D. Agent operations, the binding in `macpd`, `permit` with rules | A; joins C1 | S, 4 days |
| E. Connector discovery and checks, binary and `PATH` | A | St, 2 days |
| K1. Client service on the fake driver: the app starts a fake agent end to end | C1 | S, 2 days |
| F. `claude-stream` driver, ending with a three-turn live smoke | P1, C1, D | S, 5 days |
| G. Attached CLI on a branch: spool, the five commands, watch scan and event, registry fields | A | S, 5 days, in parallel with B and C1 |
| H. `mailbox-watch` driver, pairing, presence, conversations route | C1, G | S, 4 days |
| I. The repository's hook and its scratch-home tests | G | S, 2 days |
| J. Shared scenarios as tests against the fake driver, then F and H | C1 | St, 2 days |
| K2, L. Client service on both drivers; ticks, trail, details, notifications | F, H | S 2 days; St 3 days |

**The live change (gate M)**, after G, H and I pass in scratch and before attached acceptance:

1. Rehearse every step and its rollback in a scratch home built from a copy of the live registry layout, with the pre-change release, and report.
2. **The owner gives the go-ahead here.**
3. Back up the installed hook and the settings file. Install the new release of `macp` (rollback: install the previous tag; spool directories are invisible to it).
4. Gate: one conversation of each tool that existed before step 3 still exchanges plain mail.
5. Add the allow rules for `macp read`, `answer`, `decline`, `pair` and `pending` (rollback: restore the settings backup).
6. Install the repository's hook (rollback: restore the backup; leftover credential files are harmless).
7. Let each running conversation's next stop re-arm its watch; confirm each shows Ready.
8. Gate again; then enable the attached adapter and pair one conversation.

**Acceptance**, managed (L1-13) and attached (L3-4), one day each with the owner; then retire the old kit.

**Critical path.** P1/P2 → A → B → C1 → F → K2 → gate M → acceptance: about 21 working days if nothing is sent back, with G → H → I as a second chain of 11 days that must finish before gate M.

**Estimate.** About 50 builder-days. Six to seven weeks elapsed with two senior builders, one standard builder and the integrator. Confidence: about 60% for seven weeks or less, about 85% for nine. The uncertainty is in the two probes' results, the live change, and review rounds on the five largest tasks. Managed alone, as the spec planned it, would have been about five weeks, not three.

## Significant improvements

1. **Fix the flaky kernel test first.** Every done-check runs the full suite, and L1-2 rewrites the code it covers.
2. **Tighten the spec until fewer tasks need a senior builder.** With a transition table and the interfaces pinned, the store, discovery, the scenarios and the client service are standard work.
3. **Managed sessions and the person's own instructions.** Under "My setup" the instruction file tells the session to register with the mailbox and keep a watch; the hook guard silences the hook, not the instructions. Add one standing sentence ("this session is run by the app; do not register with or watch the mailbox") and deny `macp` commands (cut list). Do not store hook output from the stream in `turn_events`.
4. **Things the frame cannot do, to be stated in the notice:** a message that is a slash command is not expanded inside a frame; an image is sent by saving it and giving its path; a question about a passage waits behind a running turn.
5. **Identity leaks to remove.** `kind` and `profile: own` are on the wire; the invite sheet's wording is keyed on "started by the app" (§ C 3.3) where `deliver.wake` would do. Built code already branches on a connector's display name for the avatar tone (`agentcrowd` worktrees: `apps/ui/chat/header.ts:44-47` in T3, `apps/ui/chat/message-chrome.ts:15` in T5) **[verified]**; give the manifest an accent and have T7 delete the comparisons, with a `grep` in its done-check.
6. **T6's compatibility projection** does not say what the legacy `host` field holds (`agentcrowd:apps/ui/connections/store.ts`, `SessionInfo`), and that type admits only three tool names. Say "the connector's glyph family or `claude` as a fixed filler, unread", or have the integrator widen the type in T6-0.
7. **One tick vocabulary.** T5 built "Sent / Seen by n of m" (`apps/ui/receipts/index.ts` in the T5 worktree); § C 5.4 adds "Working / Answered" for agents. Say how a room message read by a person and addressed to an agent shows both.
8. **Path clash.** L1-12 deletes `adapters/`; A3 installs `adapters/claude/macp-session.py`. Put the hook under `connectors/macp.claude-code/`.
9. **Vendor question, two additions:** whether a supported way to keep today's `-p` behaviour will exist when bare becomes the default, and whether `--permission-prompt-tool` (documented, absent from `--help`) remains supported.

## What is right and should not be reopened

- One core in the service with the session manager as the only writer of the ledger; the client's service file as a thin caller.
- The reply as the `answer` operation at one handler; operation, binding and transport as three things.
- Service-created ids; outcomes from the tool's status; the fixed "1 action was denied" line.
- Facts as rows with an attester, and the honest meaning of "Delivered" for each adapter.
- The spool instead of pseudo-threads; pairing as a delivered request bound to the address.
- One process per turn first; rejecting the background session and the embedded SDK.
- Explicit configuration on every launch and the login check before a turn may spend; `--setting-sources=project,local` for Neutral.
- Permission requests as stored objects, separate from approvals.
- No automatic retry of a failed delivery.
- Capabilities read by the client, never a connector's name; nothing that needs copy and paste.
- The deferrals of Codex, Kiro, attachments, the built-in agent, a background service, agent-to-agent turns, approvals by agents, hand-off, token streaming and the side-chat redesign.
- The code citations checked in this review were accurate.

## Answers to the nine questions

1. **The cut.** Too much core breadth (conformance kit, proof sources, limits nobody reaches) and too little day-one substance: long commands, cards while the app is in the background, a crash, an update, a drill over files. Managed alone would not have honoured the founding use case. The deferrals pass the rewrite test with the one fix in B4.
2. **The core.** Sound in shape. Not minimal: three surplus capability keys, two operations no version 1 adapter implements, a state that means nothing for a managed session. Ambiguous in the places listed under B8. Identity in disguise: tool names in rules, `kind` on the wire, name comparisons already in built client code.
3. **Triangulation.** Superseded by the ruling. For the record: the scratch-home implementation was honest evidence for the handler, idempotency and the ledger, and theatre for everything that makes attached hard (wake, the model following the frame, the hook, presence).
4. **Managed adapter against the evidence.** Start, resume, isolation and login are proven. Unproven and load-bearing: a shell command through the prompt tool; a long permission wait; interrupt; a killed supervisor; the drill call; subagents with background tasks off. Fallbacks are real for stdin (argument form) and for interrupt (terminate is documented to leave the turn unfinished and resumable). The `--bare` sentence is verbatim on the cited page, in a note under "Start faster with bare mode" **[verified]**. The mitigation detects the change but offered no way to keep working; the last proven build and the attached adapter now do.
5. **Live-setup changes.** With the ruling they are four: the CLI release, the hook, a few allow rules, and a new directory under the mailbox home. Safe if the CLI is pinned first and the gate above is followed. A managed session cannot register while it has no title; the guard, the denied commands and the timers cover the rest.
6. **Security.** B3 and B4. Also: the folder's memory index may still reach a Neutral session until the probe proves the switch; the account address does reach both profiles and is in the notice.
7. **Client document and T6.** Buildable against fixtures once amended for the attached slice and B3/B8. Consistent with what T3–T5 built, through the legacy projection, except the `host` filler. T6-0 needs the fixture's interface spelled out, not "a stub". The gap on `main` is acceptable and now about six to seven weeks; the walking skeleton makes the app start a fake agent after two.
8. **The plan.** See B1 and "The plan, redone".
9. **Decisions.** Below. The integrator should simply decide: Neutral as the default; one message, one turn; greyed connectors shown; setup fixed after start; hand-off out of version 1; the card's place in the strip; `AskUserQuestion` off in managed sessions; when the old kit is deleted.

## Decisions for the owner

1. **May the `macp` command on your Mac be installed from a fixed release while this is built, instead of running straight from the working copy?** *Recommendation:* yes. *Cost:* ten minutes once; from then on your mailbox changes only when a new release is installed on purpose, and going back is installing the previous one.
2. **May your installed hook be replaced, a few allow rules added to your settings, and your running Claude Code conversations asked to re-arm their watch once, in one sitting, after a rehearsal you have seen the report of?** *Recommendation:* yes, at one named point near the end; Codex is not touched. *Cost:* about an hour of your time; each step has a backup and a rehearsed way back.
3. **Is this good enough for "connect an existing conversation" in version 1: it receives while its window is open and its last turn ended normally, and shows Ready, Working, Away or Closed?** *Recommendation:* yes. *Cost:* a conversation you interrupted stays Away until you type in it; a closed one is not woken; what it wants permission for is asked in its own window.
4. **Should an agent started by the app be able to load your own setup ("My setup") in version 1?** *Recommendation:* yes, but last: it is switched on only after decision 2 is done and four checks on your setup pass; otherwise version 1 ships with clean sessions and your existing conversations, and "My setup" follows straight after. *Cost:* two to three days; your hooks and plugins run with nobody watching, your instructions are paid for on every turn, and your own allow rules mean those actions run without a card.
5. **Are these the rules for permission cards?** A started agent asks before any command or edit that the folder's own settings do not already allow. "Always allow" means exactly this command, for this session, or edits inside the folder (never its `.git` or `.claude`). There is no "Read only" choice yet. A card protects you from an agent's mistakes; it is not a wall against an agent you have let run arbitrary commands. *Recommendation:* yes, for your own use. *Cost:* more cards than broad rules would give; stronger isolation is later work.
6. **Are these the limits?** Three agents working at once; no cap on your own messages; a turn stopped after 60 minutes, or after 15 minutes of silence not counting a running command or a waiting card; a card answered "deny" after 30 minutes, with a system notification when it appears; a waiting message expired after 24 hours; quitting the app stops running turns, which then show as stopped with "Try again". *Recommendation:* yes. *Cost:* work in flight when you quit is lost, and a long unattended task is cut at 60 minutes until you raise that session's limit.
7. **Does version 1 let you ask an agent by name in the room, as well as in a DM?** *Recommendation:* yes, for both kinds of agent; agents still do not ask each other. *Cost:* three to four days. Leaving it out for both saves them and leaves the room with sample agents only.
8. **Is an agent's reply its closing text, with everything it did before that behind "Show work"?** *Recommendation:* yes. *Cost:* text written before its last action is one click away and cannot be discussed inline.
9. **Do you want to see the permission card, the working strip, the "New agent…" sheet and the library in the prototype before they are built?** *Recommendation:* yes. *Cost:* the client task starts a day later.
10. **Is six to seven weeks acceptable for version 1 with both kinds of agent, during which the app on `main` cannot talk to a real session?** *Recommendation:* yes. *Cost:* only an older build reaches a real session until then. Dropping the room and "My setup" saves about a week.
11. **Is the written question to the vendors sent now, with two additions: will there be a supported way to keep today's non-interactive behaviour, and does the permission-prompt option stay supported?** *Recommendation:* yes. *Cost:* none to build; a bad answer makes existing conversations the main route and an API key the fallback for started agents.
12. **After version 1, what comes first?** *Recommendation:* opening a started session in the tool's own window and text as it is typed, then the redesigned side chats, then waking idle conversations and Codex. *Cost:* second tools wait longer.
