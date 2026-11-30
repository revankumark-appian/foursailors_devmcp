# FourSailors: Appian packaging and deployment pipeline (handoff context)

You are picking up work on an existing, working system. The next task is to improve **object picking**: deciding which Appian design objects belong in a deployment package for a given ticket. This document explains the whole system, why object picking is the focus, exactly how it works today, its known gaps, and what the two Appian MCP servers can do.

Secrets are deliberately not included. API keys and passwords live only in `.kiro/settings/mcp.json`, which is git-ignored. Never print or commit them.

---

## 1. What the system does

The team builds on Appian, a low-code platform. When a developer finishes a change, they move a Jira ticket to **Ready for Test**. The pipeline then:

1. **Packaging.** It reads the ticket, works out which Appian objects the change involves, and builds an Appian **package** containing those objects in the source environment.
2. **Deployment.** On demand, it exports that package from the source environment, inspects it against the target environment, fixes missing objects where it safely can, and deploys it.

Without the pipeline, a developer builds the package by hand in Appian Designer and has to remember every related object. Forgetting one breaks the target environment; adding unrelated ones ships untested work.

## 2. Architecture

```
 mock_jira_app.py           appian_webhook_server.py          appian_mcp_client.py
 Mock Jira board  --HTTP--> Orchestrator (FastAPI)  --calls--> MCP client hub
 :8500                      :8000                               |
 drag card to               POST /webhook/jira                  | stdio (JSON-RPC)
 "Ready for Test"           POST /runs/{id}/deploy              |
                                                    +-----------+-----------+
                                                    |                       |
                                           appian-devmcp            appian-deployment
                                           (Dev MCP, 200 tools)     (Deployment MCP, 30 tools)
                                           python -m lcp_mcp_server python -m appian_deployment_mcp
                                                    |                       |
                                     Appian plugin servlet           Appian Deployment REST API
                                     (browser SSO session)           (API key per environment)
                                                    |                  |              |
                                              SOURCE site          SOURCE site    TARGET site
                                      foursailors.appian-sites.net   (export)    foursailors2.appian-sites.net
                                                                                   (inspect + import)
```

| File | Role |
| --- | --- |
| `appian_webhook_server.py` | Orchestrator. Contains the packaging workflow (object picking lives here), the deployment workflow, and the HTTP API. About 2,300 lines. |
| `appian_mcp_client.py` | MCP client. Reads `.kiro/settings/mcp.json`, keeps one long-lived stdio child process per MCP server, and **serializes calls per server** (one call at a time per server). |
| `mock_jira_app.py` | Mock Jira board UI. Creating a ticket and dragging it to Ready for Test fires the same webhook a real Jira would. |
| `appian-dev-mcp-server/` | Vendor code. The Appian Dev MCP server (FastMCP). Talks to the **source** site only. Also ships `skills/appian/SKILL.md` with Appian domain rules. |
| `appian-deployment-mcp/` | Vendor code. The Appian Deployment MCP (App Market utility v2.0.0). Talks to the Deployment REST API on both environments. |
| `tests/` | 47 pytest tests: deployment workflow and endpoints. **No tests exist yet for object picking.** |
| `.agents/deploy-feature-tracker.md` | History of how the deploy feature was built and debugged, including real payload shapes. |

### Environments

| Label | Site | Deployment API version | Used for |
| --- | --- | --- | --- |
| `source` | `foursailors.appian-sites.net` | v2 (default) | Dev MCP reads and writes; package created here; export |
| `target` | `foursailors2.appian-sites.net` | v3 | Inspect and import |

- The Dev MCP only points at the **source**. Nothing in the system can read design objects on the target directly. The only target-side object check is the Deployment MCP's **inspection**.
- On API v2 an export may contain only one package UUID. Releases need v3.

### Runtime facts

