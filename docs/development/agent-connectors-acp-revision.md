# Agent connectors revision proposal

## 1. Summary

The owner selected Claude ACP v1 for the first managed driver, with `claude-stream` as fallback, and ruled that version 1 includes real attached Claude Code. The fallback requires separate proof.
[probe] Baseline READY/refuse/allow established native subscription reuse and routed writes.
[probe] Session MCP/reload established a client-supplied tool and persisted recovery.
Keep one service-owned delivery ledger and both adapters in version 1. Attached Claude Code still needs the real mailbox slice and a rehearsed migration.
Gate Neutral on effective settings isolation; gate My setup separately. Approved shell execution, Dock launch and Stop after text remain open.
Budget 52–55 builder-days, seven to eight weeks with two senior builders, one standard builder and an integrator. Confirm after probes.
[probe] AgentCrowd baseline `docs/development/probes/2026-12-04-claude-acp.md` and result `tools/probes/acp-claude/result.json`.
[probe] AgentCrowd session `docs/development/probes/2026-12-04-claude-acp-session.md` and result `tools/probes/acp-claude/result2.json`; adapter 0.109.0, ACP SDK 2.8.0, Claude Agent SDK 0.3.328.

## 2. The nine blocking problems under ACP

| Problem | Status with ACP | Why | Required change |
|---|---|---|---|
| B1. Plan omits real attached work | stands | [source] Review B1 and “The plan, redone” still apply to the second driver. | Parallel drivers, fake-driver preview, acceptance before retirement. |
| B2. CLI merge can reach production | stands | [source] Review B2 and client `apps/tour/service.py:15–19` distinguish the live CLI from the service bundle. | Pin the live release first, keep managed MCP in `macpd`, give CLI registration one owner. Add zero CLI runtime dependencies and use lazy command imports. |
| B3. Ask can be bypassed by configuration | changed | [probe] Modes confirmed `default`; writes were refused and allowed. Shell allow reached a filesystem error. [source] [Adapter settings/modes][settings] reads its settings before SDK options. | Reassert Manual on setup and load. Prove effective rules, expose bypasses or block Neutral, and use exact session rules. |
| B4. Cards and binding authority | changed | [probe] MCP tool ran via stdio; permissions also arrived directly over ACP. [source] `src/macpd/store/workspace.py:124–125,192–195` on same-user credentials. | Separate ACP permissions from private MCP operations. Document same-user exposure in notice and SECURITY. |
| B5. Supervision loses or leaves work running | changed | [probe] Cancel followed by READY and reload recalling a token; mid-text Stop and orphan cleanup remain open. | Watchdog, distinct timers, durable terminal records, version proof and controlled recovery. |
| B6. File drills and tool discovery | stands | [source] `src/macpd/guides/__init__.py:104–129,161–166`; [probe] MCP tool was a ping. | Validate and store file excerpts, tell the model how to request a guide, and test real guide calls. |
| B7. Attached launch and migration | stands | [source] Review B7 and client §2.1/§7 defer the route and fixture. [probe] Neutral registration counts measure only registration. | Adopt the review slice, preserve watch arming, rehearse rollback and use a titled negative control. |
| B8. Shared contract is underspecified | stands | [source] Review B8 identifies null fact ordinals, turn boundaries and ambiguous transitions. | Define state tables, ordering, outcome mapping and one answer handler. |
| B9. Four UI surfaces need review | stands | [source] Review B9 and client §§3–5. | Review library, New agent sheet, working strip and permission card in prototype before T6. |

## 3. Spec sections to rewrite

**§§2, 3.1–3.7.** Put ACP first in the diagram and manifest. Define the host-owned process group and serialized sink in §3.3. Use a sequence per delivery and a manager-owned terminal classification. Add state tables with explicit slot holds, terminal resolution and ordinal 0 for delivery-level facts. Ready follows successful setup. Gate optional actions on version-scoped proof, and drop the redundant connect/reply/billing capabilities and deferred hand-off verbs.

