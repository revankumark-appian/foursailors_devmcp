---
inclusion: auto
name: release-console
description: Context, decisions, working rules, API contract and Appian gotchas for building the Appian Release Console, the tunnel/token hardening, the orchestrator config API and the restyled mock Jira on branch feature/release-console. Use when working on the Release Console spec or the foursailors_devmcp orchestrator, object picker or mock Jira board.
---

# Release Console: project context and working rules

The task list is in `.kiro/specs/release-console/tasks.md`. Read this file first, then follow the tasks in order.

Status: Tasks 1, 2, 5, 6, 7 and 8 are done; Task 3 has its script and README but is blocked on a reachable tunnel (this network blocks Cloudflare's port 7844; use ngrok, which needs the user's free account). New modules: `console_config.py` (store, seeding, redaction), `console_views.py` (slim views). The console config file `state/console_config.json` now wins over `JIRA_TO_APPIAN_USERS` and the mcp.json Deployment env block. On this machine the Dev MCP entry is named `appian-devmcp` (`.env` updated), the Appian skill was copied from `C:\Users\revankumar.k\hackathon_server\skills\appian`, and `tools/` holds `cloudflared.exe` and `ngrok.exe`.
Earlier: Checkpoint commit `b3a3b7b` is on `feature/deployment-mcp` and the working branch `feature/release-console` was created from it. Task 2: one `require_token` dependency on the whole app (every route, 401 without `X-Webhook-Token`), `PUBLIC_MODE`, token generated into `.env`; `mock_jira_app.py` got one change only (the `/healthz` and `/environments` proxies now send the token too).

## Working rules (apply to every task)

- **Never change `main`.** All work is on `feature/release-console`. The original `mock_jira_app.py` and the current behaviour must keep working.
- **Do not run `pytest` and do not run throwaway check scripts.** The user said they use too many credits. Verify with `uv run python -m py_compile <changed files>`, by reading the diff, and at most one small live smoke check per task. Say which checks you skipped. You may write focused tests, but do not run them unless the user asks. (If asked: `Rename-Item .env .env.bak; uv run pytest -q; Rename-Item .env.bak .env`. The `.env` picker settings break about 40 tests otherwise. Some tests are probably stale: the last edits were committed without a test run.)
- **Ask before:** committing, pushing, deploying to the target environment, deleting Appian objects, installing software.
- **Git:** stage specific files only; never `git add .`; never commit `.env`, `state/`, `.kiro/settings/`, `.kiro/skills/`, or anything containing keys.
- **Secrets:** never print or commit API keys or passwords. API keys in the new config store are write-only: never returned by an API, shown in a UI, or logged.
- **Small Appian edits:** do them directly. Do not launch workflows for them.
- **Appian objects:** the Appian skill at `.kiro/skills/appian` is mandatory before any Appian MCP tool that creates or changes objects. Validate SAIL (`validateExpression`, `validateDesignObject`, `testRule`, `testInterface`) before saving.
- **Restarting servers on Windows PowerShell:**
  - Orchestrator: `uv run uvicorn appian_webhook_server:app --port 8000 --loop asyncio` (about 20 s to connect both MCP servers).
  - Board: `uv run --env-file .env uvicorn mock_jira_app:app --port 8500 --loop asyncio` (the board does not read `.env` itself; without `--env-file` it sends no token and gets 401).
  - Stopping a `control_pwsh_process` terminal does not stop uvicorn: also stop the port's PID and its parent as below.
  - Long `Test-NetConnection` probes block the shared shell for minutes: use a `TcpClient` with a short `Wait()` in a background terminal. Background terminals' output can lag or show the wrong command; for multi-step checks write results to a file under `state/` and read it, then delete it.
  - Local smoke tests of routes without the token: start the orchestrator with `$env:JIRA_WEBHOOK_TOKEN = ' '; $env:PUBLIC_MODE = 'false'` (a blank token counts as unset; real env wins over `.env`). Only with no tunnel running.
  - Never read the token into a shell variable or a command line (the IDE blocks it). Check auth by looking for 401 without the token, and use the board's `/api/health` and `/api/environments` (port 8500) to confirm the token path works.
  - In Windows PowerShell `sc` is an alias for `Set-Content` (it blocks the shell waiting for input; send empty commands to clear it). Do not name helpers `sc`, `gc`, `ls` etc.
  - To stop one: find the PID with `Get-NetTCPConnection -LocalPort <port> -State Listen`, stop it and its parent `uv.exe`, wait until the port is free, then start the new one. Never stop and start in parallel tool calls. Then check `GET /healthz`.
  - PowerShell traps: a comma binds tighter than `+`; `Set-Content -Encoding utf8` adds a BOM; git writes progress to stderr, which PowerShell reports as an error even on success. For inline Python, write a temp script and delete it.

