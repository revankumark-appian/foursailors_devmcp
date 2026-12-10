# Design: Release Console

Details of the existing system (picker rules, API contract, Appian gotchas) are in `.kiro/steering/release-console.md`. This file covers only what is new.

## Overview

```mermaid
flowchart LR
    J["Jira-like mock board<br/>(real Jira later)"] -->|"webhooks: In Progress / Ready"| O
    subgraph Local["User's laptop"]
        O["Orchestrator (FastAPI :8000)<br/>token on every route"]
        C[("state/console_config.json<br/>users + environments + keys")]
        L[("state/picker.db")]
        M1["Dev MCP"]
        M2["Deployment MCP"]
        O --- C
        O --- L
        O --- M1
        O --- M2
    end
    T["Tunnel (HTTPS)"] --- O
    A["Appian Release Console<br/>Runs, Run detail, Deploy, Settings"] -->|"HTTP connected system + integrations"| T
```

## Orchestrator additions

- **Token dependency:** one FastAPI dependency (constant-time compare via `secrets.compare_digest`) on every router and route. `PUBLIC_MODE=true` refuses startup without `JIRA_WEBHOOK_TOKEN`.
- **`console_config.py`:** loads and saves `state/console_config.json` atomically; seeds on first start from `.env` (`JIRA_TO_APPIAN_USERS`, `JIRA_USER_ID_FORMAT`) and from the Deployment MCP env block in `mcp.json`; provides a redacted view; builds the env-var dict for the Deployment MCP.
- **`McpHub.restart(name, env_overrides)`** in `appian_mcp_client.py`: stop and start one server with a changed `ServerConfig.env`.
- **Live user mapping:** replace the module global `EVIDENCE_CONFIG` with `dataclasses.replace(EVIDENCE_CONFIG, user_map=...)` (normalize ids with `normalize_jira_id`).
- **Console routes** (all tokened):

| Route | Purpose |
|---|---|
| `GET /console/runs?limit=` | slim run list |
| `GET /console/runs/{id}` | slim run detail |
| `GET /config` | users, environments (no keys), source, default target |
| `PUT /config/users` | replace mapping |
| `PUT /config/environments/{name}` | add or edit; omitted `api_key` keeps the stored key |
| `DELETE /config/environments/{name}` | remove (not source, not default target) |
| `POST /config/apply` | restart the Deployment MCP and return its environment list |
| `POST /runs/{id}/abandon` | `needs_review` -> `held` |
| `POST /ledger/baseline` | set the baseline for app and env |

## Data shapes

Slim run summary: `{run_id, ticket_id, state, deploy_state, application_name, package_name, package_uuid, target_env, counts{auto,review,excluded,conflicts,flags}, started_at, finished_at, error}`.

Slim run detail adds: `steps[{name,status,detail<=300 chars}]`, `objects{auto[],review[],excluded[]}` where each object is `{uuid,name,type,reasons[],flags[{code,severity,message}],change_text}`, `deploy{state,target_env,steps[],error,drift[{uuid,name,reason,accepted}]}`, `review_error`.

Config view: `{id_format, users[{jira_id, appian_user}], environments[{name, domain, api_version, key_set, is_source, is_default_target, connected}], source, default_target}`. Update bodies: `PUT /config/users {id_format?, users[...]}`; `PUT /config/environments/{name} {domain, api_key?, api_version}`.

## Appian side

- Application "Release Console", prefix `RC_`, groups `RC Administrators` and `RC Users`.
- HTTP connected system `RC_Orchestrator`: base URL = tunnel URL, token sent as `X-Webhook-Token`.
- Integrations: health, list runs, run detail, review, abandon, deploy, mark shipped, release, baseline, get config, put users, put and delete environment, apply, reconnect.
- Interfaces and site: Runs page, Run detail (review, deploy, drift), Settings (administrators only). Reviewer sent as `loggedInUser()`.
- Spike outcome decides the data path: interfaces call integrations directly, or a small synced record type is used.

## Mock Jira (new module)

Jira-style UI served by its own FastAPI app (separate from `mock_jira_app.py`), tickets in memory, same webhook contract, fire and forget, link to `RELEASE_CONSOLE_URL`.

## Error handling

- Token failure: 401 with no detail about the cause.
- Config save failure during a Deployment MCP restart: report the error, keep the previous config file, try to restore the previous process.
- Appian integration errors: show the orchestrator's message on the page.

## Verification strategy

Compile checks (`uv run python -m py_compile`), small live smoke checks (curl or one Appian `testRule` / `testInterface` call), and reading the diff. The full test suite is not run unless the user asks. Focused tests may be written for new pure logic (config store, redaction).