- The Dev MCP authenticates with a browser SSO session. A call can hang until someone signs in in the browser window. Transient "Internal server error" responses have happened and succeeded on retry.
- The orchestrator expects the Dev MCP server to be named `appian-devmcp` (env `DEV_MCP_SERVER`) and the Deployment MCP to be named `appian-deployment` (env `DEPLOY_MCP_SERVER`).
- State (runs, tickets) is in memory and lost on restart.
- **Every packaging run creates a real package in the source application.** About 67 auto-packages already exist in Project Tracker. `deletePackage` exists for cleanup.

---

## 3. End-to-end flow

### Packaging (`PackagingWorkflow.run`, `appian_webhook_server.py` line ~830)

| # | Step name in run report | What it does |
| --- | --- | --- |
| 1 | `read_ticket` | Reads seed objects (if any), the application, and expansion settings from the payload |
| 2 | `resolve_application` | Resolves the application by name or UUID, then loads its **inventory** of packageable objects |
| 3a | `resolve_seeds` | If the ticket named objects: resolves each name or UUID to a real object |
| 3b | `infer_objects_from_text` | If the ticket named none (the common case): infers objects from the summary and comments |
| 4 | `expand_dependencies` | Adds objects that **reference** the picked objects, via `getObjectDependents` |
| 5 | `validate_objects` | Runs `validateDesignObject` on every picked object; fails on errors by default |
| 6 | `create_package` | `createPackage`, then `addPackageObjects` |
| 7 | `check_target_env` | Advisory: is the ticket's `target_env` known to the Deployment MCP |

Steps 1 to 5 are **object picking**. Step 6 and later are mechanical.

### Deployment (`DeploymentWorkflow.run`, line ~1659), triggered manually

1. `export_package` from source, then poll until done
2. `download_exported_package` to a local `.zip`
3. `inspect_package` on target, then poll
4. If clean: `deploy_package` to target, poll, fetch the deployment log
5. If the inspection reports errors: **auto-fix loop**. It parses missing-object references out of the inspection, resolves them against the **source** inventory, adds the ones it can map with `addPackageObjects`, re-exports and re-inspects. Capped at `DEPLOY_MAX_FIX_ITERATIONS` (3). Anything it can't map is surfaced verbatim, and the run ends `needs_attention` without deploying.

Deployment has been verified green end to end several times. It is not the focus.

---

## 4. Why object picking is the focus

1. **It is the only real decision in the pipeline.** Export, inspect and deploy are API plumbing and already work. Everything they do depends on what was put in the package.
2. **Under-picking breaks the target.** If a changed interface uses a new constant or rule that wasn't packaged, the target import fails or the app breaks at runtime. The deploy auto-fix loop is only a reactive safety net: it runs after export, is capped at 3 passes, depends on parsing inspection messages, and only catches objects the target reports as missing.
3. **Over-picking is also harmful.** Shipping unchanged or unrelated objects can overwrite work on the target, ships objects nobody tested, makes the package harder to review, and widens the blast radius.
4. **Tickets rarely name objects.** Developers write prose like "I changed the Project record type by adding a region field". The system has to infer the objects.
5. **Trust and explainability.** Every picked object must carry a reason a reviewer can check. A confidently wrong package is worse than a refusal. The current code deliberately refuses rather than guessing.
6. **The current implementation is a first pass** with known gaps (section 6).

---

## 5. How object picking works today (precise)

### 5.1 Input contract: the webhook payload

`POST /webhook/jira` (add `?sync=true` to run inline and get the final status). Pydantic models `JiraWebhookPayload` and `JiraMetadata` (line ~609 to 690). Both use `extra="forbid"`: unknown fields are rejected.

```json
{
  "ticket_id": "APP-1234",
  "status": "Ready for Test",
  "summary": "Add region to Project",
  "metadata": {
    "comments": ["I changed the Project record type by adding a region field."],
    "target_env": "target",
    "application_name": "Project Tracker",
    "appian_objects_to_package": [],
    "expand_dependencies": true,
    "expansion_depth": 1,
    "max_objects": 40
  }
}
```