**§3.8.** Use one agent-operation handler. The ACP session gets a bundled stdio MCP server, launched with the service's interpreter and archive. Propose private socket `POST /internal/agent-ops` authenticated by a revocable session credential in the MCP child environment only. Resolve the current delivery server-side, enforce allowed operations, and reuse delivery id plus input digest for idempotency. Expose only `start_guide` to the managed model where allowed. The manager files closing text through `answer`. Limit directed room delivery to human senders, with no agent approvals in v1. Keep the attached shell/spool binding, including `answer --guide-file`; hold progress for later. Frame instruction: “For a requested drill or walkthrough, call start_guide with the plan and source excerpts, then give a readable reply.” Resolve source files inside session roots and retain the excerpt.

**§3.9.** ACP requests go straight to the service card handler. The fallback may use a private `permit` bridge with raise-only authority and deny on disconnect. Normalize command, edit and other actions. “Ask” seeds no rule. “Allow edits” seeds a session rule for known edit tools with resolved in-root paths, excluding protected paths including `.git`, `.claude`, `.mcp.json` and startup files. Remember exact command plus working directory or eligible edits. Fail closed on uncertain inputs. The owner alone is authorized to decide through the UI. [inferred] Same-user shell access can reach service credentials, so cards limit mistakes and OS isolation is later. Preserve approvals as separate objects.

**§4 in full.** Replace the primary CLI recipes, stream parsing and prompt-tool rules with this mapping. Preserve the old recipes under the fallback, with independent proof.

- **Launch and open.** Start pinned ACP over stdio with absolute executables, trusted working directory and explicit environment. Pass HOME, USER, LOGNAME, deliberate PATH and private temp settings. Exclude injected API keys and tokens from the subscription launch baseline. Keep native sign-in through the unmodified tool and the user's own billing. Keep sign-in and credentials in Claude Code. Review commercial terms before distribution. [source] [Vendor terms][terms] Check version and account before prompting. Initialize v1, advertise only supported client capabilities, then call `session/new(cwd, mcpServers)`, with the bundled stdio MCP descriptor. Set and verify mode `default`. [source] [ACP schema][schema].
  [probe] Baseline initialize/READY and session Modes/MCP tool. Keep Neutral unavailable until tested isolation covers both adapter and SDK settings, project instructions, hooks, MCP, memory and inherited rule sources. SDK options alone are insufficient evidence. [source] [Adapter settings/modes][settings]. Request persistence; store the returned native id against the service id, with folder, profile, version and launch choices. [probe] Baseline ephemeral option and session Reload.
- **Deliver and interrupt.** Submit one text frame via `session/prompt`. Mark Delivered on the first correlated protocol evidence of acceptance, and Seen on first model-derived output. Transport writes and setup notices attest neither. Merge `session/update` text chunks and tool-call patches by sequence and call id. At terminal response use closing text after the last external action, ignoring our own MCP tools when locating that boundary. Map stop reasons separately from tool outcomes. Send `session/cancel`, await prompt settlement, invalidate open cards, and reap the process group after a ten-second grace if needed. [source] [ACP schema][schema].
  [probe] Session Cancel was triggered by a setup update and proved same-session follow-up only.
- **Permission.** Correlate `session/request_permission` to the active prompt and keep the RPC pending while the owner decides. Return the offered one-shot option id for allow or reject; reject on expiry, return cancellation when withdrawn, cancel the turn if a required deny option is absent. Store any remembered rule in the service. Track the decision, tool status and verified side effect separately. Omit form elicitation in v1 and ask the model to use reply text for questions. [source] [ACP schema][schema] and [adapter mode and elicitation setup][settings]; [probe] Baseline Refuse/Allow and session Shell permission.
- **Recover and account.** Keep one supervised adapter process per active session across prompts, with idle eviction. Give an independent watchdog a service-liveness pipe and the process group identity. Reap before relaunch. Use `session/load` with the recorded id, cwd, settings and MCP descriptor; fence replay from the live ledger. Missing saved history after a completed turn means lost. A never-prompted record may be reopened as empty and atomically rebound. Commit a journaled terminal result once; mark incomplete turns failed with manual retry. [source] [Adapter load replay][replay].
  [probe] Session Reload. Store bounded redacted journal events and terminal markers, tool ids/statuses, usage provenance, version proof and process identity. Sum final token counts once per completed turn; keep context occupancy as snapshots and difference cumulative cost only within a continuous interval. Missing usage stays unknown.
  [probe] Session Usage.
  [source] [Adapter token accumulation][usage].

