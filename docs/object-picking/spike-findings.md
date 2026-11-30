# Object Picking v2: Spike Findings (plan section 10)

**Date:** 2026-11-25. **Source site:** foursailors.appian-sites.net. **Dev MCP plugin:** 26.6.110. App Market has 26.9.20, so tool shapes may change on upgrade.

**Method.** Every call was read-only: list*, get*, getObjectDependents, listObjectVersions, plus Appian public docs search. Nothing was created, updated or deleted, and no packages, exports or inspections were made.
- `sandox` has only one interface (one version, empty body), one expression rule, one integration and one connected system. It has no record types, process models, constants or CDTs. So spikes 1, 2 and 4 also **read** Project Tracker objects, without changing anything.
- Calls went one at a time. The one exception was a pair of `getInterface` reads issued together, and the client serialized those anyway.
- Spike 10 timings came from a throwaway script in `%TEMP%` that used the orchestrator's own `appian_mcp_client`. The script and its outputs were deleted afterwards.

## Summary

| # | Spike | Plan assumption holds? | Impact |
| --- | --- | --- | --- |
| 1 | Version diffing | **Yes**, with caveats | Works for interfaces, rules, record types and PMs. With an empty body, no file is written. Record type views, actions and user filters cannot be read at a past version |
| 2 | Reference format | **Partly** | `recordType!` and record fields carry UUIDs. `cons!` and `rule!` appear by **name only**. Lookalike references inside string literals make naive regex parsing wrong. Renamed names are re-rendered in old text |
| 3 | `listObjects` | **Partly** | `lastModifiedFrom` takes a **date only**. Page size is capped at 50. `lastModifiedBy` is a case-sensitive exact match. Covers all package types seen. PM drafts do not move `lastModifiedOn` |
| 4 | Draft semantics | **Answered by docs + live data** | Export takes the latest **published** PM version. A draft ships only if the PM was never published. A draft shows `isCurrent: true` and `version: ""` |
| 5 | Shipping granularity | **Yes** | A package is a list of UUIDs with no version pin. Object state is captured when the **export** starts |
| 6 | History depth and token stability | **Mostly** | History goes back to creation and tokens are simple per-object counters. Versions can be deleted manually, except for record types, sites, portals and web APIs. CDTs have no history at all |
| 7 | Inspection output | **No** | Inspection gives counts only (imported, failed, skipped). It has no per-object new, changed or unchanged status, so it cannot reconcile the ledger per object |
| 8 | User identity | **Yes** | `savedBy` is the Appian **username** (`admin.user`, `Test`). Every PT save I read is `admin.user` |
| 9 | CDT identifiers | **Gap confirmed** | CDTs have no `uuid`; the key is `typeReference` `{ns}Name`. `_load_inventory` skips items without `uuid`, so CDTs are silently dropped |
| 10 | Concurrency and timing | **Yes** | About 0.3 s per call. Queued calls run strictly in order. A queued call's timeout clock starts when it is queued |

---

## 1. Version diffing

**Calls:** `listObjectVersions`, then `getInterface`, `getExpressionRule`, `getRecordType` and `getProcessModel`, each with `version`.

Interface `PT_Dashboard`, v1 compared with v2 (both written via `expressionFilePath`, then diffed):
```
<         text: "Project Tracker Dashboard",
>         text: "Project Tracker",
```
Response (trimmed). The body goes to the file, and `inputs` comes back separately, which makes signature diffs easy:
```json
{"uuid":"_a-..._8347","name":"PT_Dashboard","inputs":[],"versionId":"1",
 "expressionFilePath":"...\\PT_Dashboard_v1.sail"}
```
`PT_interface1` v3 has `inputs: [{name:"title",type:"Text",multiple:false},{name:"subtitle",...}]`, and v1 has `inputs: []`.

**Caveat (verified in source, `expression_rules.py` around line 140):** if the expression at that version is empty, the getter writes **no file** and the response has **no `expressionFilePath` key**. This happened for `S_createLogFile` v1 and `PT_interface1` v1. The diff engine must treat a missing key as an empty body. It must not reuse a stale file from a previous run.