- `ticket_id` must match `^[A-Z][A-Z0-9_]*-\d+$`. The package is named `"{ticket_id} Auto Package"`, and a reused ticket ID fails because the package already exists.
- `status` must equal the trigger status (`ready for test`, case-insensitive) or the webhook is ignored.
- `appian_objects_to_package` is optional. Entries can be a bare string (treated as a UUID if it looks like one, else as a name) or `{name?, uuid?, type?}`. If it's empty, the orchestrator infers from text.
- `application_uuid` or `application_name` is optional; default is Project Tracker (`APPIAN_DEFAULT_APP_UUID`).
- `expansion_depth` 0 to 5 (default 1), `max_objects` 1 to 200 (default 40).
- The board sends `application_name`, `comments`, `target_env`, and only includes the objects or expansion fields when the user sets them.

### 5.2 Output contract: what a picked object looks like

`SelectedObject` (line ~701). Keep this shape or extend it. The board and the deploy auto-fix both read it.

| Field | Meaning |
| --- | --- |
| `uuid`, `name`, `type` | The object. `type` is a package object type (below). |
| `origin` | `seed` (named in ticket), `inferred` (from text), or `dependent` (added by expansion or deploy auto-fix) |
| `reason` | Human-readable explanation, e.g. `matched "project" in the ticket text` or `references Project` |
| `depth` | 0 for seeds and inferred objects, n for the expansion hop |
| `confidence` | For inferred objects: `exact`, `high`, `medium`, `low` |
| `validation` | Raw `validateDesignObject` result |

The run (`RunReport`, `GET /runs/{run_id}`) also holds `seeds`, `selected`, `unresolved`, and a `steps` list, where each step has `status`, `detail` and `data` explaining what was considered.

### 5.3 Key constants (line ~120 to 165)

- `PACKAGE_OBJECT_TYPES`: RECORD_TYPE, INTERFACE, EXPRESSION_RULE, PROCESS_MODEL, SITE, PORTAL, CONSTANT, DATA_TYPE, GROUP, WEB_API, CONNECTED_SYSTEM, INTEGRATION, FOLDER, DOCUMENT, DATA_STORE, DECISION. These are the only types `addPackageObjects` accepts.
- `APP_INVENTORY_KEYS`: the `listApplicationObjects` buckets loaded into the inventory: recordTypes, interfaces, expressionRules, processModels, constants, sites, portals, webApis, connectedSystems, integrations, dataStores, customDataTypes, documents. **Groups and folders are not loaded.**
- `EXPANSION_TYPE_BLOCKLIST`: APPLICATION, FOLDER, GROUP, KNOWLEDGE_CENTER. These are never added by expansion.
- `TYPE_ALIASES` and `normalize_object_type()`: map Appian's many type spellings (QNames, `FREEFORM_RULE`, `QUERY_RULE`, `DASHBOARD`) onto package types.
- `TYPE_PROBES`: getters tried in order to discover the type of an unknown UUID.

### 5.4 Step 2: the inventory is the fence

`_load_inventory(app_uuid)` (line ~940) calls `listApplicationObjects` and builds `{uuid: {name, type}}`. **Only objects in this inventory can ever be picked.** This is the main guard against inventing objects or pulling in another application's objects. Names can come back as `{locale: text}` (process models do this); `_localized()` takes the first value.

### 5.5 Step 3a: resolving named seeds (`_resolve_one`, line ~1088)

- **By UUID**: must be in the inventory. If not, the code probes the type-specific getters to give a helpful error ("exists but is not part of the target application") and marks it unresolved.
- **By name**: exact case-insensitive match in the inventory, optionally filtered by `type`. Several matches raise `AmbiguousObjectError` (409). No match falls back to a global `listObjects` search, and an exact global match must still map to a package type.
- Any unresolved seed fails the run with `ObjectsNotFoundError` (422). The code doesn't partially package.

### 5.6 Step 3b: inferring from prose (`infer_objects_from_text`, line ~364)