**§§3.10–3.11, 5, 6, 8–10 and client §§2–8.** Recommend review timers over spec timers: three concurrent managed agents, 60 minutes hard, 15 minutes quiet excluding open tool/card time, 30 minutes for cards, 24 hours in queue. Plan a 50-minute command ceiling subject to probe. Quit cancels running work and keeps queued deliveries. Preserve attached wire/spool behavior and make the conversation picker real. Add scoped operation contracts, normalized permission actions, transition/proof fixtures and consistent reason codes. Show recipient Seen separately from agent Working/Answered, permission separately from approval, and attached Away separately from managed Ready. Show effective rules/mode at dry run, including any grants that bypass cards. Badge and notify when backgrounded. Use capabilities, manifest accents and a widened legacy projection. Move the hook into `connectors/macp.claude-code/`. Replace live conformance CLI acceptance with scripted preview acceptance. Move ACP out of layer 5; defer side-chat acceptance.

## 4. Version 1 cut, revised

- **Keep** the review's real attached Claude Code slice: listening picker, delivered pairing, DM and directed room work, Ready/Working/Away/Closed, spool, unchanged watch invocation and stop-hook `pending`. New commands get scoped credentials and rehearsed allow rules. Managed keeps one prompt per request, cards, guides, ordinary shared scenarios and first-use proof.
- **Add** ACP reload and journal reconciliation, watchdog, packaged Dock launch, visible background cards and end notifications, folder collision warning and last proven build selection. Disallow managed mailbox commands and self-registration.
- **Cut** Read only, prefix rules, human hourly and spend caps, managed decline/progress, help-flag scraping and idle Starting. Exclude binary wrapping of sign-in and credential collection.
- **Later** published conformance tooling, usage UI, paid recheck, model changes, rule editor, hand-off, streaming text, side chats, waking absent listeners, Codex, Kiro and wider distribution. My setup ships last only if context cost, rules disclosure, hook guard and no self-registration or stranded work pass after migration. Otherwise ship proven Neutral and attached; this adopts the review over the spec's unconditional setup choice.

## 5. Tasks in dependency order

Run `uv run --extra dev pytest -q` from the MACP root before each merge. Live means the task changes the installed CLI. Start distinguishes implementation from drafting before further owner decisions. The owner must approve pinning before any merge and separately approve migration after reviewing its scratch rehearsal.

| Task and owner files | Size / after | Done-check | Live / Start |
|---|---|---|---|
| Pin release, integrator installation record | minutes / approval | Run the release-pin check below, then the plain-mail smoke | Yes / No |
| Contract draft and flaky test, `contracts/v3/`, `sessions/adapter.py`, `test_contracts.py`, `test_kernel.py` | 3d / now; freeze after probes | `uv run --extra dev pytest -q tests/v3/test_contracts.py tests/v3/test_kernel.py`; client `npm run test:contracts` | No / Yes |
| Store, `macpd/{store,ledger,api}/` | 4d / core draft | `uv run --extra dev pytest -q tests/v3` | No / Yes |
| Managed/attached probes and prototype, evidence, `tests/hosts/test_connector_probe_evidence.py`, client prototype and `tests/ui/connector-prototype.spec.ts` | 2–3d / owner host and UI review | `uv run --extra dev pytest -q tests/hosts/test_connector_probe_evidence.py`; client `npx playwright test tests/ui/connector-prototype.spec.ts`; owner reviews the four screenshots before T6 | No / Drafts only |
| Manager and proofs, `macpd/sessions/` core/fake and `tests/conformance/` | 7d / store | `uv run --extra dev pytest -q tests/v3/test_sessions.py tests/conformance` | No / Yes |
| Operations and discovery, `macpd/{agentops,guides,connectors}/`, manifests | 6d / contract, joins manager | `uv run --extra dev pytest -q tests/v3/test_agentops.py tests/test_mcp_server.py tests/v3/test_connectors.py` | No / Yes |
| T6/T7 and fake preview, client `apps/ui/`, `apps/tour/{service,agents}.py` | 7d / prototype, draft types; preview after manager | `npm run test:contracts`; `npx playwright test tests/ui/connect.spec.ts tests/ui/sessions.spec.ts tests/ui/guides.spec.ts`; `python -m pytest tests/tour` | No / Fixtures only before UI sign-off |
| ACP, `sessions/drivers/acp.py`, `tests/hosts/test_acp.py` and host fixtures | 6d / probes, manager, operations | `uv run --extra dev pytest -q tests/hosts/test_acp.py tests/conformance`; `uv run --extra dev pytest -q -m live tests/hosts/test_acp.py` (three prompts) | No / No |
| Attached branch CLI and hook, `src/macp/{cli,spool,delivery}.py`, connector hook | 7d / attached probe, contract | `uv run --extra dev pytest -q tests/test_spool.py tests/hosts/test_attached_hook.py` in scratch | Branch only / No until attached probe/scope |
| Attached driver, `sessions/drivers/mailbox_watch.py` | 4d / manager, branch CLI | `uv run --extra dev pytest -q tests/hosts/test_mailbox_watch.py tests/conformance` | No / Yes |
| Real bridge and remaining UI, client `apps/{tour,ui}/` | 5d / both drivers, fake preview | `python -m pytest tests/tour`; `npm run test:ui` | No / Yes |
| Migration, acceptance, retirement, integrator runbook, `tests/hosts/test_connector_acceptance.py` and old kit | 2–3d / drivers and client | `macp --version`; `uv run --extra dev pytest -q -m live tests/hosts/test_connector_acceptance.py` before/after migration; `uv run --extra dev pytest -q` after removal | Migration only / No |

