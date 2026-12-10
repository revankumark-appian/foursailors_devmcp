# Implementation Plan: Release Console

Context, decisions, working rules and the API contract: #[[file:.kiro/steering/release-console.md]]

Rules for every task: work only on `feature/release-console`; do not run `pytest` or throwaway scripts (compile checks and one small smoke check only); ask before committing, pushing or deploying; never print or commit secrets.

Fast path to a working console: tasks 2, 3, 5, 6, 7, 9, 10, 11, 12. Then 13 and 14. Tasks 4 and 15 are optional.

- [x] 1. Branch
  - Checkpoint `b3a3b7b` is pushed on `feature/deployment-mcp`; `feature/release-console` was created from it; `main` is untouched.
  - _Requirements: 1.1, 1.2_

- [x] 2. Token on every route
  - [x] 2.1 Add one FastAPI dependency using `secrets.compare_digest` and apply it to every route in `appian_webhook_server.py`, including `GET /runs`, `/runs/{id}`, `/healthz`, `/environments`, `/mcp/tools`, `/ledger` and `POST /mcp/connect`.
  - [x] 2.2 Add `PUBLIC_MODE=true`: refuse to start without `JIRA_WEBHOOK_TOKEN`.
  - [x] 2.3 Generate a random token into `.env` (never print it). The original board already sends `JIRA_WEBHOOK_TOKEN`.
  - Done: app-level `require_token` (also hides `/docs` in `PUBLIC_MODE`); the board's `/healthz` and `/environments` proxies now send the token; start the board with `uv run --env-file .env ...`. Verified: every route 401 without or with a wrong token; the board's health and environments proxies return live data with it.
  - Verify: compile; no token gives 401, correct token gives 200, the original board still works.
  - _Requirements: 2.1, 2.2, 9.3_

- [ ] 3. Tunnel
  - [x] 3.1 Add `scripts/start_tunnel.ps1` for ngrok or Cloudflare Tunnel pointing at port 8000. The user supplies the account token; suggest a reserved domain so the URL does not change.
  - [x] 3.2 Document the tunnel in the README.
  - Verify: from outside the machine `/healthz` is 401 without the token and 200 with it.
  - Status: script supports Cloudflare quick, Cloudflare named and ngrok; it refuses to open a tunnel unless `/healthz` is 401 locally. `tools/cloudflared.exe` and `tools/ngrok.exe` downloaded (signed, git-ignored). **Blocked:** this network blocks Cloudflare's outbound port 7844 (public URL answers 530); ngrok's port 443 is open but needs the user's free account (`tools\ngrok.exe config add-authtoken <token>`, run by the user) and static domain. localhost.run (SSH) was tried and dropped: it answered 502.
  - _Requirements: 2.3_

- [ ] 4. (Optional) Basic-auth Dev MCP login
  - Test `LCP_AUTH_METHOD=basic` with `USERNAME` and `PASSWORD` in a throwaway copy of the server entry; make one read call (`listApplications`). The server notes say browser mode exists for SSO-only sites that reject basic, so it may fail; if so keep browser mode and tell the user. Never print the password.
  - _Requirements: 2.3, 9.3_

- [x] 5. Config store
  - [x] 5.1 New `console_config.py`: `state/console_config.json` with `{id_format, users{jiraId: appianUser}, environments{name: {domain, api_key, api_version}}}`, atomic writes, redacted view that never returns keys.
  - [x] 5.2 First-start seeding from `.env` (`JIRA_TO_APPIAN_USERS`, `JIRA_USER_ID_FORMAT`) and from the Deployment MCP env block in `mcp.json`, so nothing is lost.
  - [x] 5.3 Helper that builds the `APPIAN_<NAME>_DOMAIN`, `_API_KEY`, `_API_VERSION` env dict for the Deployment MCP.
  - Done: verified live; first start seeded 3 users and `source`, `target`; `GET /config` shows names and `key_set` only.
  - Verify: compile; start the orchestrator and confirm the two existing environments and the mapping were imported (names only, no keys shown).
  - _Requirements: 3.1, 3.2, 3.3_

- [x] 6. Config API and MCP restart
  - [x] 6.1 Add `McpHub.restart(name, env_overrides)` to `appian_mcp_client.py` (stop and start one server).
  - [x] 6.2 Add `GET /config`, `PUT /config/users`, `PUT` and `DELETE /config/environments/{name}`, `POST /config/apply` (see design.md for shapes). An omitted `api_key` keeps the stored key.
  - [x] 6.3 On a users change, replace the `EVIDENCE_CONFIG` global with `dataclasses.replace(...)` using normalized ids. On an environment change, restart only the Deployment MCP with the new env vars.
  - [x] 6.4 Refuse while a deploy is running; refuse deleting the source or default target; normalize the domain with `normalize_domain`. Never log keys.
  - Done: `restart` rolls back to the previous env if the new one fails; `hub.start` now leaves a connected server alone and stops a dead one before retrying. Verified live: added `test` (pasted URL reduced to host), it appeared in `GET /environments`, edited without a key (key kept), deleted; source/target delete 409; new env without key 422; a dummy key never appeared in any response; 422s on `/config` do not echo input.
  - Verify: add an environment `test` with `curl`, see it in `GET /environments`; confirm no key appears in any response or log line.
  - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5_

