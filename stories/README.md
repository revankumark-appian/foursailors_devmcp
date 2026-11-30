# Replay stories

A story is a real ticket whose package a person built **by hand**. `scripts/replay.py` runs the v2 picker
as it would have run when the work ended, and compares what it proposes with that hand-built package (the
"gold set"). One YAML file per story: `stories/<TICKET>.yaml`. `example.yaml` is fictional and is skipped
unless you pass `--include-example`.

| Field | Required | Meaning |
| --- | --- | --- |
| `ticket_id` | yes | The ticket key. Unique across stories. Used in the report and by `--holdout`. |
| `application` | yes | The Appian application name, as `listApplications` shows it. |
| `text` | yes | What the ticket said: the summary and the developer's comment, as the picker would have read it. |
| `developers` | no | Appian **usernames** of the people who worked on it (exact case). An empty list means "unknown": the picker then works from the work window alone. No Jira lookup is made. |
| `work_start` | yes | When work began (ISO 8601, for example `2026-11-24T11:00:00Z`). |
| `work_end` | yes | When the ticket went to Ready for Test. The replay ignores every version saved after this time. Must be after `work_start`. |
| `baseline` | yes | The last time source and target matched. Pending versions are counted from here. Must not be later than `work_start`. |
| `manual_package` | yes | The exact name of the hand-built package in the application. An `* Auto Package` is refused: the orchestrator made it, so it is not ground truth. |
| `notes` | no | Free text for you. Copied into the report. |
| `gold_overrides` | no | Corrections to the gold set, each with a **reason**: `add` (objects that belonged in the package but are missing) and `remove` (objects in the package that do not belong to this ticket). Each entry is `{uuid, reason}`. |

```yaml
gold_overrides:
  add:
    - uuid: 6d27af6a-2c96-4142-8e88-b3ef0427a699
      reason: The developer forgot it; the package failed on the target until it was added.
  remove:
    - uuid: 0002f0c2-4bc7-8000-f9e7-7f0000014e7a
      reason: A test process model that was packaged by accident.
```

## How a story is scored

Compared by object uuid, per story: **auto** is what the picker would have packaged on its own, **review**
what it would have asked a person about, **excluded** what it left out, **gold** the manual package.

- fully automatic: auto equals gold
- correct with review: auto is a subset of gold, and gold is a subset of auto plus review (a fully automatic story is also correct with review)
- silent over-pick: an auto object that is not in gold
- silent miss: a gold object in neither auto nor review
- false review: a review object that is not in gold

## Running

```powershell
uv run python scripts/replay.py                       # all stories, report in replay-out/
uv run python scripts/replay.py --holdout APP-3 APP-9 # keep these out of any sweep, report them separately
uv run python scripts/replay.py --sweep               # table per TEXT_MATCH_THRESHOLD / TEXT_MATCH_STRONG_THRESHOLD
```

Use at least 10 stories before trusting a number, and keep a few aside as a holdout: tune on the rest, then
look at the holdout to see whether the setting holds. The replay is read-only. It never writes the ledger
or a claim, and it never creates, exports, inspects or deploys anything.

Limitation: `getObjectDependents` reflects today's application, not the past.