## Prerequisites on a new device (not in git)

- `.env` (see Configuration below).
- `.kiro/settings/mcp.json` with an `appian-devmcp-foursailors` entry (the Dev MCP, `lcp_mcp_server`) and an `appian-deployment` entry (in this repo: `uv run --directory appian-deployment-mcp/appian-deployment-mcp python -m appian_deployment_mcp`, env `APPIAN_SOURCE_DOMAIN`, `APPIAN_SOURCE_API_KEY`, `APPIAN_TARGET_DOMAIN`, `APPIAN_TARGET_API_KEY`, `APPIAN_TARGET_API_VERSION=v3`). Ask the user for the values.
- The Dev MCP server. On the original machine it is at `C:\Four SAILors`, with a copy in the repo folder `appian-dev-mcp-server-bundle-2/` (untracked; see its `INSTALL.txt`; browser login needs `uv run playwright install chromium`). Env: `LCP_URL=https://foursailors.appian-sites.net/`, `LCP_AUTH_METHOD=browser` (or `basic` with `USERNAME` and `PASSWORD`, see Task 4).
- The Appian skill folder `.kiro/skills/appian` (untracked, so not in git). Ask the user to copy it if missing.
- `uv`, Python, Windows PowerShell. The original `mcp.json` holds plaintext keys; suggest rotating them.

## Goal and decisions (do not re-ask)

Build an Appian "Release Console" that replaces the review, deploy and configuration actions on the mock Jira board. Jira (mock now, real later) only supplies tickets and sends webhooks.

- **Hosting:** the orchestrator stays on the user's laptop; Appian reaches it through a tunnel (ngrok or Cloudflare Tunnel, public HTTPS). Every route requires a token.
- **Config ownership:** the orchestrator owns the Jira-to-Appian user mapping and the target environments (domain, API key, API version). The console edits them through protected endpoints.
- **Mock Jira:** restyled in a new module so it looks like real Jira. It only moves tickets and sends webhooks. No package or deploy UI on it.
- **Extensibility:** other boards plug in through adapters (Task 15), without changing the picker.
- Console features: Runs list, Run detail with review, Deploy with drift handling, Mark shipped, Release claims, orchestrator health, Settings.

## System overview

- **Orchestrator** `appian_webhook_server.py` (FastAPI, port 8000, about 4,300 lines):
  - `PackagingWorkflow.run()`: read ticket, resolve app inventory, infer objects from text, expand dependents, gather evidence, decide tiers, review gate, validate, create package, write claims.
  - `DeploymentWorkflow.run()`: drift check, export, inspect with auto-fix of missing objects, deploy, record shipped.
  - `_require_token(provided)` exists but is only called on some routes. `EVIDENCE_CONFIG = EvidenceConfig.from_env()` is a frozen dataclass read once at import. `lifespan` starts the MCP servers through `hub.start([DEV_MCP, DEPLOY_MCP])`.