Record type `Project`, v5 compared with v6 (trimmed):
```json
v5: {"fields":[{"uuid":"5d5679e7-...","fieldName":"name",...}, ...], "listColumns":[...]}   // no "relationships" key
v6: {"fields":[{"uuid":"5d5679e7-...","fieldName":"name1",...}, ...],
     "relationships":[{"relationshipName":"customer","targetRecordTypeUuid":"6d27af6a-...","relationshipType":"MANY_TO_ONE",...}]}
```
- Field rename is visible as the same field `uuid` with a new `fieldName`.
- An added relationship is visible.
- Keys are **omitted** when empty (`relationships`, `titleExpression`). Diff against a missing key, not an empty list.
- `Task` with `version:"6"` returns relationships, so the versioned path does include them.

Process model `PT_testtt`, `version:"4.0"` compared with current: the versioned response is a full snapshot with `processVariables` (name, type, isParameter, default value) and `nodes` (type, name, `data.inputs[].expression`, `customOutputs`). Diffable.

**Not available at a past version:**
- `listRecordTypeViews`, `listRecordTypeActions`, `listRecordTypeUserFilters` and `listProcessModelNodes` take no `version` argument.
- `getRecordType` (current or past) does not include views, actions or user filters.
- So the plan's "record type: views, actions, user filters" diff cannot be computed from history.

Not exercised: `getConstant`, `getIntegration`, `getWebApi` with a version. Their schemas accept `version`.

**Verdict:** the plan holds for expressions, inputs, fields, relationships, list columns and PM nodes. It does not hold for record type views, actions and user filters.

## 2. Reference format

From `PT_ProjectList` and `PT_Dashboard`:
```
'recordType!{bb89681e-bbb8-4ca2-bb16-0b621363761b}Project'
'recordType!{bb89681e-...}Project.fields.{5d5679e7-ddc3-43ec-bb10-256e2a65166e}name1'
```
From `PT_revc` v6: `"revan2" & ri!check & cons!PT_rev & ri!suffix`. **Constants appear by name, with no UUID.**

`rule!` was not seen live, because no object in either app calls a rule. The vendor skill (`references/confirmation-patterns.md`) says rules are written `rule!Name` but stored by UUID internally, and that renames update the text automatically.

**Names are re-rendered at read time.** `PT_ProjectList` has one version, saved 2026-10-29. At that time the Project field was `name` (Project v5 on 2026-11-12 still says `name`). Today that same v1 text shows `...}name1`. So:
- Record field references are bound by UUID.
- A field rename does not create a new version of its dependents, and does not break them.
- Old-version text shows current names, so renames do not cause spurious diffs.

**String literals fool regex parsing.** `PT_testtt` PM node input:
```
"expression":"=\"\"\"revan2\"\" & ri!check & cons!PT_rev & ri!suffix\""
```
Here `cons!PT_rev` sits inside a string. `getObjectDependents(PT_rev)` correctly lists only `PT_revc`, and not `PT_testtt`:
```json
{"dependents":[{"uuid":"_a-..._8278","type":"APPLICATION","breadcrumb":"Application Content"},
               {"uuid":"_a-..._10635","type":"FREEFORM_RULE","name":"PT_revc","breadcrumb":"Expression Rule Definition > Line: 1"}],"totalCount":2}
```
PMs also reference plug-in smart services by type id (`"type":"com.foursailors.ruletools.fsSaveRule"`). That is a target-side requirement which no package object covers.

**Verdict:**
- `recordType!` and field references can be parsed exactly by UUID.
- `cons!` and `rule!` must be resolved by name against the inventory.
- The parser must skip string literals.
- `getObjectDependents` inverted across the inventory should be the **primary** precedent source, with parsing as the cross-check. Plan 3.5 has them as equals.

## 3. `listObjects` (`appUuid` + `lastModifiedFrom`)

