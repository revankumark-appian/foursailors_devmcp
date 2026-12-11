# Object Picking v2: Implementation Plan (v2.1)

**For:** the Kiro agent working in `foursailors_devmcp`.
**Read first:**
- `object-picking-handoff.md`: system context, current code, existing contracts, design rules.
- `spike-findings.md`: live Dev MCP behavior this plan now relies on.

This plan builds on both and does not repeat them.

**Goal:** pick the exact set of Appian objects a user story needs to ship, with zero *silent* mistakes. When the evidence is weak or shared, ask a human instead of guessing.

**v2.1 (2026-11-25):** updated with the spike results and the team's decisions. The changelog is at the end.

---

## 0. Confirmed facts and constraints (these change the design)

1. `listObjectVersions` entries carry only: `version`, `isCurrent`, `isDraft`, `name`, `description`, `savedBy`, `savedOn`.
   - **There is no version comment and no ticket ID.** The team will not adopt a "ticket ID in the save comment" convention.
   - Attribution has to come from who changed what and when, plus what changed.
2. User stories are written from the **user's perspective**, not technically. Lexical matching on object names is not enough.
3. Two stories can edit the same object. The system must **detect** it and force a decision instead of guessing.
4. The team uses all deployment styles: one story at a time, batches and bundling. The design must not assume one order.
5. The Dev MCP sees only the source site. Target state is tracked by us (a ledger). Inspection only gives package-level counts (spike 7).
6. **Account reality.** Real client apps have personal Appian accounts. The test environment has a single account (`admin.user`), and process-driven saves are credited to whoever ran the process. Attribution therefore has two modes (3.2).
7. **What ships.** A package is a list of UUIDs with no version pin. Appian captures each object's state when the **export** starts, which is deploy time, not packaging time (spike 5).
8. **Process model drafts never ship** unless the model was never published. A draft shows as `isCurrent: true`, `version: ""` (spike 4).
9. **The Dev MCP plugin stays at 26.6.110.** Do not upgrade until the contract check (8.6) exists and passes on the new version.
10. **No exports or inspections** may be run by the picker, its tests or any spike without explicit approval. The only inspections are the ones the existing deploy flow already runs when a human deploys.

Remaining unverified items are listed in section 10. Everything else marked **[VERIFY]** in v2.0 was settled by the spikes.

---

## 1. Core idea: three sets

Picking is a set operation, not "match ticket text to names":

- **P, the pending set:** objects with at least one **published** (non-draft) version that has not been shipped to the target. For CDTs, which have no history, a changed `versionId`. Only objects in P can be packaged.
- **C, the claimed set:** pending versions already assigned to a ticket. They are not available to another ticket without a conflict decision.
- **S, the story set:** the subset of P that belongs to *this* ticket, plus the precedents it requires.

> Include object X if and only if X is pending AND (this story changed it OR this story's included objects need it to work).

---

## 2. Design principles (keep the handoff rules, add these)

1. **Evidence beats text.** Version history and diffs are primary. Ticket text corroborates and disambiguates.
2. **Closed world.** Everything picked must exist in the source application inventory. A model-based step may only rank or label candidates we supplied.
3. **Three outcomes per candidate:** `auto`, `review` or `excluded` (with a recorded reason). Nothing is silently dropped or silently included.
4. **Unexplained changes are surfaced.** A change the ticket text doesn't explain goes to `review`.
5. **Success metric:** the false-`auto` rate is as close to zero as possible. The review rate is the tunable trade-off.
6. **Additive contract changes only.** `JiraWebhookPayload`, `SelectedObject`, `RunReport` and `DeployRequest` may gain optional fields. Existing fields keep their meaning.
7. **Never mark an object shipped without evidence.** Evidence is either an export we performed and saw deploy successfully, or an explicit human mark (`POST /ledger/mark-shipped`).
8. **Read-only by default.** Dry runs and tests call only `get*`, `list*` and `validate*` tools, enforced in code. They write no ledger or claim rows.
9. **Sequential MCP calls.** Calls are serialized per server, and a queued call's timeout starts when it is queued (spike 10). Never `gather` MCP calls. Cache by object version.

---

## 3. The new picking pipeline

Replace the logic of steps 3 and 4 in `PackagingWorkflow.run` with the steps below. Keep `read_ticket`, `resolve_application`, `validate_objects`, `create_package` and `check_target_env`.

| # | Step | Purpose |
| --- | --- | --- |
| 2 | `resolve_application` | Inventory pages truncated types via the type-specific list tools. CDTs are keyed by `typeReference`, and `?list` twins are skipped (**Phase 1**) |
| 3 | `discover_pending` | Find P (3.1) |
| 4 | `attribute_changes` | Classify each pending version in the run's attribution mode (3.2) |
| 5 | `summarize_changes` | Diff each candidate into a **change summary** (3.3) |
| 6 | `match_intent` | Match ticket text to change summaries (3.4) |
| 7 | `add_precedents` | Add pending precedents of picked objects (3.5) |
| 8 | `conditional_dependents` | Add dependents only when needed (3.6) |
| 9 | `detect_conflicts` | Shared and cross-ticket objects (3.7) |
| 10 | `decide_tiers` | Assign auto, review or excluded (3.8) |
| 11 | `review_gate` | Stop for approval, or continue (3.9) |
| 12 | `validate_objects`, `create_package` | As today, then record claims |

Seeds named in the ticket still work. They become strong evidence and are still checked against P.

### 3.1 `discover_pending`

1. Read the ledger (section 4): the application baseline, per-object shipped tokens, and this ticket's In Progress snapshot.
2. **Candidate scan.** Page `listObjects(appUuid, lastModifiedFrom=<date(baseline) minus 1 day>)` until exhausted.
   - The filter takes a **date only** (`yyyy-MM-dd`) and the page size is capped at 50.
   - Filter in code on `lastModifiedOn > baseline`. `lastModifiedOn` has no timezone marker but is UTC.
   - Allow ±1 s tolerance against `savedOn`, which is rounded for interfaces and rules.
3. Keep only objects present in the inventory and mappable to a package type.
   - `listObjects(types=[DATA_TYPE])` uses the qualified name as `uuid`. Ignore `?list` twins.
   - KNOWLEDGE_CENTER and PROCESS_MODEL_FOLDER folders are not returned. They are never packaged anyway.
4. For each candidate, call `listObjectVersions` sequentially, paged.
   - A version is **pending** if it is newer than the ledger's shipped token for that object.
   - Tokens are per-object counters (`"6"`, or `"4.0"` for process models) and are compared numerically.
   - **Drafts** (`isDraft` true or `version == ""`) never count as pending.
   - If the shipped token is no longer in history (someone deleted versions), fall back to `savedOn` and log `token_fallback` in step data. Record types, web APIs, portals and sites cannot have versions deleted.
   - Objects with no ledger entry use the baseline time.
5. **CDTs** have no version history. Use `getCustomDataType`. A CDT is pending if its `versionId` differs from the shipped `versionId`, or, with no ledger entry, if `lastModifiedAt > baseline`. A changed CDT always goes to `review` (DB scripts, section 7).
6. **Process model drafts.**
   - A draft newer than the newest published version: warn that the unpublished changes will **not** ship.
   - A model that was never published: the draft is what ships, so treat it as pending and send it to `review`.
7. Security-only changes create no version (Appian docs). They are invisible here; see section 7.
8. Cache per run. Sequential calls only.

### 3.2 `attribute_changes` (two attribution modes, chosen per run)

**Mode selection** (recorded as `attribution_mode` with its reason in step data and on the run):

| Mode | Chosen when |
| --- | --- |
| `user_and_window` (primary) | The ticket's developer(s) are mapped in `JIRA_TO_APPIAN_USERS` **and** the app shows more than one distinct non-system `savedBy`. Count over the app's `listObjects` `lastModifiedBy` values plus the pending versions' `savedBy`, excluding `PICKER_SYSTEM_ACCOUNTS` |
| `window_only` (fallback) | Otherwise: the single-account test environment, unmapped developers, or only service-account saves |

**Work window and changed set**
- **Start**, in order of preference: the ticket's In Progress event (with its snapshot), the developer's previous Ready for Test event, the ledger baseline. **End** is the Ready for Test event time. Add `WORK_WINDOW_BUFFER_MINUTES` on both sides.
- **Changed set (primary): snapshot diff.**
  - On the In Progress event, store a snapshot `{uuid: lastModifiedOn}` for the app (`listObjects(appUuid)`, paged, sequential).
  - At Ready for Test, re-read the same way. Objects whose `lastModifiedOn` moved since the snapshot, or that are new since it, form the ticket's **changed set**.
  - Process model drafts do not move `lastModifiedOn`, which matches what ships.
- **Fallback only:** if no snapshot exists, use the clock window (`savedOn` within start to end, with the buffer).

**Classification per pending version**

`user_and_window`:
- **mine:** `savedBy` is one of the ticket's mapped developers AND the object is in the changed set (or `savedOn` is in the window, by fallback).
- **claimed-by-other:** in another ticket's claim (ledger).
- **system:** `savedBy` is in `PICKER_SYSTEM_ACCOUNTS`, a shared or service account. It cannot be attributed and goes to `review`.
- **foreign:** everything else.

`window_only` (identity-free; `savedBy` is ignored except for system accounts):
- **in_window:** the object is in the changed set, unclaimed, with no signal below.
- **(a) overlap:** another in-flight ticket's window overlaps this one, and this object has a pending version saved inside the overlap (or is in both tickets' changed sets). Applied per object, so changes outside the overlap are not penalized.
- **(b) claimed-by-other:** the version is claimed by another ticket in the ledger.
- **(c) predates_window:** pending versions saved before this ticket's window starts, and unclaimed.
- **(c2) after_window** (added after Phase 5b): pending versions saved AFTER this ticket's window ended, and unclaimed. Reason: "saved after this ticket's work window ended". Same severity and handling as (c); it is its own kind so the report says which side of the window the stray save is on.
- **system:** saved by a shared or system account. Goes to `review`.

