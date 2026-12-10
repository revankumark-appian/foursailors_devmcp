# Release Console: handoff for the implementing agent

You are continuing work on an existing Python project. Read this whole document before changing anything. It is self-contained: the previous session's conversation is not available to you.

Status: **Task 1 is done.** The checkpoint commit `b3a3b7b` ("Checkpoint: independent-ticket picker flow, review panel and board buttons") is pushed on `feature/deployment-mcp`, and the working branch `feature/release-console` was created from it. Start at Task 2.

## 0. Before you start (prerequisites on this device)

- **Repo:** GitHub `revankumark-appian/foursailors_devmcp`. Work on branch `feature/release-console`. **Never change `main`.** The original `mock_jira_app.py` and the current behaviour must keep working on the other branches.
- **Not in git, create locally:**
  - `.env` (see section 6).
  - `.kiro/settings/mcp.json`: the orchestrator reads MCP servers from here. It needs an `appian-devmcp-foursailors` entry (the Appian Dev MCP) and an `appian-deployment` entry (in this repo at `appian-deployment-mcp/appian-deployment-mcp`, started with `uv run --directory <that path> python -m appian_deployment_mcp`, with `APPIAN_SOURCE_DOMAIN`, `APPIAN_SOURCE_API_KEY`, `APPIAN_TARGET_DOMAIN`, `APPIAN_TARGET_API_KEY`, `APPIAN_TARGET_API_VERSION=v3`). Ask the user for the values. **Never print or commit keys or passwords.**
  - The Dev MCP server (`lcp_mcp_server`). On the original machine it is at `C:\Four SAILors`, and a copy is in the repo folder `appian-dev-mcp-server-bundle-2/` (untracked, not in git; see its `INSTALL.txt`; browser login needs `uv run playwright install chromium`). Env vars: `LCP_URL=https://foursailors.appian-sites.net/`, `LCP_AUTH_METHOD=browser` (or `basic` with `USERNAME`/`PASSWORD`, see Task 4).
  - The Appian skill at `.kiro/skills/appian` (the folder is untracked on the original machine, so it is **not** in git). **It is mandatory to load before using any Appian MCP tool that creates or changes objects.** Ask the user to copy it over if it's missing.
- **Python:** `uv` is used everywhere (`uv run ...`). Windows + PowerShell on the original machine.
- The user's `mcp.json` on the original machine contains plaintext API keys and a password. Recommend rotating them when convenient.

## 1. Goal and decisions already made

Build an **Appian "Release Console"** application that replaces the review / deploy / configuration actions currently on the mock Jira board. Real Jira (mock now, real later) only supplies tickets and sends webhooks.

Decisions (do not re-ask):
- **Hosting:** the orchestrator stays on the user's laptop; Appian reaches it through a **tunnel** (ngrok or Cloudflare Tunnel, public HTTPS). Every route must require a token.
- **Config ownership:** the **orchestrator owns** the Jira-to-Appian user mapping and the target environments (domain, API key, API version). The console edits them through protected endpoints. **API keys are write-only: never returned, shown or logged.**
- **Branching:** all work on `feature/release-console`; `main` and the original mock board stay as they are.
- **Mock Jira:** restyle into a new module so it looks like real Jira. It only moves tickets and sends webhooks; no package/deploy UI.
- **Extensibility:** later boards plug in through adapters (Task 15), without touching the picker.
- Console features: Runs list, Run detail with review, Deploy with drift handling, Mark shipped, Release claims, orchestrator health, Settings.

## 2. Working rules (important)