```json
{"items":[{"uuid":"_a-..._10690","name":"PT_interface1","type":"INTERFACE","description":"",
           "lastModifiedBy":"admin.user","lastModifiedOn":"2026-11-24 12:32:25.472","url":"..."},
          {"uuid":"0002f0c2-...","name":"PT_testtt","type":"PROCESS_MODEL","lastModifiedBy":"admin.user",
           "lastModifiedOn":"2026-11-24 12:19:15.416"}],          // PMs have no url
 "total":6,"limit":50,"offset":0}
```
- `limit:100` comes back as `limit:50`. `offset` paging works (`offset:15, limit:5` returned the last 4 of 19).
- `lastModifiedFrom:"2026-11-24T12:00:00Z"` fails with `Invalid lastModifiedFrom ... Expected an ISO date (yyyy-MM-dd)`. **Day granularity only.** Query from the day before the baseline, then filter on `lastModifiedOn` in our code.
- `lastModifiedOn` has no timezone marker, but it equals the UTC `savedOn` (Project: `11:49:04.483` in both). Treat it as UTC.
- Interface `savedOn` is rounded to whole seconds and can be up to 1 s later than `lastModifiedOn`. Allow ±1 s.
- Types seen with `appUuid`: RECORD_TYPE, INTERFACE, EXPRESSION_RULE, PROCESS_MODEL, CONSTANT, INTEGRATION, CONNECTED_SYSTEM, FOLDER, GROUP. KNOWLEDGE_CENTER and PROCESS_MODEL_FOLDER folders are not returned.
- DATA_TYPE, DATA_STORE, SITE, WEB_API, DOCUMENT, PORTAL and DECISION were not present in either app, so they are untested with `appUuid`.
- `lastModifiedBy:["Test"]` returned 3 objects, while `["test"]` returned 0. **The filter is case-sensitive.**
- **PM drafts do not move `lastModifiedOn`.** `PT_testtt` draft saved at `12:32:22.93`, but `lastModifiedOn` is `12:19:15.416`, the time of published 4.0. That is consistent with what exports.
- `listApplicationObjects` items have no modified time, so `listObjects` is the only cheap "changed since" source.

**Verdict:** holds, with date-only bounds.

## 4. Draft semantics

```json
{"type":"PROCESS_MODEL","versions":[
  {"version":"","isCurrent":true,"isDraft":true,"savedBy":"admin.user","savedOn":"2026-11-24T12:32:22.930000+00:00"},
  {"version":"4.0","isCurrent":false,"isDraft":false,"savedOn":"2026-11-24T12:19:15.420000+00:00"}, ...],"total":5}
```
`getProcessModel` without `version` returns the **draft** (`versionId:""`), and its body differs from 4.0 (a different `ruleUuid` default and `Definition`).