For the pin, install from the reviewed release tag and supply its independently verified commit, package version, public repository URL and working checkout to this check. It follows the launcher symlink and uses its absolute environment interpreter, which works with ordinary uv tool and pipx entry points. A launcher without an absolute Python shebang fails verification and needs its actual environment interpreter identified first.

```sh
launcher=$(command -v macp) || exit 1
interpreter=$(sed -n '1s/^#!\(\/[^[:space:]]*\/python[0-9.]*\)$/\1/p' "$launcher")
[ -n "$interpreter" ] && [ -x "$interpreter" ] || exit 1
"$interpreter" -I - "$EXPECTED_VERSION" "$EXPECTED_TAG" "$EXPECTED_COMMIT" "$EXPECTED_REPO" "$LIVE_CHECKOUT" <<'PY'
import json
from importlib import metadata
from pathlib import Path
import sys
import sysconfig
import macp

version, tag, commit, repo, checkout = sys.argv[1:]
assert all((version, tag, commit, repo, checkout))
module = Path(macp.__file__).resolve()
roots = [Path(sysconfig.get_path(key)).resolve() for key in ('purelib', 'platlib')]
assert any(module.is_relative_to(root) for root in roots), module
assert not module.is_relative_to(Path(checkout).resolve()), module
dist = metadata.distribution('macp')
assert dist.version == version, dist.version
assert dist.files and any(Path(dist.locate_file(f)).resolve() == module for f in dist.files)
origin = json.loads(dist.read_text('direct_url.json') or '{}')
vcs = origin.get('vcs_info', {})
assert origin.get('url') == repo and vcs.get('vcs') == 'git'
assert vcs.get('requested_revision') == tag and vcs.get('commit_id') == commit
PY
```

The nine build rows total 49 days. Allow 3–6 more builder-days for review and acceptance fixes. The spec listed about 38 days with a 25-day serial chain. The review budgeted about 50 days with a 21-day critical path. ACP saves CLI stream work but adds isolation, packaging and reload. Allow 27–28 working days on the serial chain before review and scheduling margin: contract (3), store (4), manager/proofs (7), ACP (6), real bridge/UI (5), migration and acceptance (2–3). Run probes alongside the draft and store start; a slip past freeze adds calendar time. Budget seven to eight weeks elapsed, with fallback implementation separately sized if needed.

## 6. Owner decisions

S = spec §11, R = review decisions. Each row gives the recommendation and its cost.