- **Do not run the test suite** (`pytest`) and do not run throwaway verification scripts. The user said it burns credits. Verify with `uv run python -m py_compile <files>`, by reading the diff, and at most one small live smoke check per task. State which checks you skipped. New focused tests may be *written*, but not run unless the user asks. (If asked to run: `Rename-Item .env .env.bak; uv run pytest -q; Rename-Item .env.bak .env`. The `.env` picker settings break about 40 tests otherwise. 824 passed at the last full run; some tests are probably stale after the latest edits, which were committed without a test run.)
- **Ask before:** committing, pushing, deploying to the target environment, deleting Appian objects, installing software.
- **Git:** stage specific files; never `git add .`; never commit `.env`, `state/`, `.kiro/settings/`, or anything with keys.
- **Small Appian edits:** do them directly. Do not launch workflows for them.
- **Appian objects:** load the Appian skill first; validate SAIL (`validateExpression` / `validateDesignObject` / `testRule` / `testInterface`) before saving.
- **Restarting servers on Windows:**
  - Orchestrator: `uv run uvicorn appian_webhook_server:app --port 8000 --loop asyncio` (takes about 20 s to connect both MCP servers).
  - Board: `uv run uvicorn mock_jira_app:app --port 8500 --loop asyncio`.
  - To stop one: find the PID with `Get-NetTCPConnection -LocalPort <port> -State Listen`, stop it **and its parent `uv.exe`**, wait until the port is free, then start the new one. Do **not** start the new process before the old one releases the port, and do not stop and start in parallel tool calls.
  - Check `GET /healthz`.
- PowerShell traps: a comma binds tighter than `+`; `Set-Content -Encoding utf8` adds a BOM; quote inline Python carefully (write a temp script instead, and delete it). Git writes progress to stderr, which PowerShell reports as an error even when the command succeeded.

## 3. System overview

- **Orchestrator** `appian_webhook_server.py` (FastAPI, port 8000, ~4,300 lines). Two workflows:
  - `PackagingWorkflow.run()`: read ticket, resolve app inventory, infer objects from text, expand dependents, gather evidence, decide tiers, review gate, validate, create package, write claims.
  - `DeploymentWorkflow.run()`: drift check, export, inspect with auto-fix of missing objects, deploy, record shipped.