Appian docs ([Deployment Best Practices, Processes](https://docs.appian.com/suite/help/26.6/Deployment_Best_Practices.html)) and KB-1254 say:
- Exporting a PM takes the latest **published** version.
- The draft is used only if no published version exists.
- Import publishes a new version and overwrites target drafts.

Data stores behave the same way: a draft exports only until the first publish. *(Rephrased for compliance with licensing restrictions.)*

**Verdict:** a draft never ships, unless the PM was never published.
- For PMs, "pending" and the ledger token must use the newest **non-draft** version.
- `isCurrent` means "what Designer shows", not "what ships".
- A draft newer than the newest published version should produce a warning: "unpublished PM changes will NOT ship".

## 5. Shipping granularity

`getPackage` (APP-1003 Auto Package):
```json
{"objectCount":2,"createdByUserUuid":"_h-0000f08d-...","objects":[
  {"uuid":"0000f0a0-2951-...","type":"{http://www.appian.com/ae/types/2009}ProcessModel","name":null,"description":null}, ...]}
```
A package stores only UUID and type QName. There is no version, and PM names are not resolved.

Docs ([Deployment Best Practices, General rules](https://docs.appian.com/suite/help/26.6/Deployment_Best_Practices.html)):
- Export captures object state when the export starts.
- Objects are matched across environments by UUID.
- When several packages deploy together, shared objects must be the same version.

**Verdict:** holds. Consequence: what ships is decided at **export (deploy) time**, not at packaging time. Saves made between packaging and deploy ship too.

Side observation: APP-1003 ("I changed the Project record type by adding a region field") contains only the two PMs and not Project. Project has no `region` field. This is a useful replay-harness data point.

## 6. Version history depth and token stability

- Tokens are per-object counters: `"1"`…`"6"` for rules, interfaces and record types, `"1.0"`…`"4.0"` for PMs, and `""` for drafts. Getters echo the token as `versionId`.
- The full chain back to creation was present: `S_createLogFile` v1 from 2026-10-17, and PT objects from 2026-10-29.
- `total` counts were identical across repeated reads.
- `savedOn` precision varies by type: interfaces and rules use whole seconds (`...+00:00`), record types and PMs use microseconds. `datetime.fromisoformat` parses both.
- Docs ([Managing Object Versions](https://docs.appian.com/suite/help/26.6/Managing_Object_Versions.html)):
  - Appian keeps all versions until someone deletes them by hand. Editors can delete older versions of most types. Record types, web APIs, portals and sites cannot.
  - Security changes and version deletions are logged as updates **without creating a version**.
- CDTs: `listObjectVersions("{urn:...}JEIM_Policy_Comment")` returns "No version history available". `getCustomDataType` gives `versionId` (a UUID) and `lastModifiedAt` instead.

**Verdict:**
- Tokens can be compared numerically within one object, and history is deep.
- A shipped token can disappear if someone deletes versions, so the `savedOn` fallback in 3.1.4 is needed.
- Security-only changes are invisible to version history.
- CDTs need a separate path: `versionId` or `lastModifiedAt`.

## 7. Inspection output

No new inspection was run, because it uploads to the target and creates an inspection record. Evidence:

1. Real shape captured earlier (`.agents/deploy-feature-tracker.md`):
   ```
   {status, summary:{objectsExpected:{total,imported,failed,skipped},
    problems:{totalErrors,totalWarnings,warnings:[{objectName,objectUuid,warningMessage}],errors:[...]}}}
   ```
2. Docs (Deployment API, Get Inspection Results, under [Deployment REST API](https://docs.appian.com/suite/help/26.6/Deployment_Rest_API.html)):
   - `skipped` counts objects expected to be skipped "because there were no changes".
   - Per-object entries exist only for errors and warnings.
   - A missing precedent comes back as an error on the dependent, with the precedent's UUID inside `errorMessage` (example: `required precedent is missing: datatype [uuid={urn:...}APN_Account ...]`). *(Rephrased for compliance with licensing restrictions.)*

**Verdict:** the plan's assumption does not hold. There is no per-object new, changed or unchanged list.
- What inspection can do: "skipped == total" means the whole package is already on the target, and errors name missing precedents.
- Per-object reconciliation would need one export and one inspection per object. That is slow and creates artifacts.
- The deployment log after an import might list per-object results. This is unverified and needs a past deployment UUID (read-only `get_deployment_log`).

## 8. User identity

- `savedBy` and `lastModifiedBy` are **usernames**: `admin.user`, `Test`, and `Administrator` on system CDTs. Proof: the `lastModifiedBy` filter, which is documented as taking usernames, matched `Test`.
- `listGroupMembers` user shape: `{"type":"user","name":"admin.user","displayName":""}`.
- `getPackage.createdByUserUuid` is a different identity space (`_h-...`).
- **Every PT version I read was saved by `admin.user`.** That is 28 versions across 6 objects. `listObjects` also shows `admin.user` as the last modifier of all 19 PT objects. In sandox, the only other saver is `Test`.
- `PT_revc` versions 1–6 were written by a process (`PT_testtt` uses a plug-in smart service, run as initiator). So `savedBy` is whoever *ran* the process, not who designed the change.

**Verdict:** the format is clear (map Jira user to exact-case username). But in this environment, attribution by user cannot separate developers, because everything is `admin.user`.

## 9. CDT identifiers

- `listCustomDataTypes` item: `{"typeReference":"{urn:com:appian:types:JEIM}JEIM_Policy_Comment","name":"...","id":4984,"description":"","isHidden":false}`. There is no `uuid`.
- `listObjects(types:["DATA_TYPE"])` uses the qualified name **as** `uuid`, and includes `?list` twins plus record-type-backed types `{urn:com:appian:recordtype:datatype}<recordTypeUuid>`. Total 4,860 across the site.
- `getObjectDependents` accepts and returns the qualified name (per its schema). The live call on an orphan CDT returned `[]`.
- `listApplicationObjects.customDataTypes` is served by `listApplicationCustomDataTypes` (`objects.py` line 272). Neither app has a CDT, so its item shape was not seen live. It is very likely the same model as above.
- `appian_webhook_server.py` has two `_load_inventory` functions, one for packaging (around line 955) and one for the deploy auto-fix (around line 1623). Both do `if not item.get("uuid"): continue`, so **every CDT is silently dropped from both inventories** (handoff gap 7).

**Verdict:** gap confirmed in code. Key CDTs by `typeReference`, ignore the `?list` twins, and get pending status from `getCustomDataType.lastModifiedAt` and `versionId`.

## 10. Concurrency and timing

Script using `appian_mcp_client.McpHub`, 14 PT objects, strictly sequential, run twice:

| Measure | Run 1 | Run 2 |
| --- | --- | --- |
| Startup (cookie session reused, no SSO prompt) | 2.81 s | 2.86 s |
| `getObjectDependents` median / max / total for 14 | 0.31 / 1.60 / 5.84 s | 0.32 / 1.24 / 5.58 s |
| `listObjectVersions` median / max / total for 14 | 0.30 / 0.37 / 4.36 s | 0.30 / 0.34 / 4.27 s |
| Two calls queued together: 1st caller / 2nd caller / wall | 0.30 / 0.60 / 0.60 s | 0.30 / 0.59 / 0.59 s |

- The server is strictly serial: the second caller waits for the first.
- A full inverted-dependents graph for PT costs about 5 s. For a 1,000-object app it would be about 5 minutes, so cache by object version.
- **Client detail** (`appian_mcp_client.py`, `call_tool`): each call's budget (`MCP_CALL_TIMEOUT` 240 s + 30) starts at **enqueue**. If a run `gather`s many calls, the later ones can time out while still waiting in the queue. Issue graph-building calls sequentially, or size budgets per batch.

---

## Plan changes these findings force

1. **3.1 discover_pending.** Use the date-only `lastModifiedFrom` (baseline date minus one day) and filter in code on UTC `lastModifiedOn` with ±1 s tolerance. For PMs, ignore draft entries when deciding pending, and record the ledger token as the newest non-draft version.
2. **3.1 / 4 CDTs.** CDTs have no version history. Key them by `typeReference`, drop the `?list` twins, and track `versionId` and `lastModifiedAt` from `getCustomDataType`. Fix both `_load_inventory` functions to use `typeReference` when `uuid` is missing. This belongs in Phase 1.
3. **3.2 attribution.** All observed saves are `admin.user`, and process-driven saves attribute to the initiator. Until developers use personal accounts, the "mine vs foreign" split degrades to time-window only, and the plan's own rule then forces every pick to `review`. This needs a decision (question 1).
4. **3.3 is_breaking.** Record field references and `rule!` references are bound by UUID and re-rendered, so **renaming a field or an object is not breaking**.
   - Breaking means: a field, relationship or node is removed; a field type changes; a rule or interface input is removed or renamed (keyword calls break); an input type changes.
   - Update the table in section 7 ("Renamed objects… treat as breaking").
5. **3.3 record type diffs.** Drop views, actions and user filters from the per-version diff, because there is no `version` argument for them. If the record type version changed but fields, relationships, list columns and source are identical, label the change "non-field record type change (views, actions, filters or security)" and send it to `review`, not `auto`.
6. **3.3 diff engine.** A missing `expressionFilePath` means an empty body. Treat missing keys as empty. Write files to a per-run temp directory.
7. **3.5 precedents.** Make inverted `getObjectDependents` the primary source. It is cheap at about 0.3 s per call, and string-literal-safe. Parsing is the cross-check: UUIDs for `recordType!` and fields, names for `cons!` and `rule!`, skipping string literals. Record plug-in smart service type ids in PMs as `required_but_not_packageable` (a target plug-in).
8. **3.7 and section 4, claims vs export time.** Export captures state at deploy time, so saves after packaging ship too. Add a **drift check at deploy**: re-read `listObjectVersions` for every package object right before export. Any version newer than the claim goes to `needs_attention` or review. Write `shipped` tokens from that pre-export read, not from packaging time.
9. **Phase 5 reconciliation via inspection.** Inspection has no per-object status. Downgrade this to:
   - a package-level "skipped == total" check,
   - missing-precedent errors (already parsed by the deploy auto-fix),
   - optionally per-object deployment-log lines, if a log proves to carry them.

   The baseline has to come from people (`PICKER_BASELINE_ISO`) plus our own deploy history.
10. **Section 7, security.** Security changes create no version (Appian docs), so they are invisible to pending detection. Document this as a known blind spot.
11. **Section 7, deleted versions.** Shipped tokens can vanish from history, except for record types, web APIs, portals and sites. Keep the `savedOn` fallback and log when it is used.
12. **3.8 tiers.** "Draft newer than published" is a warning that the changes will **not** ship. It is not a reason to ship the draft.
13. **Client.** Issue graph-building calls sequentially, or raise per-call budgets. Do not `gather` dozens of calls through the hub.
14. **Plan section 10 says "record findings in `.agents/`".** They are in this file instead, as requested.

## Not verified (needs a write, an inspection, or data we don't have)

- Whether a security-only change moves `listObjects.lastModifiedOn`.
- `rule!` reference text in a live object. Neither app has a rule call.
- `listApplicationObjects.customDataTypes` item shape with a real app CDT.
- Whether a deployment log lists per-object imported or skipped lines.
- `listObjects` with `appUuid` for DATA_STORE, SITE, WEB_API, DOCUMENT, PORTAL and DECISION.
- Token behaviour after a version is deleted (renumbering is unlikely but untested).