The matching is **deterministic and lexical**, by design (explainable, never invents). The text is the summary plus all comments.

1. **Exact name**: if an object name is "distinctive" (contains a non-alphanumeric character or several words, e.g. `PT_ProjectList`, `PT Create Task`) and appears verbatim, confidence is `exact`.
2. **Token coverage**: object names are split into words (`PT_ProjectList` becomes PT, Project, List). A variant with the short all-caps app prefix dropped is also tried. An object matches if **every** word of some variant appears in the text, where words match by a shared prefix of 4 or more characters (create and creation, project and projects). Noise words (`the`, `a`, `pt`, ...) are ignored.
3. **Type hints**: phrases like "record type", "interface", "process model", "pm" are detected.
   - matched and the text mentions this object's type: `high`
   - multi-word name fully matched: `high`
   - the text mentions a different type: `low`, and the step becomes a warning
   - otherwise: `medium`
4. **Subsumption**: if one candidate's matched words are a strict subset of another's, the less specific one is dropped. Example: "task creation process model" matches both `Task` and `PT Create Task`; only `PT Create Task` is kept.
5. If nothing matches, the run fails with `ObjectsNotInferredError` (422) and lists the known object names so the user can rephrase.

### 5.7 Step 4: expansion (`_step_expand`, line ~1197)

Breadth-first over `getObjectDependents` up to `expansion_depth`. For each picked object it adds every **dependent** (an object that references it) that:
- is not already picked,
- is not a blocklisted type and is not the application itself,
- is **in the inventory** (same application),
- maps to a package type,
- and fits under `max_objects` (if the cap is hit, expansion stops and the step becomes a warning).

`getObjectDependents` returns one row per reference site, so the same object appears many times and is de-duplicated.

**Direction matters.** `getObjectDependents(X)` answers "who uses X", which is impact analysis. It does **not** answer "what does X use" (precedents). The Dev MCP has **no precedents tool**.

### 5.8 Step 5: validation (`_step_validate`, line ~1280)

`validateDesignObject` on each picked object. Any `hasErrors` fails the run (422) when `FAIL_ON_VALIDATION_ERRORS=true` (the default). Warnings are recorded and don't block. A validation call that errors marks the object `skipped` rather than failing.

### 5.9 Error codes picking can produce

| Code | HTTP | When |
| --- | --- | --- |
| `application_not_found` | 422 | No application with that name |
| `ambiguous_object` | 409 | A name matches several objects, or an application name matches several apps |
| `objects_not_found` | 422 | A named seed can't be resolved |
| `objects_not_inferred` | 422 | No text, or nothing in the text matched the inventory |
| `object_validation_failed` | 422 | A picked object has validation errors |
| `mcp_unavailable` / `mcp_timeout` | 503 / 504 | Dev MCP down, or waiting on SSO sign-in |

---

## 6. Known gaps in object picking

These are observations from reading the code and real data. They are the reasons this area needs work.