- **Picker modules:** `picker_evidence.py` (pending versions, attribution, work window), `picker_tiers.py` (decision rules), `picker_diff.py` (what changed), `picker_intent.py` + `picker_synonyms.yaml` (does the ticket name it), `picker_graph.py` (required precedents), `picker_deploy.py` (drift and shipped verification), `picker_ledger.py` (SQLite `state/picker.db`: `inflight`, `inflight_snapshot`, `app_baseline`, `claims`, `shipped`, `runs`).
- **MCP client** `appian_mcp_client.py`: `McpHub(configs)` with `start(names)`, `stop()` (stops all), `get(name)`, `call(server, tool, args)`, `status()`; `ManagedMcpServer.start()/stop()`; `ServerConfig(name, command, args, env, disabled)`; servers come from `mcp.json`.
- **Deployment MCP** (`appian-deployment-mcp/.../config.py`, `load_environments()`): reads `APPIAN_<ENV>_DOMAIN`, `APPIAN_<ENV>_API_KEY` (or `_OAUTH_TOKEN`, or `_API_KEY_SOURCE=keychain`) and `APPIAN_<ENV>_API_VERSION` (v1/v2/v3, default v2) **only at startup**. Adding an environment means restarting that child process.
- **Mock Jira board** `mock_jira_app.py` (FastAPI, port 8500, single file with an `INDEX_HTML` string, tickets in memory). Leave it untouched.
- More docs: `README.md` (config table, endpoints) and `docs/`.

## How the picker decides (`PICKER_INDEPENDENT_TICKETS=true`, the final flow)

1. Moving a ticket to **In Progress** records the time and a snapshot of every object's `lastModifiedOn`.
2. At **Ready for Test**, candidates are objects the **assignee** saved after In Progress (identity is always used when the assignee is mapped):
   - ticket names it (name or synonym, 4-letter prefix matching) -> **auto**
   - not mentioned -> **review**
   - that save already claimed by another ticket -> **review**
   - only someone else's work, or the assignee's saves from before In Progress -> **excluded**, with a reason
   - needed by an auto object and also changed by the assignee -> **auto**
   - flags only, never changing the decision: test-like names (`TEST_OBJECT_DENYLIST`), types that may need DB scripts or a customization file, unpublished process models, other people's saves on the same object, the assignee's earlier saves that ship along
3. A ticket whose `target_env` is not a real deployment environment (for example `default`) is measured against `DEPLOY_TARGET_ENV` (`resolve_ledger_env`).
4. Any review item stops the run as `needs_review`; a person decides through `POST /runs/{id}/review`.
5. Then validate, `createPackage` + `addPackageObjects`, write claims (shared across tickets in this mode).
6. **Deploy:** drift check (objects saved after packaging stop the deploy as `needs_attention` unless listed in `accept_drift`), export, inspect (auto-fix adds missing source objects, up to 3 passes), deploy, record shipped.

## API contract

Webhook `POST /webhook/jira?sync=<bool>&dry_run=<bool>`, header `X-Webhook-Token`. Unknown fields are rejected.
- Body: `{ticket_id (^[A-Z][A-Z0-9_]*-\d+$), status ("in progress" | "ready for test"), summary, event_id, timestamp (ISO), metadata: {comments[], target_env, application_name, assignee, appian_objects_to_package?[], expand_dependencies?, expansion_depth?}}`.
- Ready without `sync=true` answers 202 with a `run_id` to poll. The board currently uses `sync=true`.

Existing routes:
- `POST /runs/{id}/review` `{reviewer, include[uuid], exclude[uuid], conflict_decisions{uuid: bundle|hold|override}}`
- `POST /runs/{id}/deploy` `{target_env, inspect_first=true, accept_drift[uuid]}`
- `POST /ledger/mark-shipped` `{app, env, objects[], note, marked_by}`
- `POST /tickets/{ticket_id}/release?app=`
- `GET /ledger?app=`, `GET /runs`, `GET /runs/{id}`, `GET /healthz`, `GET /environments`, `GET /mcp/tools`, `POST /mcp/connect`

Run report (`GET /runs/{id}`, 50 to 200 KB, too large for Appian): `run_id, ticket_id, state (queued|running|succeeded|failed|needs_review|held), steps[{name,status,detail,data}], selected[], package_uuid, package_name, proposal, review, claims, deploy_state (none|running|succeeded|failed|needs_attention), deploy_target_env, deploy_steps[], deploy_error, deploy_log`.
`proposal`: `{attribution_mode, independent, auto[], review[], excluded[], conflicts[], flags[], warnings[], counts}`; each entry `{uuid,name,type,tier,reason,reasons[],signals[],origin,confidence,change_summary{summary_text},flags[{code,severity,message,versions[],other_tickets[],claimed_by[]}],warnings[]}`. Drift entries are in the `drift_check` step of `deploy_steps` (`data.drift[{uuid,name,reason,accepted}]`).