| # / origin | Question | Recommendation and cost | Changed by ACP |
|---|---|---|---|
| 1 S1/S10 R3 | What wake does the agreed attached slice include? | Listening only, subject to scope approval. Interrupted sessions can be Away until used; budget the 11-day parallel attached chain. | No |
| 2 R1 | Pin live CLI first? | Yes. Ten minutes and deliberate upgrades. | No |
| 3 R2 | Migrate live hook and allow rules? | Yes after scratch rehearsal; back up, upgrade, smoke plain mail, install rules/hook, re-arm, smoke again, then pair. Roll back files and release. One owner hour. | No |
| 4 S2 R4 | Include My setup? | Gate it last as in §4. Two to three days and ongoing prompt context. | Yes |
| 5 S3 | Default and fix Neutral at setup? | Yes after isolation proof. Changing profiles requires a new session. | Yes |
| 6 S4 R7 | Include human-directed room requests? | Both adapters, in the seeded room, for human senders only. Agent approvals wait. Three to four days. | No |
| 7 S5 | Batch waiting messages? | One per turn in order. Follow-ups cost a separate turn. | No |
| 8 S6 R5 | Which permission rules apply? | Exact session-only remembers and bounded edits, with disclosed project grants. More cards and repeat grants. | Yes |
| 9 S7/S8 R6 | Which limits and quit behavior? | Use review timers and manual retry, no human hourly cap. Quit loses incomplete work; hard ceiling cuts long work. | No |
| 10 S9 | Defer hand-off? | Yes. Avoid concurrent native opens until hand-off proof. | Yes |
| 11 S11 | When retire the old kit? | After both real acceptances. Old preview connections need reconnection. | No |
| 12 S12 R11 | Ask vendors now? | Yes, ask about ACP/native login and settings, and future subscription billing in non-interactive mode and permission-prompt support for fallback. No build days; an adverse answer can narrow managed scope. | Yes |
| 13 S13 R12 | Which features follow v1? | Review order: hand-off and streamed text, then side chats, wake and Codex. Second tools wait. | Yes |
| 14 R8 | Where does preceding text go? | Show work, with closing text as reply. Earlier text takes a click. | No |
| 15 R9 | Review four prototype surfaces first? | Yes. One day. | No |
| 16 R10 | Accept revised schedule? | Seven to eight weeks; use fake preview early and prior build for real sessions until acceptance. | Yes |

## 7. Probes before the driver build

| Probe | What it decides | Model prompts |
|---|---|---|
| Allow and reject a side-effecting scratch command without the earlier probe write policy | Exact command, actual side effect and refusal. | 2 |
| Separate long scratch command | Tool timeout and service quiet timer. | 1 |
| Clean settings root with native login, plus project/user canaries | Whether Neutral can keep login and exclude inherited hooks, MCP, memory and rules; compare on reload. | 3–4 |
| Packaged app opened from Dock | Executable discovery, account-aware environment, sign-in failure wording and permission round trip. | 2 |
| Cancel after generated text starts, then prompt again | Stop settlement and same-session continuity. | 2 |
| Leave request unanswered ten minutes, then let it expire | In the harness, observe the pending RPC and deny/expiry handling. Verify notification and configured timers in packaged acceptance. | 1 |
| Kill service during granted work, and after terminal journal write | Use a supervisor/journal harness to test cleanup, adoption and partial failures; repeat on the built driver before acceptance. | 2–3 |
| Ask for file drill and walkthrough, including follow-up question and subagent case | Tool discovery, file provenance, no form dependency and unattended-work policy. | 3–4 |
| My setup on three resumed turns plus titled hook controls | Cost/context, actual settings and silent guard. Run control without guard in scratch. | 3 |
| Attached path and command policy | Pairing/wake, usual-mode permissions, here-document answer, classifier, pending reminder and presence. | 4–6 |

If required login, isolation or safe control fails with no supported route, return to the owner before implementing ACP or switching drivers. The earlier shell error alone leaves the result open. [probe] Session Shell permission.

[schema]: https://agentclientprotocol.com/protocol/v1/schema
[settings]: https://github.com/agentclientprotocol/claude-agent-acp/blob/v0.109.0/src/v1/acp-agent.ts#L9764-L9817
[replay]: https://github.com/agentclientprotocol/claude-agent-acp/blob/v0.109.0/src/v1/acp-agent.ts#L2068-L2087
[usage]: https://github.com/agentclientprotocol/claude-agent-acp/blob/v0.109.0/src/v1/acp-agent.ts#L5620
[terms]: https://code.claude.com/docs/en/legal-and-compliance#can-customers-offer-claude-code-in-their-products