1. **Precedents are never picked at packaging time.** Expansion only follows dependents. If a developer changed an interface and created a new constant it uses, the constant is only found if the ticket text names it, or later by the deploy auto-fix loop if the target reports it missing.
2. **Dependents over-include.** Picking the Project record type pulls in `PT_ProjectList` (references Project 10 times), `PT_Dashboard` and the `Task` record type (has a relationship to Project), whether or not they changed. That is defensible for a breaking change (a removed or renamed field), but over-ships for an additive change.
3. **No change evidence is used.** Picking ignores what actually changed. The Dev MCP can tell you this: `listObjects` filters by `lastModifiedBy` and a last-modified date range, and `listObjectVersions` gives per-object history (`savedBy`, `savedOn`). Neither is used today.
4. **Inference is purely lexical.** There are no synonyms. "The projects grid" or "the priority dropdown" won't match unless a name contains those words. It doesn't use object descriptions, which `listApplicationObjects` returns (e.g. "A searchable grid of all projects.").
5. **Single-word ordinary names are weak.** `Project`, `Task`, `Customer` and `Employee` are common words in tickets, so they match easily. This is why the confidence levels exist.
6. **Inventory truncation is silently ignored.** For a type with more than 100 objects, `listApplicationObjects` returns `truncated` plus a message instead of `items`. `_load_inventory` reads only `items`, so those objects would be missing from the inventory. That's harmless in Project Tracker (small), but wrong for big apps. The fix is to page with the type-specific list tool.
7. **Data types use qualified names, not UUIDs.** `getObjectDependents` identifies CDTs as `{namespace}Name`. Whether those match inventory keys for `customDataTypes` hasn't been verified. CDT handling in expansion may silently drop them.
8. **Groups and folders are never picked.** They're excluded from inventory and expansion. That's usually right, but a new group or folder that a new object depends on would only surface at inspection.
9. **No dry run.** Every run creates a real package. Iterating on the picker currently litters the source app with packages.
10. **No tests.** `infer_objects_from_text`, `_resolve_one` and `_step_expand` have no unit tests. `tests/test_deploy.py` has a `StubHub` pattern that can be reused to script MCP responses.
11. **Throughput.** Calls are serialized per MCP server. Expansion and full-graph approaches cost one `getObjectDependents` call per object, so results should be cached per run.

---

## 7. Real data: Project Tracker (source)

Application UUID `_a-0000f098-a220-8000-9ba8-011c48011c48_8278`, prefix `PT`. Other apps on the site: `Home` (system) and `sandox` (`490dbff9-c478-4988-add6-0350cdd0d1af`, prefix `S`).

| Type | Name | UUID | Description |
| --- | --- | --- | --- |
| RECORD_TYPE | Customer | `6d27af6a-2c96-4142-8e88-b3ef0427a699` | A customer company that projects are delivered for |
| RECORD_TYPE | Employee | `79a76058-260b-4f7d-917d-57aaf037313b` | An employee who can be assigned to tasks |
| RECORD_TYPE | Project | `bb89681e-bbb8-4ca2-bb16-0b621363761b` | A project delivered for a customer |
| RECORD_TYPE | Task | `94650f22-bcd9-4361-9b3b-cf7e160baeb4` | A unit of work within a project |
| INTERFACE | PT_Dashboard | `_a-0000f098-a220-8000-9ba8-011c48011c48_8347` | Summary dashboard showing record counts |
| INTERFACE | PT_ProjectList | `_a-0000f098-a220-8000-9ba8-011c48011c48_8353` | A searchable grid of all projects |
| INTERFACE | PT_interface1 | `_a-0000f098-a220-8000-9ba8-011c48011c48_10690` | (none) |
| PROCESS_MODEL | PT Create Project | `0000f0a0-2951-8000-f9e1-7f0000014e7a` | Creates a new project record for a customer |
| PROCESS_MODEL | PT Create Task | `0000f0a0-2953-8000-f9e3-7f0000014e7a` | Creates a task and assigns it to an employee |
| PROCESS_MODEL | PT_revan_test | `0002f0c1-0f27-8000-f9e5-7f0000014e7a` | test object |
| PROCESS_MODEL | PT_testtt | `0002f0c2-4bc7-8000-f9e7-7f0000014e7a` | test object |
| EXPRESSION_RULE | PT_revc | `_a-0000f098-a220-8000-9ba8-011c48011c48_10635` | (none) |
| CONSTANT | PT_ARTIFACTS_FOLDER | `_a-0000f098-a220-8000-9ba8-011c48011c48_8305` | FOLDER constant |
| CONSTANT | PT_rev | `_a-0000f098-a220-8000-9ba8-011c48011c48_10671` | INTEGER constant |

The app also has 5 folders and 2 groups (`PT Administrators`, `PT Users`), which aren't packaged automatically.