- [x] 7. Slim read API
  - [x] 7.1 `GET /console/runs?limit=` returning the slim summary (design.md).
  - [x] 7.2 `GET /console/runs/{id}` returning steps (detail cut to 300 characters), objects by tier with reasons and flags, deploy info and drift, without `signals` or evidence blobs.
  - Done: `console_views.py` (pure functions, 28 KB budget with counted truncation); plus `GET /console/health` (always 200). Verified on a live dry run: full report 58,819 bytes, slim detail 4,865 bytes, no `signals`.
  - Verify: compare sizes with `GET /runs/{id}`; detail stays under 30 KB.
  - _Requirements: 4.1, 4.2, 4.3_

- [x] 8. Action gaps
  - [x] 8.1 `POST /runs/{id}/abandon` (`needs_review` -> `held`, nothing created or claimed).
  - [x] 8.2 `POST /ledger/baseline` `{app, env, baseline_at, set_by}` using `Ledger.set_baseline`.
  - [x] 8.3 Accept `reviewer` and `marked_by` from the caller on review, deploy, release and mark-shipped.
  - Done: deploy takes `requested_by` (stored as `deploy_requested_by`), release takes `?released_by=`. Verified: unknown run 404; baseline without a zone or in the future 422. Not verified: abandoning a real waiting run (none on this machine).
  - Verify: compile; abandon a waiting run with `curl` and check the state.
  - _Requirements: 5.3, 6.4_

- [ ] 9. Appian application skeleton and spike
  - [ ] 9.1 Load the Appian skill, then create the "Release Console" application (prefix `RC_`) and reuse its auto-created groups.
  - [-] 9.2 Create the HTTP connected system `RC_Orchestrator` (tunnel URL, token header). Spike one integration and settle two questions: can the connected system send `X-Webhook-Token` (otherwise send it from a secure constant); can an interface call a GET integration, and can POST integrations be called only from `saveInto` or a process model. If an interface cannot call integrations, use a small synced record type instead.
  - [ ] 9.3 Build the remaining integrations: health, list runs, run detail, review, abandon, deploy, mark shipped, release, baseline, get config, put users, put and delete environment, apply, reconnect.
  - Verify: `testRule` on a rule that calls the list-runs integration returns the live runs through the tunnel.
  - _Requirements: 2.3, 4.1_

- [ ] 10. Runs page
  - Site "Release Console" with a Runs page: grid (state, ticket, package, deploy state), state filter, auto-refresh, link to detail. Guard JSON null and typing traps (`a!toJson` nulls, "Any Type" values from `a!fromJson`).
  - Verify: `testInterface` with sample data and with live data.
  - _Requirements: 4.1_

- [ ] 11. Run detail and review
  - [ ] 11.1 Show steps and objects by tier (auto, review, left out) with reasons and flags.
  - [ ] 11.2 Include and exclude tick boxes and a Continue button sending `reviewer = loggedInUser()`; block an empty package.
  - [ ] 11.3 Abandon button.
  - Verify: `testInterface` for every branch (needs review, succeeded, failed, held); respect the fixed-component-count rule in grid rows.
  - _Requirements: 4.2, 5.1, 5.2, 5.3_

- [ ] 12. Deploy and drift
  - [ ] 12.1 Environment dropdown from the orchestrator and a Deploy button.
  - [ ] 12.2 Drift list with checkboxes and "Deploy anyway" sending `accept_drift`.
  - [ ] 12.3 Mark shipped and Release claims, each after a confirmation.
  - Verify: `testInterface` for needs-attention and succeeded states. A real deploy to the target environment needs the user's approval first.
  - _Requirements: 6.1, 6.2, 6.3_

- [ ] 13. Settings page (RC Administrators only)
  - [ ] 13.1 Orchestrator health and a Reconnect MCP button.
  - [ ] 13.2 User mapping grid: Appian user picker and Jira id, saved through `PUT /config/users`.
  - [ ] 13.3 Environments editor: name, domain, API key as a write-only password field, API version, Save, Delete, connected indicator.
  - Verify: `testInterface` as an administrator and as a normal user; add an environment and see it in the Deploy dropdown; confirm the key cannot be read back.
  - _Requirements: 3.1, 3.2, 3.3_

- [ ] 14. Restyled mock Jira
  - [ ] 14.1 New module (leave `mock_jira_app.py` alone), its own port: Jira-style header, project sidebar, board, issue cards (key, type, priority, avatar).
  - [ ] 14.2 Issue view with description, comments, assignee and status transitions; create dialog.
  - [ ] 14.3 Send the existing webhook on a transition, fire and forget (no `sync=true`); add an "Open in Release Console" link from `RELEASE_CONSOLE_URL`; no package or deploy UI.
  - Verify: parse the page's JavaScript; move an issue and watch the run appear in the console.
  - _Requirements: 7.1, 7.2, 7.3_

- [ ] 15. (Future) Board adapters
  - [ ] 15.1 Internal ticket-event model and `POST /webhook/{provider}`.
  - [ ] 15.2 Real Jira Cloud adapter (issue key, status change, assignee) and the current payload as "generic".
  - Verify: post a sample real-shaped Jira payload and confirm it produces the same run.
  - _Requirements: 8.1, 8.2_

- [ ] 16. Runbook
  - README section: tunnel, token, console, configuration, how to switch between branches.
  - _Requirements: 9.1_