- **Picker modules:** `picker_evidence.py` (pending versions, attribution, work window), `picker_tiers.py` (decision rules), `picker_diff.py` (what changed), `picker_intent.py` + `picker_synonyms.yaml` (does the ticket name it), `picker_graph.py` (required precedents), `picker_deploy.py` (drift and shipped verification), `picker_ledger.py` (SQLite at `state/picker.db`).
- **MCP client** `appian_mcp_client.py`: `McpHub(configs)` with `start(names)`, `stop()` (stops all), `get(name)`, `call(server, tool, args)`, `status()`; `ManagedMcpServer` has `start()`/`stop()`; `ServerConfig(name, command, args, env, disabled)`. Servers are loaded from `mcp.json` (user-level merged with workspace-level).
- **Deployment MCP** `appian-deployment-mcp/.../config.py: load_environments()` reads env vars `APPIAN_<ENV>_DOMAIN`, `APPIAN_<ENV>_API_KEY` (or `_OAUTH_TOKEN`, or `_API_KEY_SOURCE=keychain`), `APPIAN_<ENV>_API_VERSION` (v1/v2/v3, default v2) **at startup**. Adding an environment means restarting that child process.
- **Mock Jira board** `mock_jira_app.py` (FastAPI, port 8500, one file with an `INDEX_HTML` string). Keep it as is; build the restyled one as a new module.
- **Ledger tables** (`picker_ledger.py`): `inflight` (In Progress/Ready times, assignee), `inflight_snapshot` (each object's `lastModifiedOn` at In Progress), `app_baseline`, `claims`, `shipped`, `runs`.
- Docs worth reading: `README.md` (config table and endpoints) and `docs/` (v2 plan).

## 4. How the picker decides (the "final flow", `PICKER_INDEPENDENT_TICKETS=true`)

1. Moving a ticket to **In Progress** records the time and a snapshot of every object's `lastModifiedOn` in the ledger.
2. At **Ready for Test**, candidates are objects the **assignee** saved after In Progress (attribution `mine`; identity is always used when the assignee is mapped).
   - Ticket text names it (name or synonym, `picker_synonyms.yaml`, 4-letter prefix matching) -> **auto**.
   - Not mentioned -> **review** ("changed by the assignee after In Progress but not mentioned").
   - That save already claimed by another ticket -> **review**.
   - Only someone else's work, or the assignee's saves from before In Progress -> **excluded** (with reason).
   - Needed by an auto object and also changed by the assignee -> **auto**.
   - Flags only, never change the decision: test-like names (`TEST_OBJECT_DENYLIST`), types that may need DB scripts or a customization file, unpublished process models, other people's saves on the same object, the assignee's earlier saves that ship along.
3. A ticket whose `target_env` is not a real deployment environment (for example `default`) is measured against `DEPLOY_TARGET_ENV` (`resolve_ledger_env`).
4. Any review item stops the run as `needs_review`. A person decides in the review panel (`POST /runs/{id}/review`).
5. Then validate, `createPackage` + `addPackageObjects`, and write claims (shared across tickets in this mode).
6. **Deploy:** drift check (objects saved after packaging stop the deploy as `needs_attention` unless named in `accept_drift`), export, inspect (auto-fix adds missing source objects, up to 3 passes), deploy, record shipped.

## 5. API contract

Webhook (`POST /webhook/jira?sync=<bool>&dry_run=<bool>`, header `X-Webhook-Token`). Strict: unknown fields are rejected.
- Body: `{ticket_id (^[A-Z][A-Z0-9_]*-\d+$), status ("in progress" | "ready for test"), summary, event_id, timestamp (ISO), metadata: {comments[], target_env, application_name, assignee, appian_objects_to_package?[], expand_dependencies?, expansion_depth?}}`.
- Ready without `sync=true` answers 202 with a `run_id` to poll. The board currently uses `sync=true`.

Existing routes (`_require_token` is currently only on some; **Task 2 fixes that**):
- `POST /runs/{id}/review` body `{reviewer, include[uuid], exclude[uuid], conflict_decisions{uuid: bundle|hold|override}}`.
- `POST /runs/{id}/deploy` body `{target_env, inspect_first=true, accept_drift[uuid]}`; `?sync=true` optional.
- `POST /ledger/mark-shipped` body `{app, env, objects[], note, marked_by}`.
- `POST /tickets/{ticket_id}/release?app=`.
- `GET /ledger?app=`, `GET /runs`, `GET /runs/{id}`, `GET /healthz`, `GET /environments`, `GET /mcp/tools`, `POST /mcp/connect`.

Run report (`GET /runs/{id}`, 50 to 200 KB, too big for Appian): `run_id, ticket_id, state (queued|running|succeeded|failed|needs_review|held), steps[{name,status,detail,data}], selected[], package_uuid, package_name, proposal, review, claims, deploy_state (none|running|succeeded|failed|needs_attention), deploy_target_env, deploy_steps[], deploy_error, deploy_log, ...`.
`proposal`: `{attribution_mode, independent, auto[], review[], excluded[], conflicts[], flags[], warnings[], counts{auto,review,excluded,conflicts,flags?}}`; each entry `{uuid,name,type,tier,reason,reasons[],signals[],origin,confidence,change_summary{summary_text,...},flags[{code,severity,message,versions[],other_tickets[],claimed_by[]}],warnings[]}`.
The drift entries are in the `drift_check` step of `deploy_steps` (`data.drift[{uuid,name,reason,accepted}]`).

## 6. Configuration (`.env`, git-ignored; values are not secret)

```
DEV_MCP_SERVER=appian-devmcp-foursailors
PICKER_MODE=v2
PICKER_INDEPENDENT_TICKETS=true
JIRA_USER_ID_FORMAT=display_name
JIRA_TO_APPIAN_USERS={"Jeevan":"jeevan","Niranjan":"niranjan","Admin":"admin.user"}
PICKER_BASELINE_ISO=<UTC time; everything saved before it counts as shipped. "Z" = UTC; the user is in IST (+05:30)>
WORK_WINDOW_BUFFER_MINUTES=2
DEPLOY_SOURCE_ENV=source
DEPLOY_TARGET_ENV=target
JIRA_WEBHOOK_TOKEN=<generate; Task 2>
```
The ledger's stored baseline wins over `PICKER_BASELINE_ISO` once set. `EVIDENCE_CONFIG = EvidenceConfig.from_env()` is a frozen dataclass read once at import; Task 6 must replace the global.

## 7. Appian facts and gotchas

- Dev site `https://foursailors.appian-sites.net`. The sample app "Project Tracker" has uuid `_a-0000f098-a220-8000-9ba8-011c48011c48_8278`, objects prefixed `PT_`. Source env domain `foursailors.appian-sites.net`, target `foursailors2.appian-sites.net`. Users: `jeevan`, `niranjan`, `admin.user` (the Dev MCP's login, the author of anything the MCP creates).
- Create the console as a **separate** application (suggested name "Release Console", prefix `RC_`). `createApplication` auto-creates `<PREFIX> Administrators` and `<PREFIX> Users` groups; reuse them.
- `a!toJson` rejects null (guard first) and scalars. `a!fromJson` returns values typed "Any Type": use `typename(runtimetypeof(x))` and cast before maths. Lists of maps lose keys when `append`/`a!flatten` start from an untyped `{}`.
- Long text in a MariaDB table: `EXTRA_LONG_TEXT` is a `text` column = 65,535 bytes. Run reports are bigger, so use the slim API (Task 7) or store as a document.
- `addRecordTypeField` often returns ReadTimeout but completes later; verify before retrying; add fields one at a time per record type. Prefer one `createRecordType` call with `createTable: true` and all fields. The MCP cannot run SQL; tables exist only on this site.
- Web APIs: GET cannot run smart services; save-time validation runs rules with null inputs, so guard writes.
- Grid rows need a fixed component count (do not hide a field inside a row; use a placeholder). Do not put `a!applyValidations` on a grid.
- `testInterface`/`createInterface` only evaluate branches that are active under the inputs given; test every branch.
- Integration calls from an interface: **verify in the Task 9 spike** whether GET integrations can be called in an interface expression and POST integrations only from `saveInto` or a process model. If an interface cannot call them, fall back to a small synced record type.
- Tool schemas change with the Dev MCP bundle version; reload a tool's schema if a call is rejected for missing or unexpected arguments.

## 8. Tasks (do in order; each ends with something demoable)

**Task 1: Branch. DONE.** Checkpoint `b3a3b7b` pushed on `feature/deployment-mcp`; `feature/release-console` created from it. `main` untouched.

**Task 2: Token on every route.** One dependency on all routes (including `GET /runs*`, `/healthz`, `/environments`, `/mcp/*`); `secrets.compare_digest`; generate `JIRA_WEBHOOK_TOKEN` in `.env`; add `PUBLIC_MODE=true` to refuse to start without a token. The original board already sends the token (env `JIRA_WEBHOOK_TOKEN`). *Check:* compile; no token -> 401, token -> 200.

**Task 3: Tunnel.** `scripts/start_tunnel.ps1` for ngrok or Cloudflare Tunnel to port 8000 (the user supplies the account token; suggest a reserved domain so the URL does not change). *Check:* from outside the machine, `/healthz` is 401 without the token and 200 with it.

**Task 4 (optional): basic-auth Dev MCP login.** In a throwaway copy of the server entry, set `LCP_AUTH_METHOD=basic` with `USERNAME`/`PASSWORD`; one read call (`listApplications`). The server comments say browser mode exists for SSO-only sites that reject basic, so this may fail. If it fails keep browser mode and tell the user. Never print the password.

**Task 5: Config store.** New module (for example `console_config.py`) with `state/console_config.json`: `{id_format, users{jiraId: appianUser}, environments{name: {domain, api_key, api_version}}}`. Atomic writes; first start seeds from the existing `.env` mapping and the Deployment MCP env block in `mcp.json`. Redacted view function (never returns keys).

**Task 6: Config API + MCP restart.** `McpHub.restart(name, env_overrides)` (stop and start one server). Routes: `GET /config`; `PUT /config/users`; `PUT` and `DELETE /config/environments/{name}`; `POST /config/apply`. A change rebuilds `EVIDENCE_CONFIG` (replace the module global with `dataclasses.replace`) and restarts only the Deployment MCP with env vars `APPIAN_<NAME>_DOMAIN/_API_KEY/_API_VERSION`. Rules: refuse while a deploy is running; do not delete `source` or the default target; normalize the domain (see `normalize_domain`). Never log keys. *Check:* add an environment `test`, see it in `GET /environments`; no key in any response or log line.

**Task 7: Slim read API.** `GET /console/runs?limit=` (id, ticket, state, counts, package, deploy state, times) and `GET /console/runs/{id}` (steps with short details, proposal entries with reasons and flags but without `signals` and evidence blobs, deploy info, drift list). Target under 30 KB per detail.

**Task 8: Action gaps.** `POST /runs/{id}/abandon` (`needs_review` -> `held`; independent mode has no hold dropdown), `POST /ledger/baseline` `{app, env, baseline_at}` (`Ledger.set_baseline`), and make review/deploy/release/mark-shipped accept `reviewer`/`marked_by` from the caller.

**Task 9: Appian skeleton and spike.** Load the Appian skill, create the application, groups, an HTTP connected system pointing at the tunnel URL with the token header. First spike one integration and settle: (a) can the connected system send `X-Webhook-Token` (else send it as an integration header from a secure constant); (b) can an interface call it. Then build the integrations (health, list runs, run detail, review, abandon, deploy, mark shipped, release, baseline, get config, put users, put/delete environment, apply, reconnect). *Check:* `testRule` returns live runs through the tunnel.

**Task 10: Runs page.** Site "Release Console", Runs page: grid (state, ticket, package, deploy state), state filter, auto refresh, link to detail. Guard JSON null/typing traps.

**Task 11: Run detail and review.** Steps, objects by tier with reasons and flags, include/exclude tick boxes, Continue (reviewer = `loggedInUser()`), Abandon. Block an empty package. `testInterface` every branch (needs review, succeeded, failed, held).

**Task 12: Deploy and drift.** Environment dropdown from the orchestrator, Deploy, drift list with checkboxes and "Deploy anyway" (`accept_drift`), Mark shipped, Release claims, each confirmed. A real deploy to the target environment needs the user's approval first.

**Task 13: Settings page (RC Administrators only).** Orchestrator health and Reconnect MCP; user mapping grid (Appian user picker and Jira id); environments editor (name, domain, API key as a write-only password field, API version, Save, Delete, connected indicator).

**Task 14: Restyled mock Jira.** New module (leave `mock_jira_app.py` alone), port 8500 or 8501. Jira-style header, project sidebar, board, issue cards (key, type, priority, avatar), issue view with description, comments, assignee, status transitions, create dialog. Same webhook contract (section 5), fire and forget (no `sync=true`), no packaging UI, an "Open in Release Console" link (config `RELEASE_CONSOLE_URL`).

**Task 15 (future): Board adapters.** An internal ticket-event model, `POST /webhook/{provider}`, a real Jira Cloud adapter (issue key, status change, assignee) and the current format as "generic". One file per board.

**Task 16: Runbook.** A README section: tunnel, token, config, console, branch switching.

Fast path to a working console: 2, 3, 5, 6, 7, 9, 10, 11, 12. Then 13 and 14.

## 9. Known weaknesses (backlog, not blockers)

- A deleted or removed object that shipped before adds a review item to every later run until the ledger is cleaned.
- An unpublished process model can go auto (only a flag) and be claimed but its draft will not export.
- Auto-fix at deploy adds source objects at their current version, including other people's unfinished work, and those are not recorded as shipped.
- `event_id` is not used to de-duplicate webhooks, so a retry can create a second package ("r2").
- A save made between the In Progress drag and the snapshot can be missed.
- An unmapped or mistyped assignee switches to window-only matching (anyone's save in the window counts); there is no warning on the card yet.
- Objects of types missing from the app inventory (groups, folders, decisions, agents, AI skills, robotic tasks) are never picked.

## 10. State of the original machine (for context only)

- The picker's final flow, the record-type relationship diff fix, the target-environment fallback, the board's review panel, comment, Deploy anyway, Mark shipped, Release claims and Reconnect buttons, the `/environments` fix and the `.gitignore` change are all in the checkpoint commit. Tests were not re-run after those changes.
- Test objects left in the Project Tracker app: `PT_CustomerDiscount`, `PT_FormatPercent`, `PT_AuditStamp`. A run for ticket APP-2001 is waiting in review in the local ledger. All safe to ignore.