Real `getObjectDependents("bb89681e-...")`, for the Project record type, returned 12 rows for 4 distinct objects:
- `PT_ProjectList` (INTERFACE): 9 rows, breadcrumbs `Interface Definition > Line: 11`, `Line: 15`, and others
- `PT_Dashboard` (INTERFACE): `Interface Definition > Line: 7`
- `Task` (RECORD_TYPE): `Record Type Relationship > Related Record Type`
- `Project Tracker` (APPLICATION): `Application Content`. This row is always present and must be skipped.

---

## 8. Dev MCP: what it can do (200 tools, source site only)

Tool schemas are self-describing. The Appian domain rules (naming, dependency order, UUID handling) are in `appian-dev-mcp-server/skills/appian/SKILL.md` and its `references/` folder. Read `references/tools-mcp.md` and `references/change-planning.md` before relying on less obvious tools.

### Most relevant to object picking

| Tool | Use for picking | Notes |
| --- | --- | --- |
| `listApplications` | Resolve the app | `{query, limit, offset}` |
| `listApplicationObjects` | Build the inventory | `{appUuid, objectTypes?}`. Returns per-type `total` plus `items`, or `truncated` when over 100. Includes descriptions. |
| `listObjects` | Global search and **change evidence** | Filters: `types`, `query` (name/description tokens), `lastModifiedBy`, `lastModifiedFrom` / `lastModifiedTo` (ISO dates), `appUuid`. Sorted most recently modified first. Max 50 per page. |
| `listObjectVersions` | **Change evidence** per object | Version history newest first, with `savedBy`, `savedOn`, `isDraft`. Paged. Not for groups or folders. |
| `getObjectDependents` | Impact (who references X) | `{object}`: a UUID or `{namespace}TypeName`. One row per reference site with a `breadcrumb`. An empty list is "no recorded consumers", not proof of safety. |
| `getRecordType`, `getInterface`, `getExpressionRule`, `getProcessModel`, `getConstant`, `getIntegration`, `getWebApi`, `getSite`, ... | Read definitions. Can be parsed to find **precedents** (what X uses). | `getInterface` and `getExpressionRule` can write the expression to a file via `expressionFilePath`. Most getters accept a `version` token from `listObjectVersions`, so you can **diff the current version against an older one**. |
| `validateDesignObject` | Final check | Returns `hasErrors`, `errors`, `hasWarnings`, `warnings` |
| `validateExpression` | Check a SAIL expression | Returns parse, discovery and eval errors |
| `listPackages` / `getPackage` | Past packages, e.g. "what did the last ticket on this object ship" | `getPackage` lists the objects in a package |
| `createPackage`, `addPackageObjects`, `removePackageObjects`, `deletePackage`, `updatePackage` | Build, adjust or clean up packages | `addPackageObjects` needs `(uuid, type)`, reports partial success in the body, and **also adds the object to the package's application** |

There's no precedents tool. There are two ways to get precedents:
- **Invert dependents across the inventory.** Call `getObjectDependents` once per inventory object and record the edges. X is a precedent of S when S appears in X's dependents. That's one call per object, which is cheap for Project Tracker (about 14 objects).
- **Parse definitions.** Read each picked object's expression or config and look for references to inventory UUIDs or names (`recordType!`, `rule!`, `cons!`, process model references).

### Full capability map by area

- **Applications:** listApplications, getApplication, createApplication, updateApplication, deleteApplication, listApplicationObjects, listApplicationCustomDataTypes, listApplicationDataStores, addObjectsToApplication
- **Cross-object:** listObjects, getObjectDependents, listObjectVersions, getObjectSecurity, updateObjectSecurity, validateDesignObject, validateExpression, moveObjectsToFolder
- **Packages and releases:** listPackages, getPackage, createPackage, updatePackage, deletePackage, addPackageObjects, removePackageObjects, addPackageDbScript, listPackageDbScripts, removePackageDbScript, reorderPackageDbScripts, listReleases, getRelease, createRelease, updateRelease, deleteRelease
- **Record types:**
  - list, get, create, update and delete the record type itself
  - fields: get, add, update, delete
  - relationships: list, add, update, delete
  - views: list, add, update, delete, reorder
  - actions: list, add, update, delete
  - user filters: list, add, update, delete
  - custom record fields: add, update, delete
  - changeRecordTypeSource, configureRecordEvents, getRecordEventsConfig