In `window_only`, a pick is `auto` only with **strong corroboration**, meaning a named seed or a text match at or above `TEXT_MATCH_STRONG_THRESHOLD` against the change summary, **and** none of (a), (b) or (c). Everything else is `review`. This does not force every pick to review.

**Developers and identity**
- New optional payload fields: `metadata.developers` (list) or `metadata.assignee`.
- `JIRA_USER_ID_FORMAT` (`account_id` | `email` | `display_name`) says which Jira identifier the payload carries, because it is not yet known. `JIRA_TO_APPIAN_USERS` keys use that format.
- Values in `JIRA_TO_APPIAN_USERS` are **exact-case Appian usernames**, and comparisons are exact. The `listObjects` `lastModifiedBy` filter is case-sensitive (spike 8).
- `savedBy` is the Appian username. Process-run saves are credited to the initiator, so add the accounts that run such processes to `PICKER_SYSTEM_ACCOUNTS`.

**In Progress tracking.** When a ticket moves to In Progress, record `{ticket_id, assignee, appian_user, started_at}` in `inflight`, store the app snapshot, and return 200. A rework (a second In Progress event) takes a new snapshot and keeps the old one for audit. Other statuses stay ignored.

### 3.3 `summarize_changes`

Diff each candidate's newest relevant version against the version just before its first pending one (the shipped or baseline version). Use the `version` argument on the getters.

| Type | What to extract |
| --- | --- |
| Interface and expression rule | Expression via `expressionFilePath`, diffed with `difflib`: added and removed string literals, referenced `rule!`, `cons!`, `recordType!` and field identifiers. Inputs come from the separate `inputs` list (name, type, multiple) |
| Record type | By field `uuid`: added, removed, renamed and type-changed fields. Also relationships, `listColumns`, source (`sourceType`, `tableName`, `dataSourceName`) and `securityRules` when present. **Views, actions and user filters cannot be read at a past version.** If the version moved but none of the diffable parts changed, label it "non-field record type change (views, actions, filters or security)" and send it to `review` |
| Process model | By node `uuid`: added, removed and renamed nodes, node types (including plug-in smart services), references in node expressions, `processVariables` (name, type, isParameter) |
| Constant | Value and type change |
| CDT | Fields from `getCustomDataType`. There is no history, so compare against the field snapshot stored in the ledger at the last ship; if there is none, "changed, previous unknown" goes to `review` |
| Data store, integration, web API, connected system | Configuration members, value or type change. An output-shape change on a web API or integration goes to `review` |
| New object (no earlier version) | Name, description, and the first N lines or fields of its definition |

**Diff engine rules (spike 1)**
- A getter with an empty expression writes **no file** and returns **no `expressionFilePath` key**. Treat that as an empty body.
- Keys are omitted when empty (`relationships`, `titleExpression`). Treat a missing key as empty.
- Write files to a per-run temp directory (`PICKER_TMP_DIR`) and delete it at the end of the run.
- Names inside old-version text are re-rendered with **current** names, so renames do not show up as text diffs.

**`is_breaking`** decides whether dependents matter (3.6).
- **Breaking:** removal of a field, relationship, node, process parameter or constant; a field type change; a rule or interface input that is **removed, renamed or type-changed** (keyword callers break); a CDT field rename or removal (treated as breaking until verified).
- **Not breaking:** a record field rename and an object rename. References are bound by UUID and re-rendered (spike 2). Additive changes are not breaking.
- **Review, not breaking:** an output-shape change on a web API or integration.

Store a normalized `ChangeSummary` per object: `{added_terms, removed_terms, referenced_identifiers, is_new, is_breaking, review_reasons, version_range, summary_text}`.

### 3.4 `match_intent` (user-perspective text to objects)

**A. Deterministic matcher (always on)**
1. Build a vocabulary per candidate from its object name, its description, the change summary's added and removed terms, and for record types the field names and display labels.
2. Normalize the ticket text: lowercase, singularize, and 4-character prefix stemming (as today).
3. Apply a configurable synonym and glossary file (`picker_synonyms.yaml`). For example: grid, list, table and report; dropdown, picklist and select; page, screen, form and interface; priority, severity and urgency.
4. Score each candidate by the overlap with its vocabulary. **Change-summary terms weigh much more than name terms.**
5. Emit `{text_score, matched_terms, evidence_strings}` per candidate. `TEXT_MATCH_THRESHOLD` marks a match, and `TEXT_MATCH_STRONG_THRESHOLD` marks strong corroboration (used by `window_only`).

**B. Model-assisted matcher (behind a flag, optional)**
- The model sees only the closed candidate list with change summaries, has no tools, and must return strict JSON.
- Every returned object must be a supplied candidate, and every evidence string must appear in that candidate's change summary. Anything else is discarded.
- A model "yes" alone never produces `auto`.
- The matcher is skipped when no API key is configured.

### 3.5 `add_precedents` (what picked objects use)

A precedent is needed only if it is itself **pending**.

1. Build the reference graph once per run, **sequentially**, and cache it by object version in `ref_graph`.
   - **Primary: inverted `getObjectDependents`** across the inventory. Edge `S -> X` means S uses X. It costs about 0.3 s per object and ignores lookalike references inside string literals.
   - **Cross-check: definition parsing.**
     - `recordType!{uuid}Name` and `...fields.{uuid}name` are parsed by UUID.
     - `cons!Name` and `rule!Name` are name-only, resolved against the inventory. `rule!` covers rules, interfaces, integrations and decisions.
     - The parser must skip string literals (spike 2: a `cons!` inside a string is not a reference).
     - Log disagreements between the two sources in step data.
   - CDT edges use qualified names (`{ns}Name`).
2. For every picked object, add each referenced object that is in the inventory, a package type, and pending.
3. Repeat until nothing new is added. Precedents are required, so they ignore the expansion depth. They still respect `max_objects` and the blocklist, and the run fails loudly if the cap would drop a required object.
4. Tag them `origin=dependent`, `reason="required by <X>: <identifier>"`.
5. A required precedent that is pending but foreign, claimed-by-other or flagged by (a), (b) or (c) is a conflict (3.7).
6. These are `required_but_not_packageable` and go to `review`:
   - a referenced group, a folder, or an object outside the application;
   - a **plug-in smart service** node type in a process model (`com.foursailors...`), which needs the plug-in on the target.

### 3.6 `conditional_dependents`

- Include a dependent D of picked object X only if:
  - **(a)** D is pending and attributed to this story (mine, or in_window with no conflict signal), **or**
  - **(b)** X `is_breaking` and D is pending, or D references the removed element or the changed input. A removed record field is detected by its field UUID in D's expression; a changed rule input by D calling `rule!X(oldName: ...)`.
- Otherwise record D as `excluded: dependent unchanged, non-breaking change`.
- If X is breaking and D is not pending: add a `review` item saying "D references removed element Y. It was not changed, so it may break."
- Dependents keep honouring `max_objects`, the blocklist and the inventory fence.

### 3.7 `detect_conflicts` (the "same object in two stories" problem)

Appian ships an object whole, at its state when the export starts (verified). We cannot ship only "my half".

| Situation | Mode | Action |
| --- | --- | --- |
| All pending versions mine (or in_window with no signal) | both | Eligible for `auto` |
| Some versions claimed by another ticket | both | `conflict` |
| Some versions foreign (another user) | `user_and_window` | `conflict` |
| Saved by me **after** another developer's later version | `user_and_window` | `conflict` |
| Another in-flight ticket has a developer who saved X in their window | `user_and_window` | `conflict` (`warn`) |
| (a) Window overlap with another in-flight ticket on X | `window_only` | `conflict` (`warn`), goes to review |
| (c) Pending versions predate this ticket's window, unclaimed | `window_only` | `conflict`, goes to review |
| Saves by a shared or system account | both | `review` (cannot be attributed) |

A human resolves a conflict with **bundle**, **hold** or **override**, and the decision is recorded. Each conflict report shows the object, which versions belong to whom (user and time), the claiming ticket and the change summary.

### 3.8 `decide_tiers`

| Tier | Conditions |
| --- | --- |
| **auto** | `user_and_window`: pending, all pending versions mine, no conflict, and at least one corroborating signal (a named seed, a text match at or above threshold, or being a required precedent of an `auto` object). `window_only`: pending, in_window, none of (a), (b) or (c), and **strong** corroboration (a named seed or a strong text match) |
| **review** | Mine or in_window but no corroboration; text-only match; any conflict; an unmapped developer in `user_and_window` (this switches the run to `window_only`); system-account saves; a never-published process model; a non-field record type change; any CDT change; an integration or web API output-shape change; a required-but-not-packageable object |
| **excluded** | Text match but **not pending**; a dependent unchanged on a non-breaking change; a denylisted test or scratch object (`TEST_OBJECT_DENYLIST`) |