## Configuration (`.env`, git-ignored; values are not secret)

```
DEV_MCP_SERVER=appian-devmcp-foursailors
PICKER_MODE=v2
PICKER_INDEPENDENT_TICKETS=true
JIRA_USER_ID_FORMAT=display_name
JIRA_TO_APPIAN_USERS={"Jeevan":"jeevan","Niranjan":"niranjan","Admin":"admin.user"}
PICKER_BASELINE_ISO=<UTC; everything saved before it counts as shipped. "Z" = UTC and the user is in IST, +05:30>
WORK_WINDOW_BUFFER_MINUTES=2
DEPLOY_SOURCE_ENV=source
DEPLOY_TARGET_ENV=target
JIRA_WEBHOOK_TOKEN=<generate in Task 2>
```
The ledger's stored baseline wins over `PICKER_BASELINE_ISO` once set.

## Appian facts and gotchas

- Dev site `https://foursailors.appian-sites.net`; sample app "Project Tracker" uuid `_a-0000f098-a220-8000-9ba8-011c48011c48_8278` (objects prefixed `PT_`); source domain `foursailors.appian-sites.net`, target `foursailors2.appian-sites.net`. Users `jeevan`, `niranjan`, `admin.user` (the Dev MCP's login, the author of anything it creates).
- Create the console as a separate application (name "Release Console", prefix `RC_`). `createApplication` auto-creates `<PREFIX> Administrators` and `<PREFIX> Users` groups; reuse them.
- `a!toJson` rejects null (guard first) and scalars. `a!fromJson` returns values typed "Any Type": use `typename(runtimetypeof(x))` and cast before maths. Lists of maps lose their keys when `append` or `a!flatten` start from an untyped `{}`.
- On MariaDB an `EXTRA_LONG_TEXT` field is a `text` column of 65,535 bytes. Run reports are larger, so use the slim API (Task 7).
- `addRecordTypeField` often returns ReadTimeout but still completes; verify before retrying; add fields one at a time per record type. Prefer one `createRecordType` call with `createTable: true` and all fields. The MCP cannot run SQL; tables exist only on this site.
- Web API GET cannot run smart services. Save-time validation runs rules with null inputs, so guard writes.
- Grid rows need a fixed component count (use a placeholder instead of hiding a field). Do not put `a!applyValidations` on a grid.
- `createInterface` and `testInterface` only evaluate the branches active under the inputs given; test every branch.
- Whether an interface can call an integration (GET in an interface expression, POST only from `saveInto` or a process model) is unverified: settle it in the Task 9 spike. Fallback: a small synced record type.
- Tool schemas change with the Dev MCP bundle version; reload a tool's schema if a call is rejected for missing or unexpected arguments.

## Known weaknesses (backlog, not blockers)

- A deleted or removed object that shipped before adds a review item to every later run until the ledger is cleaned.
- An unpublished process model can go auto (only a flag) and be claimed, but its draft will not export.
- Auto-fix at deploy adds source objects at their current version, including other people's unfinished work, and they are not recorded as shipped.
- `event_id` is not used to de-duplicate webhooks, so a retry can create a second package ("r2").
- A save made between the In Progress drag and the snapshot can be missed.
- An unmapped or mistyped assignee falls back to window-only matching (anyone's save in the window counts), with no warning on the card.
- Objects of types missing from the app inventory (groups, folders, decisions, agents, AI skills, robotic tasks) are never picked.

## State of the original machine (context only)

The final picker flow, the record-type relationship diff fix, the target-environment fallback, the board's review panel and buttons, the `/environments` fix and the `.gitignore` change are all in the checkpoint commit. Test objects left in Project Tracker: `PT_CustomerDiscount`, `PT_FormatPercent`, `PT_AuditStamp`. A run for ticket APP-2001 is waiting in review in the local ledger. All safe to ignore.