- **Record data:** listRecordData, insertRecordData, updateRecordData, deleteRecordData
- **Interfaces:** list, get, create, update, delete, testInterface, and interface test cases (list, get, create, createMany, update, delete, run, runAll)
- **Expression rules:** list, get, create, update, delete, testRule, and rule test cases (same set as interfaces)
- **Process models:** list, get, create, update, delete, testProcessModel, nodes (list, get, create, update, delete), listProcessModelNodeTypes, getProcessModelNodeTypeSchema, listProcessModelFolders
- **Process runtime:** listProcessInstances, getProcessInstance, listProcessVariables, listProcessEvents, listMyTasks, completeTask
- **Data:** constants (list, get, create, update, delete); custom data types and their fields (list, get, create, update, delete, plus field add, update, delete); data stores (list, get, create, update, delete, validate); listDataSources, listDatabaseTables, listDatabaseTableColumns
- **Integrations:** integrations, connected systems and connected system types, web APIs (list, get, create, update, delete)
- **UI and containers:** sites, portals (plus publish and unpublish), folders, documents (list, get, getDocumentContent, getDocumentText, upload, replace, update, delete)
- **Security:** groups (plus listGroupMembers, addGroupMembers, removeGroupMember), createUser
- **AI and robotic:** listAgents, getAgent, listAiSkills, getAiSkill, listRoboticTasks, getRoboticTask
- **Session:** getDevMcpVersionInfo, logout

Destructive tools (all `delete*`, `removePackageObjects`, `updateObjectSecurity`) should only be used with explicit user confirmation. The skill requires a dependency check plus confirmation before any delete.

---

## 9. Deployment MCP: what it can do (30 tools, both environments)

Every tool takes an optional `environment` (`source` or `target`).

| Area | Tools |
| --- | --- |
| Environments | `list_environments` (returns `["source","target"]`) |
| Discovery | `get_application_packages(application_uuid)`, `list_releases` (v3 only), `get_release_packages` (v3 only) |
| Export | `export_package(uuids, export_type="package"\|"application", name, description)`. On v2, one package UUID per export. |
| Download | `download_exported_package`, `download_exported_database_scripts`, `download_exported_plugins`, `download_exported_customization_file` |
| Inspect | `inspect_package(package_file_path)` (a local zip), `poll_inspection_status`, `get_inspection_results` |
| Deploy | `deploy_package(name, package_file_path, ...)` (can include ICF, plugins, DB scripts), `poll_deployment_status`, `get_deployment_results`, `get_deployment_log` |
| Convenience | `export_and_deploy` (whole promotion in one call), `cleanup_deployment_artifacts` |
| DB scripts | `create_database_scripts_zip`, `inspect_database_scripts_zip` |
| Pipelines | `create_pipeline`, `list_pipelines`, `get_pipeline`, `run_pipeline`, `run_adhoc_pipeline`, `get_pipeline_run_status`, `list_pipeline_runs`, `cancel_pipeline_run`, `approve_pipeline_stage`, `reject_pipeline_stage` |