A process model draft newer than its published version is a **warning** that the changes will not ship. It never ships the draft.

Each decision stores `signals` (source, value, weight) and a one-line `reason`. Confidence labels stay `exact | high | medium | low`.

### 3.9 `review_gate`

- If every candidate is `auto` or `excluded` and there are no conflicts, continue to validate and create.
- Otherwise stop with run state `needs_review` and a `proposal` (`auto`, `review`, `excluded`, `conflicts`) in the report.
- `POST /runs/{run_id}/review` accepts `{include: [uuid], exclude: [uuid], conflict_decisions: {uuid: "bundle"|"hold"|"override"}}`.
  - Included review items get `origin=seed` and `reason="approved by <user>"`.
  - `hold` stops the run and keeps the ticket unclaimed.
- **Dry run** (`?dry_run=true`):
  - Phase 1: stops before `create_package`.
  - From Phase 5: stops after `decide_tiers`.
  - Always: only `get*`, `list*` and `validate*` Dev MCP tools may be called (enforced by a guard), and **no ledger or claim rows are written**.

### 3.10 Independent tickets: the final flow (as built, v2.2)

`PICKER_INDEPENDENT_TICKETS=true` (default off, needs `PICKER_MODE=v2`) changes how 3.2, 3.7 and 3.8 behave so that each
ticket is judged only on its own work. With it off, 3.8 stands as written.

**Window and attribution**
- The window is the ticket's own span, from its latest In Progress event to Ready for Test. The fallbacks to the developer's
  previous Ready for Test and to the baseline are not used, so a ticket that never went In Progress has no window.
- A mapped assignee always selects `user_and_window`, however many users have saved in the application. A missing or unmapped
  developer still selects `window_only`.
- Each version saved inside the window carries an `in_window` signal, whatever its class, so a claimed version can still be
  recognised as saved in this ticket's window.

**Tiers** (replaces the 3.8 table in this mode)

| Situation | Tier |
| --- | --- |
| The assignee saved it after In Progress and the ticket names it, by name, description or synonym | `auto` |
| The assignee saved it after In Progress, but the ticket does not mention it | `review` |
| That version is claimed by another ticket and was saved in this window | `review`, naming the ticket |
| An `auto` object needs it and the assignee also changed it | `auto` (precedent) |
| Only someone else changed it, or the assignee only saved it before In Progress, or a claim outside the window | `excluded`, with who and when |

- A text-only match is enough for `auto` when the saves are the assignee's (this replaces the 3.8 "text-only match"
  review trigger in `user_and_window`). In `window_only` a strong match is still required.
