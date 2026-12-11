# FourSailors — Appian packaging pipeline

A Jira-webhook-driven Appian deployment pipeline over MCP. When a ticket moves to
**In Progress** the orchestrator records the start time and a snapshot of the
application's objects. When it moves to **Ready for Test** the orchestrator works
out what belongs in the deployment package from Appian's **version history**: the
objects the assignee saved after In Progress, checked against the ticket's wording
(names and synonyms). Objects it is sure about go in automatically, the rest go to a
person to review, and it builds the package over MCP. The ticket does not have to
list objects. Deployment to a target environment is a separate, on-demand step.

The main pieces:

| File | What it does |
| --- | --- |
| `appian_webhook_server.py` | The **orchestrator**. A FastAPI service that receives the Jira webhook, validates it, runs the packaging workflow, builds the package over MCP, and — on demand — deploys it to a target environment with an inspect-first auto-fix loop. |
| `picker_*.py`, `picker_synonyms.yaml` | The **object picker** the orchestrator uses in `PICKER_MODE=v2`: evidence (`picker_evidence`), change summaries (`picker_diff`), text matching (`picker_intent`), required objects (`picker_graph`), tiers (`picker_tiers`), deploy checks (`picker_deploy`), the SQLite ledger (`picker_ledger`) and the replay harness (`picker_replay`). |
| `console_config.py`, `console_views.py` | Support for the Appian **Release Console** (user mapping, environments and slim run views). See [Console configuration](#console-configuration). |
| `appian_mcp_client.py` | The **MCP client** the orchestrator uses. Discovers the MCP servers from `mcp.json`, keeps long-lived stdio sessions, and serializes calls. Imported by the orchestrator. |
| `mock_jira_app.py` | A **mock Jira board** (web UI). Create a ticket, drag it into *Ready for Test*, and it fires the same webhook a real Jira would. |

## How it fits together

```
 mock_jira_app.py            appian_webhook_server.py         appian_mcp_client.py
 (board UI, :8500)  --HTTP-->  (orchestrator, :8000)  --MCP-->  (Appian MCP servers)
   drag a card to                 POST /webhook/jira              dev + deployment
   In Progress, then              picks, reviews, packages
   "Ready for Test"
```

**With `PICKER_MODE=v2`** (and `PICKER_INDEPENDENT_TICKETS=true`, the final flow) the packaging run is:

1. **read_ticket** — summary, comments, assignee, and any objects named
2. **resolve_application** — load the app's object inventory; only objects in it can be packaged
3. **infer_objects_from_text** — candidates by name. An empty result is not an error in v2
4. **expand_dependencies** — walk `getObjectDependents` to add objects that reference the candidates
5. **evidence** (`evidence_shadow`) — find unshipped versions, attribute them to the assignee inside the ticket's window, summarize what changed, match the ticket text, find required precedents
6. **decide_tiers** — each object becomes auto, review or excluded, with reasons and flags (see [Independent tickets](#independent-tickets-the-final-flow))
7. **review_gate** — stops as `needs_review` when something needs a person; the board's **Review objects** continues it
8. **validate_objects** — `validateDesignObject` on the chosen set
9. **create_package** — `createPackage` (named from the ticket id) + `addPackageObjects`
10. **write_claims** — record which ticket owns which versions, after the package fully succeeded
11. **check_target_env** — confirm the target environment on the Deployment MCP

**With `PICKER_MODE` unset (`off`)** the original 7-step workflow runs: read the ticket, resolve the application,
resolve the seed objects, expand dependencies, validate, create the package and check the target environment.

Packaging stops there. **Deployment is a separate, on-demand step** (see below).

## Deployment

Once a run has packaged successfully, you can **promote its package** from a
source Appian environment to a target environment, over the Appian **Deployment
MCP**. On the board, a packaged card shows a **target dropdown** and a **Deploy**
button; it can also be driven directly with `POST /runs/{run_id}/deploy`.

The deploy workflow, in order:

1. **export_package** — export the run's package from the source environment, then poll to completion
2. **download_exported_package** — download the exported `.zip` locally
3. **inspect_package** — inspect the package on the **target** and poll the inspection. On a clean inspection it deploys; on errors it runs the auto-fix loop below instead of deploying
4. **deploy_package** — import the package into the target, poll to completion, and capture the deployment log

### Inspect-driven auto-fix

If the target inspection reports **missing objects** (precedents the target does
not yet have), the orchestrator does not just fail. It parses the missing-object
references out of the inspection result, resolves them against the **source
application's** object inventory, and — for the ones that map to a real source
object not already in the package — adds them with `addPackageObjects`, then
re-exports and re-inspects. This repeats up to `DEPLOY_MAX_FIX_ITERATIONS` times.

It never invents objects: a reported problem that cannot be mapped to a real
source object is **surfaced verbatim** rather than guessed at. When errors remain
unresolved, the run ends in `deploy_state="needs_attention"` with the package
built but **deliberately not deployed**, and the inspection problems shown on the
card.

### Appian environment setup (both environments)

The Deployment MCP talks to the Appian **Deployment REST API**, which must be
enabled per environment by an administrator (Admin Console → **DevOps →
Infrastructure → External Deployments**):

- On the **source**: enable **Outgoing** external deployments.
- On the **target**: enable **Incoming** external deployments.
- On each: create a **Web API key** (Authentication → Web API Authentication) tied
  to a service account, and set that same account as **Authenticate As** /
  **Deploy As**. **The deploy account must be a System Administrator** on the
  target, and the API key in `mcp.json` must belong to that account. A target with
  incoming disabled, or a deploy account that is not a system administrator,
  rejects imports with a generic `APNX-1-4552-004` ("request cannot be processed").

Configure the two environments in the Deployment MCP's `mcp.json` block with
`APPIAN_<ENV>_DOMAIN` / `APPIAN_<ENV>_API_KEY` pairs; the `<ENV>` labels (lowercased)
become the environment names used by `DEPLOY_SOURCE_ENV` / `DEPLOY_TARGET_ENV`.

## Change evidence (shadow mode)

Object picking v2 (see `docs/object-picking/object-picking-v2-plan.md`) uses
*change evidence*: which objects have saved versions that have not shipped yet,
and who made each change. Phase 2 computes this **in shadow mode only**: with
`PICKER_V2_EVIDENCE=true`, every packaging run adds an `evidence_shadow` step
and a `run.evidence` summary, and **the picked objects never change**. The
point is to compare the evidence with today's picks on real history before v2
is allowed to influence a package.

- **Pending:** objects saved after the baseline (`PICKER_BASELINE_ISO`, or the
  ledger) or after their last shipped version. Process model drafts never count,
  because drafts never ship; a draft newer than the published version gives a
  "will NOT ship" warning. Custom data types are compared by `versionId`.
- **Attribution:** each pending version is `mine`, `foreign`, `claimed_by_other`,
  `system` (a shared account) or `unknown`. The mode is chosen per run:
  `user_and_window` when the ticket's developer is mapped in
  `JIRA_TO_APPIAN_USERS` and the app shows more than one person saving, and
  `window_only` otherwise (the single-account test site, unmapped developers).
- **Work window:** moving a card to *In Progress* records the start and a
  snapshot of every object's `lastModifiedOn`. At *Ready for Test*, objects that
  moved since the snapshot are the ticket's changes; without a snapshot, a clock
  window is the fallback.
- **The ledger** is SQLite at `state/picker.db`. Dry runs open it read-only and
  write nothing. Nothing in Phase 2 writes claims or marks anything shipped.

Phase 3 adds two more things to the same shadow step, still without changing picks:

- **Change summaries** (`picker_diff.py`): for each pending object it reads the
  version just before the pending ones and the version that is the ticket's, and
  records what changed (`added_terms`, `removed_terms`, `referenced_identifiers`,
  `is_new`, `is_breaking`, `version_range`, `summary_text`). Interfaces and rules
  are diffed by expression text and inputs, record types by field uuid,
  relationships, list columns and source, process models by variables and nodes,
  constants and integrations by configuration. A custom data type has no history,
  so it reads "changed, details unavailable". Unknown counts as breaking.
- **Intent matching** (`picker_intent.py`): scores the ticket text against each
  candidate using the change summary (weighted most), field names, object name and
  description, with the synonyms in `picker_synonyms.yaml` (edit that file to add
  your team's words). Each candidate gets a `text_score`, the `matched_terms` and
  `evidence_strings` that explain it, and an `eligible` flag with a reason. Rules
  that keep it honest: the app prefix and words like "interface" are never evidence;
  text a developer typed into a screen matches only on whole words or as a whole
  quoted phrase (never by synonym); the component and parameter that hold the text
  ("text field", "label") count a little; a name is scored by how much of it the
  ticket contains, so "Project" does not name "PT Create Project"; and an object that
  did not change is shown as "named but unchanged" and is never eligible.
- **Attribution-aware summaries:** when the app shows who saved what, the changes
  made in this ticket's work and everyone else's are summarised apart. Only this
  ticket's changes can make an object eligible; the others are labelled
  `[foreign change]`. Without attribution all pending versions are used, and the
  evidence says so.
- **Reference graph, required precedents and conditional dependents**
  (`picker_graph.py`, Phase 4): for each pending object it reads
  `getObjectDependents` once to learn what uses it, and cross-checks that against the
  identifiers in each candidate's full definition. It then records what v2 *would*
  add: pending objects a picked object needs (a new interface's new constant, to a
  fixed point), and dependents of a picked object only when they changed in this
  work, or the change is breaking. Groups, folders, plug-in smart services, custom
  data types and other people's changes go to review lists instead. It also records
  how that differs from today's expansion. Nothing is applied.

All of it lands in the `evidence_shadow` step data (`change_summaries`, `intent`,
`v2_plan`) and in `run.evidence` (`summaries`, `intent`, `v2`). A dry run shows them
too. If the required precedents would not fit in `max_objects`, the plan says so with
`v2_plan_error: precedent_cap_exceeded` (a warning here; a failed run once v2 drives
picks), and never drops one silently.

To see the summaries and the matcher on real objects (read-only, prints a report):

```powershell
uv run python scripts/show_change_summaries.py --ticket "Your ticket text"
```

Every evidence call is read-only and sequential. A failure in the shadow step
is a warning and never fails the run.

### Picker mode: off, shadow, v2

`PICKER_MODE` chooses who decides the picks:

| Mode | What happens |
| --- | --- |
| `off` (default) | Legacy picking, exactly as before. Nothing above runs. |
| `shadow` | Today's picks, plus the evidence above recorded next to them. The same as `PICKER_V2_EVIDENCE=true`, which keeps working as an alias. An explicit `PICKER_MODE` wins over the alias. |
| `v2` | v2 decides the picks. A dry run stops after the tiers and shows the proposal. A real run goes tiers, [review gate](#v2-real-runs-review-claims-and-the-ledger), validate, create package, claim. |

A `v2` dry run (`?dry_run=true`) stops after `decide_tiers` and answers with a `proposal`
on the run: `auto`, `review`, `excluded` and `conflicts`. Every entry has a one-line reason, its
signals (`{source, value, weight}`), its change summary and an origin and confidence
(`exact`, `high`, `medium`, `low`) worked out from those signals. The picks (`selected`) are the `auto`
objects, with `tier`, `signals` and `change_summary` added (those three fields, and `proposal`, are
absent from the JSON in the other modes, so legacy output is unchanged).

- **Conflicts.** An export ships an object whole, so an object whose pending versions are not all
  this ticket's is a conflict, with who saved what and when, which ticket claimed it, the other
  part's change summary and a severity (`conflict` or `warn`). With user identity (`user_and_window`):
  saves by other users, by this developer outside the work window, a save of mine after another
  developer's, or another in-flight ticket's developer saving it in that ticket's window. Without
  it (`window_only`): another in-flight ticket's window overlapping on the object, versions that
  predate the window and nobody claimed (`predates_window`), versions saved after the window ended and
  nobody claimed (`after_window`, "saved after this ticket's work window ended"), and a later save by a different user. Versions claimed by
  another ticket are a conflict in both (a v2 real run writes those claims, see below).
- **Auto** needs: pending, every pending version this ticket's, no conflict, nothing that needs a
  person, and corroboration: an object the ticket names that is pending, or a text match against the
  change made in this work (in `window_only` it must be a strong match), or being a required precedent
  of an auto object.
- **Review** is everything that needs a person: a change nothing in the ticket explains, text-only or
  weak evidence, any conflict (even a warning), an unmapped developer while several people saved, no
  change summary, a non-field record type change, custom data type, data store and site changes (data
  types and data stores may need DB scripts), changed constants (they may need an import customization
  file), plug-in smart services, a process model that was never published (its draft will NOT ship),
  something a package cannot carry, an object that shipped before and is no longer in the application,
  a custom data type precedent, and an object you named that has no unshipped changes.
- **Excluded**: named in the ticket text but not pending, a dependent unchanged on an additive
  change, and objects matching `TEST_OBJECT_DENYLIST`.
- **A precedent is as weak as the weakest object that needs it.** It never goes in as `auto` when what needs
  it is `review`, and it is excluded when only an excluded object needs it.
- **Failures are loud in v2.** If the required precedents do not fit in `max_objects` the run fails
  with `package_too_large` (422); if the evidence cannot be read it fails with `evidence_unavailable`
  (502). Shadow mode only warns.

### Independent tickets: the final flow

`PICKER_INDEPENDENT_TICKETS=true`, together with `PICKER_MODE=v2`, judges each ticket only on **its own work**, so
tickets do not depend on each other.

1. Moving a ticket to **In Progress** records the time and a snapshot of every object's last-modified time. That is the
   start of the ticket's window. The window runs to Ready for Test, plus `WORK_WINDOW_BUFFER_MINUTES` when no snapshot
   could be taken. A ticket that never went In Progress has no window (nothing is borrowed from the developer's
   previous ticket or the baseline), so its saves are left out with that reason.
2. At **Ready for Test** the candidates are the objects the **assignee** saved after that time. A mapped assignee always
   means saves are attributed by who made them. A missing or unmapped assignee falls back to `window_only`, which
   cannot tell who saved, so anyone's save inside the window counts and only a strong text match goes auto. Set the
   assignee.

| What happened | Tier |
| --- | --- |
| The assignee saved it after In Progress and the ticket names it, by name or by synonym (`picker_synonyms.yaml`) | **auto** |
| The assignee saved it after In Progress, but the ticket does not mention it | **review**, "does not mention it by name or synonym" |
| That save is already claimed by another ticket | **review**, naming the ticket |
| An auto object needs it (a required precedent) and the assignee also changed it | **auto** |
| Only someone else changed it, or the assignee only saved it before In Progress | **excluded**, with the reason and who saved it |

These never change the decision. They are shown as **flags** on the object: a test-like name
(`TEST_OBJECT_DENYLIST`), a type that may need DB scripts or an import customization file, an unpublished process model
draft, other people's saves on the same object, and the assignee's own earlier unshipped saves, which ship with the
object. An export ships an object whole, so check the flags before shipping.

Two tickets that both changed a version do not stop each other when they claim it: the second ticket sees the version as
already claimed and sends it to review. Dependents are judged as before: an unchanged dependent of an additive change is
left out, and a breaking change sends an unchanged dependent to review. Off and shadow modes are unchanged. The design notes, the corrections to the original plan and the open issues are in
`docs/object-picking/object-picking-v2-plan.md`, section 3.10.

### v2 real runs: review, claims and the ledger

With `PICKER_MODE=v2` a real run (no `dry_run`) goes: evidence, tiers, **review gate**, validate, create
package, **claims**. Off mode and shadow mode are unchanged.

- **Review gate.** If the proposal has no `review` items and no conflicts, the run goes straight on.
  Otherwise it stops with state `needs_review`: nothing is validated, packaged or claimed, and the
  proposal is on the run. A conflict on an object the proposal excludes (the denylist) does not block,
  because that object is not going in. `needs_review` and `held` are new run states; anything that
  lists runs should tolerate them.
- **`POST /runs/{run_id}/review`** continues a `needs_review` run (any other state is a 409). A waiting run is saved with its context in the ledger, so it survives an orchestrator restart (a held or finished run keeps only its report). Body:
  `{"reviewer": "alice", "include": [uuid], "exclude": [uuid], "conflict_decisions": {uuid: "bundle"|"hold"|"override"}}`.
  `include` must be an object in the application's inventory (never invented) and goes in as a seed with
  the reason `approved by <reviewer>`, plus a note when it has no unshipped changes. `exclude` must be a
  candidate of the proposal. Every conflict needs a decision (an excluded conflict object needs none),
  otherwise the call is a 422 `review_rejected` and the run stays as it was. `hold` ends the run as
  `held` with no claims and the ticket unclaimed. `override` ships the object and claims only this
  ticket's versions (logged as a warning). `bundle` ships it and claims ALL its pending versions, and
  records the other tickets and users it carries. After valid decisions the run validates and creates the
  package. Add `?sync=true` to wait for the result; otherwise it answers 202 and runs in the background.
- **Claims.** Only after the package is created and every object is added (`addPackageObjects` can
  report a partial success; that counts as a failure) are claims written, in one SQLite transaction: one
  row per pending version of each object in the package, with ticket, run, name and type. A failed run
  writes none and leaves nothing half done. Dry runs never write claims. A claim held by another ticket
  on a version you would claim is a `claim_conflict` (409), checked before the package is made and again
  when claiming.
- **Rework.** The same ticket coming back keeps its own unshipped claims as its own (they are not
  conflicts). If the package name exists, the next free suffix is used (`... r2`, `... r3`); older
  packages are left alone. Off mode still fails on a taken name.
- **One run at a time per application.** An asyncio lock covers evidence, tiers, the gate and the
  claim writes, so two simultaneous webhooks cannot claim the same versions. It is per process.
- **Drift check on deploy.** Before the export, `POST /runs/{id}/deploy` reads the newest non-draft
  version of every object in the package (the list comes from `getPackage` on the source; custom data
  types use `getCustomDataType`) and compares it with what the ticket claimed. A newer version, or one
  that cannot be read, stops the deploy as `needs_attention` (`drift_detected` or `drift_unverifiable`)
  and names the object, the new versions, who saved them and when. Send `accept_drift: [uuid]` to ship
  them anyway. A run with no claims (off mode) has nothing to compare with: it only takes the read, and a
  failure of it is a warning.
- **Shipped records.** After a deploy that succeeded, one row per object is written
  (environment, uuid, token, time, ticket, run, name, type), from the pre-export read, but only when a
  second read after the export gives the same token. If it differs, that object gets no row and stays
  pending, with a warning. Claims flip to `shipped` in the same transaction. A failed deploy writes
  nothing and keeps the claims. Legacy (off mode) deploys write shipped rows too.
- **`POST /ledger/mark-shipped`** `{"app", "env", "objects": [uuid or name], "note", "marked_by"}`:
  record objects that were deployed by hand, at their current non-draft version read live (evidence
  `manual`). A name that is unknown or ambiguous is a 422; an unreadable object is a 502; nothing is
  written in either case.
- **`POST /tickets/{id}/release`** (optional `?app=`): releases the ticket's unshipped claims so another
  ticket can ship those versions. Shipped claims stay as the record.
- **`GET /ledger?app=...&env=...`**: pending, claimed and shipped, read-only (it writes nothing, in
  Appian or in the ledger, and creates no file). Shipped rows keep their names, so a deleted object still
  shows one.

### Replay harness: measuring the picker against real history

`scripts/replay.py` runs the v2 picker as it would have run when a past ticket's work ended, and compares its
proposal with the package a person built by hand. Read-only: it only calls `get*`, `list*` and `validate*`
tools, runs the orchestrator as a dry run with a ledger that is never created, and creates, claims, exports and
deploys nothing. A story is one YAML file in `stories/` (see `stories/README.md` for every field; `example.yaml`
is fictional). Versions saved after the story's `work_end` are ignored, pending is counted from the story's
baseline, and the story's developers and window are used directly (no Jira).

```powershell
uv run python scripts/replay.py                         # all stories; writes replay-out/replay-report.{json,md}
uv run python scripts/replay.py --holdout APP-3 APP-9   # set aside: never swept, reported separately
uv run python scripts/replay.py --sweep                 # a table per TEXT_MATCH_THRESHOLD / TEXT_MATCH_STRONG_THRESHOLD
uv run python scripts/replay.py --cache replay-out/dependents.json   # optional derived cache (never the ledger)
```

Per story: fully automatic (auto equals the manual package), correct with review, silent over-pick (an auto
object that is not in it), silent miss (in it, but neither auto nor review) and false review. The report adds
precision and recall of auto, the rates, and for every silent over-pick or miss the signals and reasons behind
it. Fewer than 10 stories triggers a warning. Known limitation: `getObjectDependents` reflects today's
application, not the past.

To see a proposal on real objects (read-only; it drives the orchestrator as a v2 dry run):

```powershell
uv run python scripts/show_v2_proposal.py
uv run python scripts/show_v2_proposal.py --ticket "Fixed PT_revc" --baseline 2026-11-24T00:00:00Z --work-started 2026-11-24T11:00:00Z
```

To check that the Dev MCP still answers in the shapes this relies on (run it
before and after a plugin upgrade; read-only):

```powershell
uv run python scripts/devmcp_contract_check.py
$env:DEVMCP_CONTRACT_CHECK = "1"; uv run pytest tests/test_contract_check.py   # same, as a test
```

## Prerequisites

- **Python 3.11+**
- **[uv](https://docs.astral.sh/uv/getting-started/installation/)** for running and dependency management
- Access to the **Appian MCP servers** (`appian-devmcp` and `appian-deployment`), configured in an `mcp.json`. The client reads the same `.kiro/settings/mcp.json` the IDE uses — credentials are **not** duplicated in this repo.

> On Windows, start the servers with `--loop asyncio` (see below). The default
> Proactor event loop cannot spawn the MCP child processes.

## Getting started

Clone, then install dependencies:

```powershell
git clone <this-repo-url>
cd foursailors-pipeline
uv sync
```

### 1. Start the orchestrator (leave this terminal open)

```powershell
uv run uvicorn appian_webhook_server:app --port 8000 --loop asyncio
```

Wait until it reports the MCP servers connected and:

```
Uvicorn running on http://127.0.0.1:8000
```

### 2. Start the mock Jira board (a second terminal)

```powershell
uv run --env-file .env uvicorn mock_jira_app:app --port 8500 --loop asyncio
```

`--env-file .env` hands the board `JIRA_WEBHOOK_TOKEN` (the board does not read `.env` itself). Without it, every call to an orchestrator that has a token set answers 401.

Then open **http://127.0.0.1:8500**.

### 3. Use it

1. On the board, create a ticket. Set the **Assignee** (it must be in `JIRA_TO_APPIAN_USERS`), and in **Comments** describe what you changed in plain English (for example, *"I changed the Project record type by adding a region field"*). You usually don't need to name objects — the orchestrator infers them. Start the card in **In Progress**, or drag it there, and wait a few seconds for the snapshot.
2. Make your changes in Appian as the assignee.
3. Drag the card into the **Ready for Test** column. That fires the webhook to the orchestrator, which runs the workflow and shows, on the card, exactly which objects it chose to package and why.
4. If anything needs a person the card says **Needs review**: open **Review objects** to see every object with its reason, include or remove them, and continue.
5. Deploy from the card, choosing the target environment.

The board polls the orchestrator's health, so the top-right pill tells you whether the orchestrator and its MCP servers are up before you start.

Card buttons, and the orchestrator call each one makes:

| Button | What it does |
| --- | --- |
| **Review objects** | Lists the proposal (needs your decision, going in automatically, left out), each with its reasons and flags. Submits include and exclude decisions to `POST /runs/{id}/review` |
| **Comment** / **Re-run** | Adds a comment to the ticket. Comments are read when the ticket is packaged, so Re-run to use them |
| **Deploy** | `POST /runs/{id}/deploy` to the chosen environment |
| **Deploy anyway** | Shown when a deploy is withheld because objects changed since packaging: lists them and redeploys with `accept_drift` set to the ones you tick |
| **Mark shipped** | `POST /ledger/mark-shipped`, for a package that was deployed outside this tool |
| **Release claims** | `POST /tickets/{id}/release`, frees the ticket's claimed versions |
| **Reconnect MCP** | `POST /mcp/connect`; shown in the header only when an MCP server is down |

## Configuration

All optional, set as environment variables before starting the orchestrator:

| Variable | Default | Meaning |
| --- | --- | --- |
| `TRIGGER_STATUS` | `ready for test` | The status that starts packaging |
| `EXPANSION_DEPTH` | `1` | Default dependency expansion depth |
| `MAX_PACKAGE_OBJECTS` | `40` | Safety cap on package size |
| `INVENTORY_PAGE_SIZE` | `100` | Page size used to load object types with more than 100 objects in the app |
| `PICKER_MODE` | unset (`off`) | `off`: legacy picking. `shadow`: legacy picks plus v2 evidence. `v2`: v2 decides the picks (real runs stop at a review gate when needed). See [Picker mode](#picker-mode-off-shadow-v2) |
| `PICKER_V2_EVIDENCE` | `false` | Alias for `PICKER_MODE=shadow` when `PICKER_MODE` is unset. See [Change evidence](#change-evidence-shadow-mode) |
| `PICKER_INDEPENDENT_TICKETS` | `false` | With `PICKER_MODE=v2`: judge each ticket only on its own In Progress window and the assignee's saves. See [Independent tickets](#independent-tickets-the-final-flow) |
| `TEST_OBJECT_DENYLIST` | `*_test*,*testtt*,*scratch*` | Comma-separated, case-insensitive name patterns; matching objects are excluded from a v2 proposal (with `PICKER_INDEPENDENT_TICKETS` they are only flagged). Set it empty to turn the list off |
| `PICKER_DB_PATH` | `state/picker.db` | The picker ledger (SQLite). `state/` is git-ignored |
| `PICKER_TMP_DIR` | system temp | Where the per-run temp directory for expression files is made (removed after each run) |
| `PICKER_SUMMARY_MAX_OBJECTS` | `25` | Most pending objects to summarise per run (about two read calls each); the rest are listed as skipped |
| `PICKER_SYNONYMS_FILE` | `picker_synonyms.yaml` | Synonym groups and phrases for the intent matcher |
| `TEXT_MATCH_THRESHOLD` | `0.5` | `text_score` at or above this counts as a match (shadow mode, untuned) |
| `TEXT_MATCH_STRONG_THRESHOLD` | `0.7` | `text_score` for a strong match, which also needs a match on a changed term |
| `PICKER_BASELINE_ISO` | unset | "Everything saved before this is on the target". One ISO time for all apps, or JSON `{"<app uuid or name>": "<ISO time>"}` |
| `JIRA_TO_APPIAN_USERS` | unset | JSON `{"<jira id>": "<Appian username>"}`. Usernames are exact-case |
| `JIRA_USER_ID_FORMAT` | `account_id` | What the Jira ids in the payload are: `account_id`, `email` (case-insensitive) or `display_name` |
| `PICKER_SYSTEM_ACCOUNTS` | unset | Comma-separated shared or service accounts whose saves cannot be attributed |
| `WORK_WINDOW_BUFFER_MINUTES` | `15` | Slack on both sides of a ticket's work window |
| `IN_PROGRESS_STATUS` | `in progress` | The Jira status that starts a ticket's work window (read by the board too) |
| `APPIAN_DEFAULT_APP_UUID` | Project Tracker | App used when a ticket names none |
| `PACKAGE_NAME_TEMPLATE` | `{ticket_id} Auto Package` | Also accepts `{summary}`, `{target_env}`, `{date}` |
| `FAIL_ON_VALIDATION_ERRORS` | `true` | Refuse to package objects with validation errors |
| `JIRA_WEBHOOK_TOKEN` | unset | Shared secret. Once set, **every** route (including `/healthz`, `/runs` and `/environments`) answers 401 unless the request sends it as `X-Webhook-Token` |
| `PUBLIC_MODE` | `false` | Set when the orchestrator is reachable from outside the machine (a tunnel): refuses to start without `JIRA_WEBHOOK_TOKEN` and turns off `/docs`, `/redoc` and `/openapi.json` |
| `DEV_MCP_SERVER` | `appian-devmcp` | Name of the dev MCP server in `mcp.json` |
| `DEPLOY_MCP_SERVER` | `appian-deployment` | Name of the deployment MCP server in `mcp.json` |
| `DEPLOY_SOURCE_ENV` | `source` | Deployment MCP environment to export **from** |
| `DEPLOY_TARGET_ENV` | `target` | Default deployment environment label (the board picks the actual target). A ticket whose `target_env` is not a deployment environment (or is the source) has its baseline and shipped history tracked against this one, because that is where deploys record what shipped |
| `DEPLOY_MAX_FIX_ITERATIONS` | `3` | Max auto-fix passes when inspection reports missing objects |
| `DEPLOY_POLL_INTERVAL` | `5` | Seconds between deployment/inspection status polls |
| `DEPLOY_POLL_TIMEOUT` | `600` | Seconds to wait for an export/inspect/deploy to finish |

> The `DEPLOY_SOURCE_ENV` / `DEPLOY_TARGET_ENV` labels must match the environment
> names the Deployment MCP exposes — i.e. the `<ENV>` in each `APPIAN_<ENV>_DOMAIN`
> in `mcp.json`, lowercased.

The mock board reads two of its own:

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCHESTRATOR_URL` | `http://127.0.0.1:8000` | Where the orchestrator is listening |
| `JIRA_WEBHOOK_TOKEN` | unset | Sent as `X-Webhook-Token` on every call to the orchestrator |
| `IN_PROGRESS_STATUS` | `in progress` | The column that fires the In Progress event (must match the orchestrator) |
| `DEPLOY_TARGET_ENV` | `target` | The default **Target env** of a new ticket (same variable as the orchestrator's) |

The board's ticket form has an optional **Assignee**, sent as `metadata.assignee`
in the format set by `JIRA_USER_ID_FORMAT`. Moving a card into *In Progress*
fires the In Progress event.

## Orchestrator endpoints

- `POST /webhook/jira` — the webhook. Status `In Progress` records the ticket's start and a snapshot of the app's objects (answers 200, packages nothing); `Ready for Test` packages; other statuses are ignored. Add `?sync=true` to run inline and get the terminal status code. Add `?dry_run=true` to pick and validate objects without creating a package: the run reports `dry_run: true`, the `create_package` step is `skipped` with the would-be package name and objects in its `data`, and only read-only Dev MCP tools (`get*`, `list*`, `validate*`) can be called. A dry run cannot be deployed.
- `GET /runs` and `GET /runs/{run_id}` — run history with per-step detail and object choices
- `POST /runs/{run_id}/deploy` — promote a finished run's package from the source to a target environment. Body: `{"target_env": "...", "inspect_first": true, "accept_drift": []}`. Add `?sync=true` to run inline. Checks for drift first and records what shipped (see [v2 real runs](#v2-real-runs-review-claims-and-the-ledger)).
- `POST /runs/{run_id}/review` — decide a `needs_review` run (v2). `POST /ledger/mark-shipped`, `POST /tickets/{id}/release` and `GET /ledger` — the shipped and claims ledger.
- `GET /environments` — the deployment environments the Deployment MCP is configured for (powers the board's target picker)
- `GET /healthz` — MCP connection status (includes a non-gating `deploymentServer` summary)
- `GET /mcp/tools?server=appian-devmcp` — what a server exposes
- `POST /mcp/connect` — retry MCP startup without restarting (a connected server is left alone)

Release Console routes (all need `X-Webhook-Token` like every other route):

- `GET /console/health` — `/healthz` that always answers 200 (Appian treats 503 as a failed call)
- `GET /console/runs?limit=&state=` and `GET /console/runs/{run_id}` — slim run list and detail for Appian: fixed keys, no `signals` or evidence, detail trimmed to under 30 KB (a 59 KB run report becomes about 5 KB)
- `POST /runs/{run_id}/abandon` `{reviewer, note?}` — a `needs_review` run ends `held`, nothing created or claimed
- `POST /ledger/baseline` `{app, env, baseline_at, set_by?}` — reset the baseline (ISO time with a zone)
- `GET /config`, `PUT /config/users`, `PUT` and `DELETE /config/environments/{name}`, `POST /config/apply` — see [Console configuration](#console-configuration)
- `POST /runs/{id}/deploy` also accepts `requested_by`, and `POST /tickets/{id}/release` accepts `?released_by=`; both are logged

## Console configuration

The orchestrator owns the Jira-to-Appian user mapping and the deployment environments, in
`state/console_config.json` (git-ignored). On the first start it is seeded from `JIRA_TO_APPIAN_USERS`,
`JIRA_USER_ID_FORMAT` and the `APPIAN_<ENV>_DOMAIN` / `_API_KEY` / `_API_VERSION` variables of the
Deployment MCP entry in `mcp.json`. **From then on the file wins** over those settings: edit it through the
routes below (or the console's Settings page), not in `.env` or `mcp.json`.

- `PUT /config/users` `{id_format?, users: [{jira_id, appian_user}]}` replaces the mapping; new runs use it at once.
- `PUT /config/environments/{name}` `{domain, api_key?, api_version?}` adds or edits one, then restarts **only** the
  Deployment MCP. Omit `api_key` (or send it empty) to keep the stored key. A pasted URL is reduced to its host.
- `DELETE /config/environments/{name}` removes one; the source (`DEPLOY_SOURCE_ENV`) and default target
  (`DEPLOY_TARGET_ENV`) cannot be deleted.
- `POST /config/apply` restarts the Deployment MCP with the stored environments.
- Changes that restart the Deployment MCP are refused (409) while a deploy is running. If the Deployment MCP does
  not start with the new settings, the previous file and process are put back and the call answers 502.
- **API keys are write-only.** No response contains them (`GET /config` shows `key_set` only), they are never
  logged, and validation errors on `/config` never echo the submitted values. They are stored in plain text in
  `state/console_config.json`, which is why that folder must stay private and out of git.

`CONSOLE_CONFIG_PATH` moves the file. Environments that use an OAuth token or the keychain instead of an API key
are not imported; they keep working from `mcp.json`, but the console cannot edit them.

## Tunnel

Appian Cloud has to reach the orchestrator on this laptop, so it goes through a public HTTPS tunnel. Before
opening one, set `JIRA_WEBHOOK_TOKEN` and `PUBLIC_MODE=true` in `.env` and start the orchestrator;
`scripts/start_tunnel.ps1` refuses to run unless `GET /healthz` answers 401 without the token.

```powershell
# ngrok (recommended; connects out on port 443; free static domain = the URL never changes)
#   one-time: sign up at ngrok.com, claim the free domain, then:  tools\ngrok.exe config add-authtoken <token>
.\scripts\start_tunnel.ps1 -Provider ngrok -Domain <name>.ngrok-free.app

# Cloudflare quick tunnel (no account; random URL on every start; needs outbound port 7844)
.\scripts\start_tunnel.ps1

# Cloudflare named tunnel (fixed hostname on your own domain)
$env:CLOUDFLARE_TUNNEL_TOKEN = '<token>'; .\scripts\start_tunnel.ps1 -Provider cloudflare-named -Domain console.example.com
```

The binaries go in `tools\` (git-ignored): `cloudflared.exe` from Cloudflare's GitHub releases, `ngrok.exe` from
ngrok.com. The public URL is written to `state\tunnel_url.txt`; it is the base URL of the `RC_Orchestrator`
connected system in Appian. Some networks block Cloudflare's port 7844 (the public URL then answers HTTP 530);
use ngrok there. Every provider terminates TLS at its edge and can see the `X-Webhook-Token` header: rotate the
token if you stop trusting one.

Check from outside: `curl https://<url>/healthz` must answer 401, and `/docs` 404 (off in `PUBLIC_MODE`). To check
the token path without typing it, start the board against the tunnel:
`$env:ORCHESTRATOR_URL = 'https://<url>'; uv run --env-file .env uvicorn mock_jira_app:app --port 8500 --loop asyncio`,
then open `http://127.0.0.1:8500/api/health`.

## Notes

- **Token on every route.** With `JIRA_WEBHOOK_TOKEN` set, every route needs `X-Webhook-Token` (compared in constant time; a missing and a wrong token get the same 401). Without it the orchestrator is open to any local caller and logs a warning; set `PUBLIC_MODE=true` before exposing it beyond localhost so it cannot start that way. The OpenAPI docs are the one unprotected path, which is why `PUBLIC_MODE` turns them off. Locally, use the **Authorize** button in `/docs` to send the header.
- **State is mostly in memory.** Tickets on the board are lost on restart. The orchestrator's run history is kept in memory too, except that real runs are also saved in the picker ledger: after a restart the newest 200 come back, and a run waiting for review (`needs_review`) can still be reviewed. A run that was in progress comes back `failed` (`interrupted_by_restart`). Only runs made with `PICKER_MODE=v2` are saved (off and shadow modes write to the ledger exactly as before), and dry runs are never saved.
- **Packaging and deployment are separate.** Each triggered run creates a real package in the source Appian application (use `?dry_run=true` to iterate on object picking without creating one). Deployment to a target environment is a **manual, on-demand** action (the Deploy button on the board, or `POST /runs/{run_id}/deploy`) — see [Deployment](#deployment).

## Known limits

- **Only objects in the application inventory can be picked.** Types the inventory does not list (for example groups and
  folders) and objects never added to the application are never packaged, even when the assignee changed them.
- **Record type relationships are not compared.** The Dev MCP does not return them for a past version, so a
  relationship-only change shows no summary. Fields, list columns and security are still compared.
- **A save made while the In Progress snapshot is being taken can be missed.** It is recorded as already there.
- **Pending means "newer than the last shipped version".** For an object that has shipped, the baseline no longer
  applies, so a version identical to what shipped creates nothing to package.
- **One hop.** Packages are exported from `DEPLOY_SOURCE_ENV` and shipped history is tracked per target; a second hop
  (test to production) is not tracked.
- **Name matching is generic-word sensitive.** A ticket that says "project" can match any object with "project" in its
  name that the assignee changed. Use the flags and the review panel.
- **A mapped assignee is required for per-user attribution.** A missing or mistyped assignee runs in `window_only`
  mode, where anyone's save inside the window counts.