Gotchas learned the hard way:
- Deployment names can't contain `/ \ ; : ? ' < > *` or line breaks.
- Download with `filename="<uuid>.zip"`. Without a `.zip` extension the target rejects the upload (`APNX-1-4552-019`).
- `APNX-1-4552-004` on deploy means the target's Incoming deployments setting is off, or the deploy account isn't a System Administrator.

**Inspection result shape** (seen on a real warning):

```
summary.problems = {
  totalErrors, totalWarnings,
  warnings: [ {objectName, objectUuid, warningMessage} ],
  errors:   [ {objectName, objectUuid, errorMessage} ]
}
```

The `errors` entry shape is assumed by symmetry. No real blocking error has been captured yet.

The inspection is the **only** way to learn what the target is missing. That makes it a useful **feedback signal** for picking. For example, a pre-check could export, inspect and report missing precedents before the final package is built.

---

## 10. Design rules to keep

1. **Never invent objects.** Everything picked must exist in the source application inventory.
2. **Every pick must be explainable.** Keep `origin`, `reason` and `confidence`, and record what was considered and rejected in the step `data`.
3. **Refuse rather than guess** when evidence is weak or ambiguous. Return a clear error that tells the user how to fix the ticket.
4. **Stay inside the application.** Don't pull objects from other apps.
5. **Keep it deterministic and testable** where possible. If you add model-based reasoning, make it propose candidates that deterministic checks then confirm against the inventory, and keep the evidence.
6. **Respect `max_objects`** and the blocklist unless there's a deliberate reason.
7. **Don't break the existing contracts:** the webhook payload, `SelectedObject` and `RunReport`, because the board and the deploy auto-fix read them.

## 11. Ideas worth exploring (not decisions)

- **Use change evidence.** Rank or filter candidates by `listObjects(appUuid, lastModifiedBy=<dev>, lastModifiedFrom=<ticket start>)` and `listObjectVersions`. That makes "what did this developer actually change" a first-class signal, beyond what the ticket text says.
- **Add a precedent pass.** Build the app's reference graph once per run (inverted `getObjectDependents`, or definition parsing), then add precedents of changed objects that are themselves new or changed.
- **Make dependents conditional.** Include dependents only when the change looks breaking (a removed or renamed field, a changed rule signature), or only dependents that also changed recently.
- **Richer text matching.** Match against descriptions and plural names, not just names. Keep the evidence and confidence model.
- **Version diffing.** Compare the current definition with the previous version (getters accept `version`) to describe what changed and to justify each pick.
- **Pre-flight inspection.** Optionally export and inspect a draft package before finalizing, to catch missing precedents earlier than deploy time.
- **Dry-run mode.** Stop before `createPackage` and return the picked set, so the picker can be iterated on without creating packages.
- **Tests.** Unit tests for inference, resolution and expansion using a scripted `StubHub`, using the real Project Tracker inventory above as fixtures.

## 12. Running and testing

```powershell
cd C:\Users\niranjan.b\Documents\GitHub\foursailors_devmcp
uv run uvicorn appian_webhook_server:app --port 8000 --loop asyncio   # terminal 1
uv run uvicorn mock_jira_app:app --port 8500 --loop asyncio           # terminal 2
uv run pytest -q                                                       # tests
```

- Board: http://127.0.0.1:8500. Set Application to `Project Tracker`, describe the change in Comments, set Target env to `target`, and drag the card to Ready for Test.
- To drive picking directly without the board, POST the payload from section 5.1 to `http://127.0.0.1:8000/webhook/jira?sync=true`, then read `GET /runs/{run_id}`.
- Useful endpoints: `GET /healthz`, `GET /environments`, `GET /runs`, `GET /mcp/tools?server=appian-devmcp`, `POST /mcp/connect`.
- `--loop asyncio` is required on Windows.

Config knobs that affect picking: `EXPANSION_DEPTH` (1), `MAX_PACKAGE_OBJECTS` (40), `FAIL_ON_VALIDATION_ERRORS` (true), `APPIAN_DEFAULT_APP_UUID` (Project Tracker), `PACKAGE_NAME_TEMPLATE` (`{ticket_id} Auto Package`).

## 13. Open questions for the team

1. Should dependents ship by default, or only for breaking changes?
2. Is "last modified by the ticket's developer since the ticket started" an acceptable signal? Which Appian username maps to which Jira user?
3. How much model-based inference is acceptable, given the refuse-rather-than-guess rule?
4. Should picking run a pre-flight inspection against the target, given it costs an export and an inspection per run?
5. Should picking ever include groups, folders or data types automatically?