- An object appears in the proposal only if the assignee saved a version of it in the window, or the ticket names or matches
  it, or an object needs it. Anything else with unshipped changes (someone else's work, for example) is not listed, not even
  as `excluded`.

**Flags instead of blockers.** Conflicts no longer block: `conflicts` is empty and the same findings are `flags` on the
proposal and on each entry (counts include `flags`). Also flags, not review reasons: a test-like name, a data type, data store,
site or constant change, a process model that was never published (shown with the warning that its draft will not ship), a
missing change summary, other people's saves on the same object and the assignee's own earlier unshipped saves.
`POST /runs/{id}/abandon` ends a run waiting for review, replacing the `hold` decision.

**Claims.** Claims are written as shared, so two tickets that both changed a version do not stop each other when claiming. The
second ticket meets the first ticket's claim in its evidence and goes to `review`.

**Ledger environment.** A ticket whose `target_env` is not a Deployment MCP environment, or is the source, is tracked against
`DEPLOY_TARGET_ENV`, because deploys record shipped versions under the environment they went to. If `list_environments`
cannot be read, the ticket's own value is used.

**Corrections to earlier sections**
- 3.3: `getRecordType` omits `relationships` for a past `version`. Relationships are compared only when both versions
  report them; otherwise the summary says they were not compared. Before this, every relationship looked newly added.
- Legacy name inference (step 3): a candidate whose type the ticket names (for example "recordtype") is not superseded by a
  more specific name of another type.

**Open issues** (read from the code, not all exercised)
- A shipped object that is later deleted, or removed from the application, becomes a review item on every run until the ledger
  is cleaned.
- A never-published process model can be `auto` and claimed, but its draft does not export.
- `event_id` is read but not used to de-duplicate a retried Ready webhook, so a retry builds a second package.
- A save made while the In Progress snapshot is being taken is recorded as already there and can be missed.
- Name matching is sensitive to generic words in an application whose objects share them.

---

## 4. Persistence: the ledger

SQLite (`state/picker.db`, standard library `sqlite3`; `PICKER_DB_PATH` overrides). Implemented in `picker_ledger.py` (Phase 2). `state/` is git-ignored. Timestamps are stored as UTC ISO-8601. `PRAGMA user_version` holds the schema version (1), and opening an up-to-date ledger writes nothing.

| Table | Columns | Purpose |
| --- | --- | --- |
| `app_baseline` | `app_uuid, env, baseline_at, set_by, set_at` | Everything saved at or before this time counts as already on the target |
| `shipped` | `id, app_uuid, env, object_uuid, version_token, version_saved_on, shipped_at, ticket_id, run_id, evidence (export/manual), marked_by, note` | What reached each environment, and the evidence for it |
| `claims` | `id, app_uuid, object_uuid, version_token, ticket_id, run_id, state (claimed/shipped/released)` | Who owns which pending versions |
| `inflight` | `id, ticket_id, app_uuid, assignee, appian_user, developers, started_at, ready_at, status (in_progress/ready/superseded)` | Window start, previous Ready for Test, and overlap detection |
| `inflight_snapshot` | `ticket_id, app_uuid, taken_at, object_uuid, last_modified_on` | Per-ticket `{uuid: lastModifiedOn}` at In Progress |
| `deploy_reads` | `run_id, phase (pre_export/post_export), object_uuid, version_token, saved_by, saved_on` | The drift check record |
| `cdt_snapshot` | `app_uuid, env, type_reference, version_id, fields_json` | CDT field state at ship time (CDTs have no history) |
| `ref_graph` | `app_uuid, src_uuid, dst_uuid, source (dependents/parse), object_version` | Cached graph, invalidated per object when its version changes |

**`inflight_snapshot`.** Written once per In Progress event: one row for every object `listObjects(appUuid)` returns, which is the object's `lastModifiedOn` at that moment. A rework (a second In Progress event) adds a new set of rows with a later `taken_at`. Older sets are kept for audit, and the newest set is the one used. At Ready for Test, objects whose `lastModifiedOn` moved since the snapshot, or that are new since it, are the ticket's changed set (3.2). Process model drafts do not move `lastModifiedOn`, so a draft never enters the changed set. That matches what ships.

**Columns added in Phase 2, beyond the v2.0 table list:**
- `app_baseline.set_by`, `set_at`: who or what recorded the baseline (`config` when seeded from `PICKER_BASELINE_ISO`, `manual` otherwise) and when. A baseline already in the ledger is never overwritten by config.
- `shipped.id`: row key. Several rows per object are allowed, and the newest by `shipped_at` (then `id`) wins.
- `shipped.version_saved_on`: the `savedOn` of the shipped version. This is the exact cutoff for the `savedOn` fallback when the shipped token has been deleted from history. Without it, the fallback uses `shipped_at` and says so (`cutoff_source`).
- `shipped.evidence`, `marked_by`, `note`: as in v2.1 (export or manual attestation).
- `claims.id`: row key.
- `inflight.id`: row key, and the order of events.
- `inflight.developers`: JSON list of `{jira, appian}` for every developer on the ticket. `appian` is null when unmapped.
- `inflight.ready_at`: when the ticket reached Ready for Test. Gives the developer's previous Ready for Test, which is the second choice of window start.
- `inflight.status` values: `in_progress` (open), `ready`, and `superseded` (an earlier In Progress row replaced by rework).

**What Phase 2 reads and writes.**
- Written: `app_baseline` (seeded from config, if absent), `inflight` (In Progress event, and the ready marker on a real run in shadow mode), `inflight_snapshot`.
- Read: `app_baseline`, `shipped`, `inflight`, `inflight_snapshot`.
- Dry runs open the ledger with SQLite `mode=ro` and write nothing. A missing ledger is not created by a dry run.
- `shipped` is only read in Phase 2. Rows come from tests, and later from the deploy phases and `POST /ledger/mark-shipped`.

**Claims are written only from Phase 5.** Until then the `claims` table stays empty. `attribute_changes` takes claims as an input, `{object_uuid: [{token, ticket_id}]}`, and the orchestrator passes none. So `claimed_by_other` and signal (b) are covered only by fixture tests until Phase 5 writes real claims. `deploy_reads`, `cdt_snapshot` and `ref_graph` are created but unused until their phases (5, 5 and 4).

**Lifecycle**
1. **Packaging approved:** create claims for every included object's pending versions (the claimed token is the newest pending token at packaging).
2. **Deploy drift check:**
   1. **Before export**, read `listObjectVersions` (or the CDT `versionId`) for every package object and store it as `deploy_reads.pre_export`.
   2. If any object has a version newer than its claim, set `deploy_state=needs_attention` and stop. List each new version with `savedBy` and `savedOn`.
   3. **After export**, read again (`post_export`). If post differs from pre, the object changed during export and the exported state is uncertain, so set `needs_attention`.
   4. `DeployRequest.accept_drift=true` overrides both checks. The override and the actor are recorded.
3. **Deploy succeeds:** write `shipped` rows with `evidence=export` from the **exported state** (the pre-export read, confirmed equal to post-export), then flip the claims to `shipped`.
4. **Deploy fails or the ticket is abandoned:** claims remain until released (`POST /tickets/{id}/release`).
5. **Rework:** the ticket's own unshipped claims stay its own. New saves are added. The package name becomes `"{ticket_id} Auto Package r2"` (or the next free number).
6. **Concurrency:** serialize picking per application with a lock.
7. **Ledger drift is accepted.**
   - Manual Designer deploys leave the ledger **over-pending**. That is acceptable: it causes extra picks, and the import skips unchanged objects.
   - The pipeline never marks an object shipped without evidence.
   - `POST /ledger/mark-shipped` records a human attestation: `{app_uuid, env, objects: [{uuid, version_token}], marked_by, note}`. Each token must exist in the source history. The row is stored with `evidence=manual`.

**Bootstrapping.** `PICKER_BASELINE_ISO` per application means "everything saved before this is on the target". Set it conservatively.

**Reconciliation (Phase 5) is package-level only.** It uses the inspection that the deploy flow already runs; no extra exports or inspections:
- `objectsExpected.skipped == total` means the package is already on the target. This is offered to the user as a mark-shipped suggestion and never applied automatically.
- Missing-precedent errors feed the existing auto-fix.
- Deployment results give `imported` and `skipped` counts.

---

## 5. Additive contract changes

- **Webhook query parameter:** `dry_run` (Phase 1).
- **Webhook `JiraMetadata`, all optional:** `developers: list[str]`, `assignee: str`, `work_started_at: ISO time`, `review_policy`. Update `mock_jira_app.py` to send the assignee and to fire the In Progress event.
- **New event:** status In Progress records `inflight` plus a snapshot and returns 200.
- **`RunReport`, all optional:** `dry_run` (Phase 1), `attribution_mode`, `proposal`, `conflicts`, `excluded`, `review_items`, `drift`, and state `needs_review`. The board must render unknown states safely.
- **`SelectedObject`:** add optional `signals`, `change_summary` and `tier`.
- **`DeployRequest`:** add optional `accept_drift: bool = False`.
- **New endpoints:** `POST /runs/{id}/review`, `POST /tickets/{id}/release`, `GET /ledger?app=...` (read-only), `POST /ledger/mark-shipped`.

---

## 6. Config

New settings:

| Setting | Purpose |
| --- | --- |
| `PICKER_BASELINE_ISO` | Per-app baseline |
| `JIRA_TO_APPIAN_USERS` | Jira user to exact-case Appian username |
| `JIRA_USER_ID_FORMAT` | `account_id`, `email` or `display_name` |
| `PICKER_SYSTEM_ACCOUNTS` | Shared or service accounts whose saves cannot be attributed |
| `WORK_WINDOW_BUFFER_MINUTES` | Window buffer |
| `TEXT_MATCH_THRESHOLD`, `TEXT_MATCH_STRONG_THRESHOLD` | Matcher cut-offs |
| `SHARED_OBJECT_POLICY` | `hold` by default |
| `TEST_OBJECT_DENYLIST` | Test and scratch object patterns |
| `PICKER_SYNONYMS_FILE` | Synonym and glossary file |
| `LLM_MATCHER_ENABLED` | `false` by default |
| `PENDING_DISCOVERY_PAGE_SIZE` | 50, the server cap |
| `INVENTORY_PAGE_SIZE` | 100 |
| `PICKER_TMP_DIR` | Diff scratch directory |
| `DEVMCP_CONTRACT_CHECK` | Opt-in for the live contract check |

Keep `EXPANSION_DEPTH`, `MAX_PACKAGE_OBJECTS` and `FAIL_ON_VALIDATION_ERRORS`.

---

## 7. Other constraints to handle (each needs an explicit behavior)

| Constraint | Behavior |
| --- | --- |
| **Database changes** (CDT or data store schema) | `review`: "may need DB scripts". Do not auto-generate scripts |
| **Environment-specific constants** | `review` for changed constants; note a possible import customization file |
| **Deleted objects** | A package cannot delete. Report a ledger object that is gone from the inventory in `review` |
| **Renamed objects and record fields** | **Not breaking**: references are UUID-bound and re-rendered. Rule or interface input renames **are** breaking (3.3) |
| **CDT field rename or removal** | Breaking until verified |
| **Process model drafts** | Never ship unless the model was never published. A draft newer than the published version gives a warning that it won't ship |
| **Deleted versions** | A shipped token may vanish from history. Fall back to `savedOn` and log `token_fallback` |
| **Security changes** | They ship with the object, but create **no version**, so they are invisible to pending detection. A known blind spot, documented in the run report notes |
| **Story depends on another story's new object** | A required precedent claimed by another ticket is a conflict |
| **Developer works two stories at once** | `user_and_window`: window overlap via `inflight`, goes to review with both tickets listed. `window_only`: signal (a) |
| **Several developers on one story** | `developers` list, union of their windows |
| **Shared, system or process-run saves** | `PICKER_SYSTEM_ACCOUNTS`, cannot be attributed, goes to `review` |
| **Plug-in smart services in process models** | `required_but_not_packageable`, goes to `review` (the target needs the plug-in) |
| **Web API and integration output shape** | `review` |
| **Objects in another application** | Never picked. Reported as `required_but_not_packageable` |
| **Groups and folders** | Never auto-picked. `review` when required |
| **Test and scratch objects** | Denylist, excluded with a reason |
| **Manual Designer deploys** | The ledger becomes over-pending, which is accepted. Fix it with `POST /ledger/mark-shipped` |
| **Hotfix on target** | Out of scope. Objects changed directly on the target are not visible here |
| **Rate and throughput** | Sequential calls, per-run caching, graph cached by object version. About 0.3 s per call |
| **Dev MCP version** | Pinned at 26.6.110 until the contract check passes on a newer version |

---

## 8. Testing and evaluation

### 8.1 Unit tests (no live MCP)
- A scripted hub (the `StubHub` pattern) records every call and fails on any unexpected tool.
- Fixtures are the real Project Tracker shapes captured in the spikes, plus scripted version histories.
- **Multi-user scenarios are fixture-only**, because the live test environment has a single account.
- Cover: inventory paging and CDT keys, the dry-run guard, pending discovery, both attribution modes, snapshot diff, diff and change summary, the `is_breaking` rules, text matching with synonyms, precedent closure, conditional dependents, each conflict row in 3.7, tier rules, the review gate, the drift check, mark-shipped and the ledger lifecycle.

### 8.2 Scenario suite (golden tests)

Each scenario is ticket text, a scripted history and the expected `auto`, `review` and `excluded` sets. Scenarios marked (F) are fixture-only, because they need several users.

1. Additive field on Project, user-perspective text only
2. Breaking removal of a field used by two interfaces, and separately a field *rename* (expected: not breaking)
3. New interface plus the new constant it uses, with the constant not mentioned in the ticket
4. (F) Two tickets editing the same interface, in a clean case and a conflict case
5. Developer changed an object the ticket doesn't explain
6. Ticket names an object that hasn't changed since the last ship
7. (F) Developer works on two stories the same day
8. Rework loop (a second Ready for Test for the same ticket)
9. Required precedent claimed by an unreleased ticket
10. Unmapped developer, which switches to `window_only`
11. Test object changed by the developer
12. `window_only`, clean, with a strong text match: expected `auto`
13. `window_only` with an overlapping in-flight ticket: (a) goes to review
14. `window_only` with a pending version that predates the window: (c) goes to review
15. Save by a system account: goes to review
16. Drift at deploy (a save after packaging): `needs_attention`, then cleared by `accept_drift`
17. Process model draft newer than its published version: warning, and the draft is not shipped

### 8.3 Replay harness against real history
- Add an `as_of` mode that runs the picker as it would have run at a past time, using real version history (read-only).
- **The gold set is hand-built packages for real stories only.** The existing auto-created packages (`* Auto Package`) are not ground truth and are excluded.
- Report per story: precision, recall, false-`auto` count and review count.
- Ask the team for 10 to 20 past stories with the ticket text, developer, dates and the manual package name.

### 8.4 Live tests
- Use the `sandox` application only, and run with `dry_run=true` first.
- The live environment has a single account, so live tests can only exercise `window_only`.
- No exports or inspections without explicit approval. Keep Project Tracker clean.

### 8.5 Acceptance targets (agree with the team)
- False-`auto` rate: 0 on the scenario suite, and 0 on at least 90 percent of replayed stories.
- Recall of required precedents: 100 percent appear in `auto` or `review`.
- Review rate: tracked, and reduced over time.

### 8.6 Dev MCP contract check (opt-in, read-only)
- Turn the spike probes into `scripts/devmcp_contract_check.py` plus a pytest wrapper marked `live`.
- The wrapper is **skipped** unless `DEVMCP_CONTRACT_CHECK=1` and the Dev MCP connects.
- It calls only `get*` and `list*` tools, against `sandox` and read-only Project Tracker objects. It asserts the shapes the picker depends on:
  - `listObjects` fields, the date-only filter, the page cap of 50, and case-sensitive `lastModifiedBy`;
  - `listObjectVersions` fields, draft entries and token formats;
  - getters with `version`, the empty-body/no-file behavior, and the record type keys;
  - the reference text formats;
  - `getObjectDependents` rows;
  - the CDT `typeReference` shape;
  - the type list tools' `{items, total, limit, offset}`.
- Run it before and after any plugin upgrade.

---

## 9. Phases (each ends with all tests green and the existing 47 tests still passing)

**Phase 1: Foundation**
- Dry-run mode (`?dry_run=true`) with a read-only guard (only `get*`, `list*` and `validate*` Dev MCP tools) and `RunReport.dry_run`
- Fix inventory truncation: page truncated buckets via the type-specific list tools, in **both** `_load_inventory` functions, and fail loudly in packaging when the inventory is incomplete
- Key CDTs by `typeReference` and skip `?list` twins, in **both** loaders
  - CDTs match by identifier only: in seeds, in expansion and in the deploy auto-fix.
  - They are excluded from name and prose matching unless a seed pins `type: DATA_TYPE` (`NAME_MATCH_EXCLUDED_TYPES`). CDT names often mirror record types, and adding a CDT to a package by qualified name is unverified (section 10).
- Unit-test scaffolding and real-shape fixtures, plus tests for today's inference, resolution and expansion
- *Done when:* a dry run returns the current picks with no package created and no mutating tool called; the truncation and CDT tests pass; the 47 existing tests pass.

**Phase 2: Change evidence (implemented, shadow mode)**
- The contract-check script (8.6) comes first, since everything after relies on response shapes
- Ledger DB with baseline, `discover_pending` (date-only scan, drafts, CDT path, token fallback)
- `attribute_changes` with both modes; In Progress event with snapshot; `JIRA_TO_APPIAN_USERS` and `JIRA_USER_ID_FORMAT`; `PICKER_SYSTEM_ACCOUNTS`; mock board updates
- *Done when:* scripted histories for both modes give the expected pending set and classification, including signals (a), (b) and (c).

As built:
- **Shadow mode.** `PICKER_V2_EVIDENCE` (default off) runs discovery and attribution after expansion. The results go to the `evidence_shadow` step and to `run.evidence`. Picks never change, and a failure is a warning, never a failed run. Tests compare picks with the flag on and off.
- **Modules.** `picker_ledger.py` (section 4) and `picker_evidence.py`.
- **Plain-text errors.** On 26.6.110 the Dev MCP returns some failures as plain text, not through the MCP error flag. Examples: a rejected `lastModifiedFrom`, and `No version history available for ...`. The shared `appian_mcp_client.require_dict` raises `McpUnexpectedResponseError` (a `McpToolError`) for any non-object answer. Every evidence call and the contract check go through it.
- **No version history.** When `listObjectVersions` refuses an object, discovery falls back to `lastModifiedOn` (`source: no_history`). Each fallback is listed in `history_fallbacks` and becomes a `no_version_history` warning.
- **Draft-only process models.** A process model whose only change is an unpublished draft never moves `lastModifiedOn`, so the scan cannot see it. After discovery, every process model in the inventory that discovery did not already read gets one `listObjectVersions` call (first page, sequential, cached per run). A draft newer than the newest published version gives the "will NOT ship" warning.
  - **Added cost:** up to one call per process model in the application, at about 0.3 s each (spike 10). `pending.draft_checks` reports the count.
  - Project Tracker has 4 process models, 2 of them already read by discovery, so this adds 2 calls.
  - An application with 200 process models adds up to about 60 s per run. If that becomes a problem, cache by `lastModifiedOn` across runs in `ref_graph`-style storage, in Phase 4.
- **Contract check.** `scripts/devmcp_contract_check.py` is opt-in and read-only. It also checks that each type's `listApplicationObjects` total equals the count the inventory loader loads.

**Phase 3: Change summaries and intent matching**
- Diff engine per type (3.3 rules), `is_breaking` as defined in 3.3, deterministic matcher with synonyms and the strong threshold
- *Done when:* scenarios 1, 2 and 12 pass.

As built (shadow mode only, Phase 3 of v2.1):
- **Where it runs.** Inside the `evidence_shadow` step, after attribution and comparison, behind `PICKER_V2_EVIDENCE`. Real picks never change: tests compare the selected objects, and the package contents of a real run, with the flag on and off. The results go to `step.data["change_summaries"]` and `step.data["intent"]`, plus compact `summaries` and `intent` lists in `run.evidence`. A failure in this stage records `change_summaries_error` and keeps the rest of the evidence.
- **Modules.** `picker_diff.py` (diff engine and `ChangeSummary`), `picker_intent.py` (matcher), `picker_synonyms.yaml` (starter synonyms).
- **Versions compared.** New side: the newest version attributed `mine` to the ticket, else the newest non-draft pending version (`ledger_token`). Old side: `PendingObject.previous_token`, the newest published version before the pending ones (new optional field). No earlier version means the object is new. A process model that was never published has only a draft, so its current definition is read, it counts as new, and the summary says the draft is what would ship.
- **Getters and the `version` argument.** Verified live and read-only on 26.6.110: `getConstant` and `getIntegration` accept `version` (PT_rev v1; S_Get_Interfaces v1 and v2). `getWebApi` accepts `version` in its tool schema, but the test site has no web API, so it is **not exercised live**. Past versions of a web API return `isPublic: null`, so that key is ignored in diffs. `getIntegration` returns a static `schema` key, which is ignored too. `getSite` and `getDataStore` also take `version`, but they are out of scope and get "details unavailable".
- **Expression files.** Written under a per-run temp dir (`PICKER_TMP_DIR`, system temp when unset), one fresh file name per call, deleted before and after the call, and the whole dir is removed in `finally`. A response with no `expressionFilePath` is an empty body. A response that names a file that was not written is an error (an `unavailable` summary), never an empty body.
- **Per type.**
  - Interface, expression rule, web API: string literals (added and removed text), referenced identifiers, input signature (added, removed, retyped).
  - Record type: fields by uuid (added, removed, renamed, type changed, label changed), relationships, list columns, source, security rules and metadata. A version change with none of these is labelled "non-field record type change (views, actions, filters or security)" and goes to review. Metadata-only changes (name, description, plural name) count as explained and are not labelled "non-field".
  - Process model: variables and nodes by uuid (type, name, input expressions). Plug-in nodes are listed and any change to one goes to review.
  - Constant: type, multiplicity, value (a value change goes to review: it may differ per environment). Integration and web API: flattened configuration diff, inputs, and review for output handling changes.
  - Custom data type: no history, so "changed, details unavailable" with `lastModifiedAt`.
  - Any other type, or an object with no version history: "details unavailable".
- **Referenced identifiers.** Extracted with string literals and comments blanked: `recordType!` and its fields and relationships by UUID, `cons!`, `rule!` and `type!` by name, resolved against the inventory (a name that matches more than one object is `ambiguous`, never guessed). Extraction only: the reference graph is Phase 4.
- **`is_breaking`.** v2.1 decision 5: removed or retyped inputs and parameters, removed fields and relationships, field type changes, removed nodes, a new required process parameter and a changed constant type are breaking. Renames of fields and of objects are not. **Unknown is breaking**: an unreadable object, a custom data type and any "details unavailable" summary are `is_breaking: true` until verified.
- **`ChangeSummary` extras.** Beyond the spec fields it also carries `status` (`ok` or `unavailable`), `breaking_reasons`, `review_reasons` and `details` (the raw delta, and a `vocabulary` list the matcher uses).
- **Matcher.** Per candidate: `text_score`, `matched_terms`, `evidence_strings`, plus `matched`, `strong`, `has_change_evidence`, `named_in_ticket` and `pending`.
  - Normalisation: lower case, camelCase and underscore split, singularize, a stopword and generic-verb list, a 4-character prefix stem, then synonym groups. Phrases ("drop down") are rewritten first, keeping case.
  - Weights: change-summary terms 3.0, record type field names and labels (and process model node names) 1.5, object name 1.0, description 0.75, and +3.0 when the ticket names the object outright. `text_score = 1 - exp(-raw / 3)`. A name shared by most objects (the app prefix) and words that only say the object's kind ("interface", "rule") are not name evidence.
  - Thresholds: `TEXT_MATCH_THRESHOLD` 0.5 and `TEXT_MATCH_STRONG_THRESHOLD` 0.7. `strong` also needs a change-term match, so a well-named but unchanged object is never strong. These numbers are **untuned**; tuning is Phase 6.
  - Objects that are not pending are scored on name and description only, and listed (at most 15) only when named in the ticket or above the threshold. That is how scenario 6 shows up.
- **Scenarios.** Tests cover 1 (additive field, user-perspective text), 5 (unexplained change) and 6 (named but unchanged). From scenario 2 only the diff half is covered: a removal is breaking and a rename is not. "Used by two interfaces" needs the Phase 4 graph. Scenario 12 needs the Phase 5 tiers.
- **Live test.** `tests/test_live_diff.py` is opt-in (`DEVMCP_CONTRACT_CHECK=1`), refuses any tool except four getters, and diffs saved versions that cannot change: PT_Dashboard v1 to v2, Project v5 to v6, PT_testtt 4.0 against its draft, S_Get_Interfaces v1 to v2. All 5 passed against the live Dev MCP. The contract check also covers `getIntegration` and `getWebApi` now.
- **Cost.** One getter call per pending version (up to 8 per object; more are summarised as one combined change), plus one for the version before them, sequential and cached, for at most `PICKER_SUMMARY_MAX_OBJECTS` (25) objects. Objects over the cap are listed under `skipped`.
- **Related fixes made alongside (not Phase 3).**
  - `poll_deployment_status` and `poll_inspection_status`: an answer that is not a JSON object with a recognised status raises `PollResponseError` (`deployment_poll_unreadable`) and the run ends `needs_attention`, never success. An explicit inspection error object stays the readable `api_error` stop.
  - `list_environments`: plain text, a non-object or an empty answer raises a clear "Deployment MCP returned an unusable environment list" error instead of "unknown target_env". `/environments` reports `available: false` with the detail, and `check_target_env` is skipped with the reason.
  - `expand_dependencies` step data is now always a list of the objects added. Failures go to the new optional `StepReport.issues`. No production code reads this shape (the mock board only renders status and detail, and deploy auto-fix reads `report.selected`).

As built, matcher and summary fixes made after the first live review (still Phase 3, shadow mode):
- **Prefix and noise filtering applies to changed terms too.** The app prefix (any stem in at least 30 percent of object names), the object-kind words ("interface", "rule"...) and grammar words are no evidence, wherever they appear.
- **Text values never match by synonym.** `ChangeSummary` now has `added_literals` and `removed_literals`: the string-literal values among the added and removed terms (displayed text, constant and property values). They match a ticket on exact whole words, or as a whole phrase. Synonyms apply to names, descriptions, field and node names, changed terms and context terms.
- **Quoted text match.** When a whole added or removed text appears in the ticket (compared as lower-case alphanumeric words, nothing dropped, so "v3" works), that is +4.0 and the evidence string starts `quoted text match:`.
- **Context terms.** For each changed literal, the enclosing `a!` component and the parameter it sits in (`a!textField(label: ...)` gives "text field" and "label"; `gridField`, `buttonWidget`, `value`, `placeholder`, `instructions` work the same). Structural components (`a!localVariables`, `a!forEach`...) and parameters (`id`, `style`...) are left out. They are stored as `context_terms`, weigh 1.0, allow synonyms, and score a little but are **not** change evidence on their own. For process models the context is the changed node's name.
- **`eligible` and `eligible_reason` on every candidate.** Eligible means: pending, a text score at or above the threshold, and a match on a change made in this work. A not-pending object is never strong and never eligible, and stays listed as "not pending: named but unchanged".
- **Name coverage.** A name is scored by the share of its distinctive words the ticket contains. The app prefix, bare digits and kind words are not distinctive, but verbs are ("create" counts in "PT Create Project"). `named_in_ticket` needs all of them (+3.0). A partial name earns only its share of 1.0 and says "1 of 2 distinctive words ... a partial name". A name with nothing distinctive ("PT_interface1") counts only when all of it is in the ticket.
- **Attribution-aware summaries.** For an object whose pending versions are classified, each version is diffed against the one before it and the steps are merged into a `mine` summary and a `foreign` summary (`SummaryRun.summaries` and `.foreign`, `scope` on each). The matcher reads the mine summary; evidence is labelled `[changed in this work]` or `[foreign change]`, and foreign evidence counts half and never makes an object eligible or strong. An object that is new to the target is described whole, from its newest version. With no attribution (none, all `unknown`, or more than 8 pending versions) all pending versions are combined with `scope: "all"`, the evidence says `[pending change, attribution unavailable]`, and `details["attribution"]` says why.
- **Synonyms.** A starter group `label, caption, heading, title` was added.

**Phase 4: Graph, precedents, conditional dependents**
- Sequential, version-cached graph (dependents primary, string-safe parse cross-check), precedent closure, conditional dependents
- *Done when:* scenarios 2 and 3 pass.

As built (shadow mode only, Phase 4 of v2.1; `picker_graph.py`):
- **Where it runs.** After the intent matcher, inside the `evidence_shadow` step, behind `PICKER_V2_EVIDENCE`. The plan is in `step.data["v2_plan"]` and compact in `run.evidence["v2"]`. It never changes `selected` or the package. A failure records `v2_plan_error` and keeps the rest of the evidence. Tests compare picks, and the contents of a real run's package, with the flag on and off.
- **Candidates.** The base set is today's seeds (named or inferred objects) plus every candidate the matcher marks `eligible`.
- **Graph.** `getObjectDependents` once per PENDING object (cached by object and version, sequential, never gathered); Y is a precedent of X when X is in Y's dependents. Cross-check: identifiers parsed from the FULL current definition of each base candidate, string literals and comments skipped (`recordType!` and fields by UUID, `cons!`, `rule!` and `type!` by name, resolved against the inventory; a record type's relationships point at other record types). Every disagreement is in `graph.disagreements`. Dependents are the primary source: a reference only the parse finds is logged and not added. If the dependents of Y cannot be read, the parsed reference is used for Y, and the failure is in `dependents_lookup_failures`. Nothing outside the inventory is ever added.
- **Required precedents.** Every pending precedent of a base object, repeated to a fixed point (cycles end), ignoring expansion depth. Tagged `origin: dependent`, `reason: "required by <X>"`, with `required_by` listing every object that needs it. The cap is checked before anything else is added: if base plus required exceed `max_objects`, the plan raises `PrecedentCapExceeded` (code `precedent_cap_exceeded`, with the needed count and the required objects). In shadow mode that cannot fail the run, so it is recorded as `v2_plan_error`, the step becomes a warning and its detail says `V2 PLAN ERROR precedent_cap_exceeded`. When v2 drives picks, the same error must fail the run.
- **Special cases.** `required_but_not_packageable`: a group, folder or other non-package type, a record type outside this application, and every plug-in smart service node of a candidate process model. `review_items`: a custom data type precedent or dependent (adding a CDT by `typeReference` is unverified). `conflict_candidates`: a precedent that is pending but has no save of this ticket's (foreign, claimed or system); one with both mine and foreign saves is included and flagged. With no attribution a precedent is included and says "(attribution unavailable)".
- **Conditional dependents (3.6).** For each picked X (base and required), its dependents D, in this application and a package type: included when D is pending and this ticket's change, or X's change is breaking and D is pending (a not-this-ticket's D is a conflict candidate instead); a breaking X with a D that is not pending is a `review_item` (`breaking_change_dependent_unchanged`); anything else is excluded with a reason ("dependent unchanged, additive change"). Unknown-is-breaking objects (a CDT, a site, a data store) therefore give review items, never inclusions. Dependents are one level deep, and what an included dependent itself needs is then added as required precedents. A dependent that would pass `max_objects` is excluded ("over max_objects=N") and `capped` is set.
- **Comparison.** `comparison` lists what today's expansion picks and v2 does not (with why v2 leaves it out), what v2 adds (with why), and what both pick.
- **Cost.** One `getObjectDependents` per pending object (at most 40), one per picked object that is not pending, and one getter read per base candidate (cached with the summaries). All sequential.
- **Scenarios.** 2 (a removed field used by two interfaces is breaking and gives review items for the interface that did not change; a rename is not breaking and its unchanged dependents are excluded), 3 (a new interface and the new constant it uses, never named in the ticket) and 9 (a required precedent that is foreign or claimed) are tests, with the cap, cycles, a CDT precedent, a plug-in node and a string-literal `cons!`. `tests/test_live_graph.py` is the opt-in read-only live test.

**Phase 5: Conflicts, tiers, review gate, claims, drift**
- Conflict detection (both modes), tier rules, `needs_review`, review endpoint, claims and shipped lifecycle, release endpoint
- Deploy drift check (pre/post export reads, `accept_drift`), `POST /ledger/mark-shipped`, package-level reconciliation suggestions
- *Done when:* scenarios 4 to 17 pass; a conflicting object blocks until a decision is made; drift blocks until accepted.

Phase 5 is split. **5a** (this section) is the decision logic and a dry-run proposal. **5b** is claims, the review gate and endpoint, the shipped lifecycle and the deploy drift check, and is what lets v2 run for real.

As built, Phase 5a (`picker_tiers.py`; mode switch and wiring in `appian_webhook_server.py`):
- **`PICKER_MODE`.** `off` (default, legacy picking untouched), `shadow` (legacy picks plus the v2 evidence; `PICKER_V2_EVIDENCE=true` is an alias when `PICKER_MODE` is unset, and an explicit `PICKER_MODE` wins), `v2` (v2 decides the picks). A typo in `PICKER_MODE` stops the server at start-up. **v2 was dry-run only in 5a** (a real run was refused with `v2_requires_dry_run`; 5b removed that refusal and the error). In `off` mode the report JSON is byte-for-byte what it was: the new optional fields (`SelectedObject.tier`, `.signals`, `.change_summary`, `RunReport.proposal`) are left out of the serialised output unless set, and a test compares an `off` run with a default one.
- **v2 flow.** read ticket, resolve application, seeds (or text inference, which may find nothing: v2 continues on the evidence), expansion (kept so the comparison with today stays honest), the evidence stage (strict), then `decide_tiers`, and it stops. No validate, no package step, no target check. `selected` is the `auto` objects (origin, reason and confidence from the signals); `seeds` are the objects that carry a seed signal; the full result is `report.proposal` and the `decide_tiers` step data.
- **Strict evidence.** Unlike shadow mode, a v2 run fails if its evidence fails: required precedents that do not fit `max_objects` fail with `package_too_large` (422, with the needed count and the required objects), anything else unreadable with `evidence_unavailable` (502). A guard violation is never softened.
- **`detect_conflicts` (3.7).** Each conflict has `id`, `object`, `kind`, `severity` (`conflict` or `warn`), `mode`, `reason`, `versions` (token, who, when, class, and who it belongs to: this ticket, a user, "claimed by T"), `claimed_by`, `other_tickets`, `signals` and `foreign_change` (the compact change summary of the part that is not this ticket's). Kinds: `claimed_by_other_ticket` (both modes, from `Ledger.claims_for`, which reads rows in state `claimed`; the table is empty until 5b, so it is fixture-tested); `foreign_user`, `outside_window_same_developer`, `saved_after_other_developer` and `other_ticket_developer` (warn) in `user_and_window`; `predates_window`, `after_window` (added after 5b), `window_overlap` (warn) and `later_save_by_another_user` in `window_only`; and `foreign_precedent` from the graph stage. System-account saves are not conflicts: they cannot be attributed, so they are a review reason.
- **`decide_tiers` (3.8).** The universe is the base set (seeds and eligible matches), required precedents, included dependents, and every pending object with at least one save of this ticket's (so an unexplained change is listed), plus the graph's review items, conflict candidates and not-packageable items, text matches that are not pending, excluded dependents and objects deleted since they shipped. Each entry: `tier`, one-line `reason` (and `reasons`), `signals` as `{source, value, weight}` (seed, text, pending, attribution, change, conflict, denylist, precedent_of_auto, weakest_requirer...), `origin`, `confidence`, compact `change_summary`, `conflicts`, `warnings`.
  - **auto**: pending, every pending version mine, no conflict, nothing that needs a person, and corroborated: an explicit seed that is pending; a text match against this ticket's change (`window_only`: a strong match); or a required precedent of an auto object.
  - **review**: see the README for the list. The ones decided here: no summary (over `PICKER_SUMMARY_MAX_OBJECTS` or unreadable), a record type change with no field-level difference, custom data type, data store and site changes (CDT and data store note "may need DB scripts"), a changed constant ("may need an import customization file"; a new constant is fine), plug-in nodes, a draft-only process model (warning that the draft will NOT ship), anything a package cannot carry, and a deleted object (shipped before, gone from the inventory; read from `shipped` in the ledger). An **unmapped developer** is a review reason only when several people saved changes (otherwise `window_only` is the normal state of a single-account site). An explicit seed that is not pending is review ("you named X but it has no unshipped changes"); an object named only in the text that is not pending is excluded.
  - **excluded**: named in the text but not pending, a dependent unchanged on an additive change, and `TEST_OBJECT_DENYLIST` matches (default `*_test*,*testtt*,*scratch*`, case-insensitive on the name). A denylisted object that another object needs goes to review instead, so a person decides.
  - **Weakest tier.** A required precedent takes the weakest tier of every object that requires it (auto, then review, then excluded), to a fixed point down chains. It never auto-includes under a review object, and is excluded if only an excluded object needs it. An object that is picked in its own right is not demoted this way; a picked object that nothing explains is promoted to auto when an auto object requires it.
  - **Confidence.** `exact` for a pending, named seed with no reason for review; `high` for other auto objects; `medium` for a review object with a seed or text signal; `low` otherwise.
- **Not in 5a** (all built in 5b, below): the `needs_review` run state, the review endpoint, claim writes, the shipped lifecycle, the drift check, and the conflict decisions bundle, hold and override.
- **Tests.** Scenarios 4 (clean and conflict), 5, 6, 7 (user_and_window and window_only), 10 and 11; the multi-user `user_and_window` fixtures; every tier rule above; weakest-tier inheritance; the mode equivalences (off identical to default, shadow picks identical, alias equal to shadow); a v2 real run refused (workflow and webhook); `package_too_large` and `evidence_unavailable` failing a v2 run. `scripts/show_v2_proposal.py` prints a live v2 dry run (read-only).

As built, Phase 5b (`picker_ledger.py`, new `picker_deploy.py`, `appian_webhook_server.py`, `mock_jira_app.py`):
- **Real runs.** `v2_requires_dry_run` is gone. In `PICKER_MODE=v2` a real run is: read ticket, resolve app, seeds, expansion, strict evidence, `decide_tiers`, `review_gate`, then `_v2_ship` (validate, a pre-create claim-conflict check, create package, add objects, write claims, check target env). A dry run is unchanged and stops after the tiers. Off and shadow modes are unchanged (legacy takes no lock and writes no claims).
- **Review gate.** No `review` items and no conflicts: straight through. Otherwise the run ends with state `needs_review` (HTTP 200, `finished_at` set, `proposal` on the report, `selected` showing what would go in). Conflicts on objects the proposal excludes (denylist) do not count: they are not going in. New states `needs_review` and `held`; the mock board shows both (`RunResult.state`, `proposal_counts`).
- **`POST /runs/{id}/review`** (`ReviewRequest`, `plan_review`). Rules: only `needs_review` (else 409); `include` must be in the application inventory; `exclude` must be a proposal candidate; include and exclude must not overlap; decisions only for conflict objects; every conflict object needs a decision unless it is excluded (my reading: excluding the object settles the conflict; this was not in the spec); an invalid call is a 422 `review_rejected` and changes nothing. Approved objects are `origin=seed, tier=approved, confidence=high`, reason `approved by <reviewer>` (+ `; it has no unshipped changes`, + ` (override)` or ` (bundle)`). `hold` ends the run `held`, no claims. After valid decisions it continues to `_v2_ship`. Detached by default (202), `?sync=true` waits. The run's inventory, bundle and payload are kept in `_resume` and, since the follow-up below, also saved to the ledger so a restart no longer loses a waiting run.
- **Claims.** Written by `Ledger.write_claims` in one transaction after createPackage and every addPackageObjects succeeded (a body reporting a failure, or `success: false`, is a failure; nothing is written and the package is left as it is). Normal: this ticket's `mine` versions. `bundle`: every pending version, `carries` listing the other tickets and `user:<name>`. `override`: mine only, with a logged warning. A draft-only process model claims token `NULL`. An object with no unshipped changes claims nothing. The ticket's own earlier unshipped claim is renewed, not duplicated, and is not a conflict. Another ticket's claim on the same version raises `claim_conflict` (409) before the package is created and again at the write.
- **Rework.** If the package name is taken, v2 uses `<name> r2`, `r3`... (`listPackages` paged, case-insensitive, plus a retry if create reports a duplicate). Older packages are untouched. Legacy still fails on a taken name.
- **Per-application lock.** `app_lock(app_uuid)`, an asyncio lock per event loop and application, around evidence, tiers, the gate, validate, create and the claim writes of a v2 real run. It does not span processes.
- **Ledger schema 2.** `shipped.object_name/object_type` and `claims.object_name/object_type/claimed_at/shipped_at/carries`, added by ALTER on open (a read-only open of an old file works and does not upgrade it). New methods: `record_shipped(name, type)`, `ship` (shipped rows plus claim flips, one transaction; an export ships an object whole, so it flips every unshipped claim on a version up to the shipped one, whoever holds it), `write_claims`, `claim_conflicts`, `claims_of_ticket`, `all_claims`, `release_ticket`.
- **Deploy.** `DeploymentWorkflow.run(report, env, inspect_first, accept_drift)`. Steps `drift_check` (before the export), `post_export_read` (after export and inspection, before deploy), `record_shipped`. Objects come from `getPackage` on the source (types normalised, CDTs read with `getCustomDataType`, everything else `listObjectVersions`; the newest non-draft version counts). A ticket with claims is strict: a newer version stops the deploy (`needs_attention`, `drift_detected`; no export call is made) naming object, new versions, who and when; an unreadable object or package also stops it (`drift_unverifiable`). `accept_drift` lets named objects through (the newer token is what gets recorded). A run without claims is lenient (any failure is a warning, the stubs without `getPackage` still work). Shipped rows are written only after a verified success, from the pre-export read when the post-export read is identical; an object whose token changed (or could not be read) gets no row and stays pending, with a warning. A failure writing the ledger never fails a deploy that succeeded. Failed and `needs_attention` deploys write nothing and keep their claims.
- **Endpoints.** `POST /ledger/mark-shipped`, `POST /tickets/{id}/release` (optional `app`), `GET /ledger?app=&env=` (read-only: dry-run guard on, read-only ledger, no file created). `env` is required on `GET /ledger` and `mark-shipped` because shipped is per environment.
- **Known quirk (fixed in the follow-up below).** A version saved after the work window closed was labelled `predates_window`; it is now `after_window`.
- **Not verified live** (no live writes were made): the real `getPackage` and `listPackages` response shapes, how a CDT is identified inside a package, real drift behaviour across an export, and the bundle and override flows (fixture-tested only).
- **Tests** (stubs only): real v2 runs end to end, claims lifecycle (none on failure or partial add, release, rework), every review decision and rejection, the gate, drift (block, accept, post-export mismatch), shipped written only after verified success, mark-shipped, release, `GET /ledger` read-only, ledger unit tests (migration, atomic write, conflict, ship, release), the lock with two parallel requests, legacy unchanged, dry runs writing nothing.

As built, follow-up to 5b (two small fixes made before Phase 6):
- **`after_window` conflict kind.** In `window_only`, an unclaimed pending version saved after the work window ended (later than `ended_at` plus the buffer) now carries the signal `after_window` and the reason "saved after this ticket's work window ended"; `detect_conflicts` raises a conflict of kind `after_window` (severity `conflict`, so the object goes to `review`). `predates_window` is unchanged and still means saved before the window began. Tests: attribution (both signals), conflicts (both kinds and the review tier).
- **Waiting runs survive a restart.** Ledger schema 3 adds a `runs` table (`run_id`, `ticket_id`, `state`, `saved_at`, `report_json`, `context_json`). `persist_run(report)` saves a real run's report whenever it ends or stops (the gate, a hold, the end of a run or a reviewed run, a deploy); a dry run saves nothing, and neither do `off` and `shadow` modes (their ledger writes stay exactly as before). For a `needs_review` run it also saves the context needed to continue: the ticket payload, the application inventory and a slim evidence bundle (each object's pending tokens and whether it was never published, and each version's attribution class: all that claiming needs). `load_persisted_runs()` runs at start-up (lifespan): it restores the newest 200 runs into the run store, gives a `needs_review` run its context back so `POST /runs/{id}/review` works, and marks a run that was `running` as `failed` with `interrupted_by_restart`. A held or finished run keeps only its report (its context is dropped). It never creates the ledger file, skips a row it cannot read, and a failure to save never fails a run. Tests: `tests/test_persisted_runs.py` (simulated restart: drop the run store and ledger handles, reload, review with override, bundle and hold).

As built, Phase 6 (`picker_replay.py`, `scripts/replay.py`, `stories/`):
- **Stories.** `stories/<TICKET>.yaml` with `ticket_id`, `application`, `text`, `developers` (Appian usernames, no Jira lookup), `work_start`, `work_end`, `baseline`, `manual_package`, optional `notes` and `gold_overrides` (`add` and `remove` lists of `{uuid, reason}`; a reason is required). Every problem in a file is reported at once. A `* Auto Package` is refused as gold. `stories/README.md` explains the fields; `stories/example.yaml` is fictional and skipped unless `--include-example`.
- **as_of mode.** `AsOfHub` wraps the Dev MCP for one story. `listObjectVersions` hides every version (and draft) saved after `work_end`, with paging cut from the filtered list; `listObjects` shows each object as of `work_end` (its last modification is taken from its newest visible version, and an object with no version yet is hidden), so pending, attribution and the diffs only see tokens at or before `work_end`. The orchestrator runs as a v2 DRY RUN (`PackagingWorkflow.run(dry_run=True)`) with the story's baseline, developers and window handed in directly. Known limits, listed in every report: `getObjectDependents` reflects today's application; the inventory is today's; a custom data type changed after `work_end` is read as it is now (noted); a type with no history uses today's `lastModifiedOn`.
- **Gold.** `listPackages` finds the package by exact name (none or several is an error), `getPackage` lists its objects (the same `package_objects` reader the deploy drift check uses), compared by uuid after the story's overrides.
- **Metrics.** Per story: fully automatic (auto equals gold), correct with review (auto is a subset of gold and gold is a subset of auto plus review; a fully automatic story also counts), silent over-pick, silent miss, false review. Aggregate: precision and recall of auto (summed over stories), recall of auto plus review, fully automatic rate, correct with review rate, silent over-picks and misses, review rate (review over auto plus review) and the share of stories with no silent over-pick. A story that cannot be replayed is listed as an error and left out of the rates. Every silent over-pick lists its tier entry (reason, all reasons, signals, confidence); every silent miss says why (excluded with its reason, not pending as of `work_end`, or pending but unconnected, with attribution counts and its text score).
- **Reports.** `replay-out/replay-report.json` and `.md` (git-ignored): settings, warnings (fewer than 10 stories, stories that failed), limitations, tuning set and holdout aggregates, a per-story table, the over-picks and misses, false reviews, as-of notes and the sweep table.
- **Tuning.** `--sweep` runs the tuning stories once per `(TEXT_MATCH_THRESHOLD, TEXT_MATCH_STRONG_THRESHOLD)` pair (strong never below the threshold; defaults 0.4,0.5,0.6 by 0.6,0.7,0.8; the thresholds reach the matcher through the environment variables it already reads, restored afterwards). `--holdout ids` are never in a sweep and are reported separately at the chosen setting; an id that matches no story is an error. Fewer than 10 stories prints and records a warning.
- **Caches and safety.** One in-memory `getObjectDependents` cache per replay, and other pure reads are cached per story so a sweep does not repeat them (reads that write an expression file are not). `--cache FILE` keeps the dependents answers as a JSON file marked as derived, replay-only data (a `.db` or `.sqlite` path is refused). Only `get*`, `list*` and `validate*` tools pass `AsOfHub` (anything else raises before reaching the MCP); the ledger path is a temporary one that is never created, and a replay that finds a ledger file or a ledger write fails the story.
- **Tests** (`tests/test_replay.py`, stubs only): as_of filtering of versions, drafts, paging, listings and CDTs; the read-only guard; the caches; each outcome category on a small fixture story; the aggregate numbers; gold overrides; story file validation; the holdout; the sweep (tuning stories only, once per setting); an end-to-end story through the real orchestrator as a dry run; and a report written from fixtures.

**Phase 6: Replay harness and tuning**
- `as_of` mode against hand-built gold packages, comparison report, threshold and synonym tuning
- *Done when:* the acceptance targets (8.5) are met.

**Phase 7 (optional): Model-assisted matching**
- Closed-candidate JSON matcher with deterministic validation
- *Done when:* replay metrics improve without increasing false-`auto`.

---

## 10. Spikes: done

Results are in `spike-findings.md`. Still unverified, with a safe way to check each:

| Item | How to verify |
| --- | --- |
| Whether a security-only change moves `listObjects.lastModifiedOn` | A sandox security change, with approval |
| `rule!` reference text in a live object | A sandox rule calling another rule, with approval |
| `listApplicationObjects.customDataTypes` item shape with a real app CDT | A sandox CDT, with approval |
| Whether `addPackageObjects` and `validateDesignObject` accept a CDT `typeReference` as `uuid` | Needs a package, with approval |
| Whether deployment logs list per-object imported or skipped lines | Read-only `get_deployment_log` on a past deployment UUID |
| `listObjects` with `appUuid` for DATA_STORE, SITE, WEB_API, DOCUMENT, PORTAL, DECISION | When such objects exist |
| Token behavior after a version is deleted | Needs a deletion, with approval |

---

## 11. Out of scope for now
- Auto-generating DB scripts or import customization files
- Automatic merging or splitting of an object between stories
- Deleting objects on the target
- Reading the target environment's design objects
- Per-object target reconciliation (inspection gives counts only)
- Exports or inspections outside the human-triggered deploy flow
- Upgrading the Dev MCP plugin (until the contract check exists and passes)

---

## Changelog

**v2.2 (2026-12-11)**
- **3.10 (new):** the independent-ticket final flow as built (`PICKER_INDEPENDENT_TICKETS`): own window only, a mapped assignee always selects `user_and_window`, new tier table, conflicts become flags, shared claims, ledger environment resolution, `abandon` instead of `hold`.
- **3.3 and 3.4 corrections:** relationships are not compared across past record type versions; a type named by the ticket protects a candidate from being superseded; a text match is enough for `auto` when the saves are the assignee's.
- **Open issues** recorded in 3.10.

**v2.1 (2026-11-25)**
- **Facts:** added single-account reality, export-time capture, process model draft semantics, plugin pin and no exports or inspections (0.6–0.10). New principles 7–9 (2.7–2.9).
- **3.1:** date-only scan with in-code UTC filtering and ±1 s tolerance; drafts excluded from pending; numeric tokens with `savedOn` fallback; CDT path via `versionId`; security blind spot.
- **3.2:** replaced with two attribution modes (`user_and_window`, `window_only`), snapshot-diff changed set, signals (a), (b) and (c), `PICKER_SYSTEM_ACCOUNTS`, `JIRA_USER_ID_FORMAT`, exact-case usernames.
- **3.3:** record type views, actions and user filters marked non-diffable; diff engine rules; new `is_breaking` definition (renames of fields and objects are not breaking; input changes and CDT field changes are breaking; web API and integration output shape goes to review).
- **3.5:** inverted dependents are primary; parse is a string-literal-safe cross-check; plug-in nodes are not packageable; sequential and version-cached.
- **3.7 and 3.8:** conflict rows and tier rules per mode; draft warning; review triggers widened.
- **3.9:** the dry-run read-only guard; Phase 1 dry run stops before `create_package`.
- **4:** new tables `inflight_snapshot`, `deploy_reads`, `cdt_snapshot`; `shipped.evidence`; deploy drift check with pre/post export reads and `accept_drift`; accepted ledger drift and `POST /ledger/mark-shipped`; reconciliation is package-level only.
- **5 and 6:** new optional fields and endpoints; new config keys.
- **7:** constraints updated (renames, drafts, deleted versions, security, system accounts, plug-ins, manual deploys, plugin pin).
- **8:** multi-user scenarios fixture-only; new scenarios 12–17; replay gold set is hand-built packages only; contract check (8.6).
- **9:** Phase 1 scope made explicit; contract check moved to the start of Phase 2; drift and mark-shipped moved to Phase 5.
- **10 and 11:** spikes marked done, with the remaining unverified items; scope additions.
