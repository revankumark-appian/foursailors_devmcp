"""Replay harness (object picking v2.1, Phase 6): run the v2 picker as it would have run in the past.

A *story* is a real ticket whose package a person built by hand. The replay runs the v2 picker as of
the story's `work_end`, then compares its proposal with the objects in the hand-built package (the
gold set). Everything here is READ-ONLY: only get*, list* and validate* tools can be called, the
orchestrator runs as a dry run (the ledger is opened read-only at a path that is never created), and
nothing is claimed, packaged, exported or deployed.

`AsOfHub` is what makes it "as of": it wraps the Dev MCP and hides everything saved after `work_end`
(version histories, and `lastModifiedOn` / `lastModifiedBy` in object listings). Known limits, which
the report always states, are in `LIMITATIONS`.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

import yaml

from picker_evidence import map_developers, normalize_jira_id, parse_ts  # noqa: F401

ALLOWED_PREFIXES = ("get", "list", "validate")
MIN_STORIES = 10
VERSION_PAGE = 50
LIMITATIONS = (
    "getObjectDependents reflects TODAY's application, not the past: an object that started or stopped "
    "referencing another one after work_end is seen as it is now. This is a known limitation of as_of mode.",
    "The application inventory (listApplicationObjects) is today's: an object deleted since work_end is "
    "missing, and one created since has no version at or before work_end, so it is never pending.",
    "Custom data types keep no version history. One changed after work_end is read at its CURRENT state "
    "(named in the story's notes below when it happens).",
    "An object type that keeps no version history is read through its lastModifiedOn, which may be today's.",
)


class StoryError(ValueError):
    """A story file is malformed, or its gold set cannot be read."""


class ReplayReadOnlyError(RuntimeError):
    """Something tried to call a tool that is not a read."""


# --------------------------------------------------------------------------- #
# Stories
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class GoldOverride:
    uuid: str
    reason: str


@dataclass(frozen=True)
class Story:
    ticket_id: str
    application: str
    text: str
    developers: tuple[str, ...]
    work_start: datetime
    work_end: datetime
    baseline: datetime
    manual_package: str
    notes: str = ""
    gold_add: tuple[GoldOverride, ...] = ()
    gold_remove: tuple[GoldOverride, ...] = ()
    path: str = ""


def _when(value: Any, field_name: str, problems: list[str]) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    parsed = parse_ts(value) if isinstance(value, str) else None
    if parsed is None:
        problems.append(f"{field_name}: not a time ({value!r}); use ISO 8601, for example 2026-11-24T11:00:00Z")
    return parsed


def _overrides(raw: Any, kind: str, problems: list[str]) -> tuple[GoldOverride, ...]:
    out: list[GoldOverride] = []
    for i, item in enumerate(raw or []):
        if not isinstance(item, dict) or not str(item.get("uuid") or "").strip():
            problems.append(f"gold_overrides.{kind}[{i}]: needs a uuid")
            continue
        if not str(item.get("reason") or "").strip():
            problems.append(f"gold_overrides.{kind}[{i}] ({item.get('uuid')}): needs a reason")
            continue
        out.append(GoldOverride(str(item["uuid"]).strip(), str(item["reason"]).strip()))
    return tuple(out)


STORY_FIELDS = {"ticket_id", "application", "text", "developers", "work_start", "work_end", "baseline",
                "manual_package", "notes", "gold_overrides", "example"}


def parse_story(data: Any, path: str = "") -> Story:
    """Validate one story. Every problem is reported at once, so a file can be fixed in one pass."""
    if not isinstance(data, dict):
        raise StoryError(f"{path or 'story'}: a story is a mapping of fields")
    problems: list[str] = []
    for key in sorted(set(data) - STORY_FIELDS):
        problems.append(f"{key}: unknown field")
    for key in ("ticket_id", "application", "text", "manual_package"):
        if not str(data.get(key) or "").strip():
            problems.append(f"{key}: required")
    developers = data.get("developers")
    if developers is None:
        developers = []
    if not isinstance(developers, list) or not all(isinstance(d, str) and d.strip() for d in developers):
        problems.append("developers: a list of Appian usernames (an empty list is allowed)")
        developers = []
    start = _when(data.get("work_start"), "work_start", problems)
    end = _when(data.get("work_end"), "work_end", problems)
    baseline = _when(data.get("baseline"), "baseline", problems)
    if start and end and end <= start:
        problems.append("work_end: must be after work_start")
    if baseline and start and baseline > start:
        problems.append("baseline: must not be later than work_start (it is the last time source and target matched)")
    package = str(data.get("manual_package") or "").strip()
    if package.casefold().endswith("auto package"):
        problems.append("manual_package: an '* Auto Package' is made by the orchestrator, so it is not ground truth")
    overrides = data.get("gold_overrides") or {}
    if not isinstance(overrides, dict) or set(overrides) - {"add", "remove"}:
        problems.append("gold_overrides: a mapping with optional 'add' and 'remove' lists of {uuid, reason}")
        overrides = {}
    add = _overrides(overrides.get("add"), "add", problems)
    remove = _overrides(overrides.get("remove"), "remove", problems)
    both = {o.uuid for o in add} & {o.uuid for o in remove}
    if both:
        problems.append(f"gold_overrides: {sorted(both)} are both added and removed")
    if problems:
        raise StoryError(f"{path or data.get('ticket_id') or 'story'}: " + "; ".join(problems))
    return Story(
        ticket_id=str(data["ticket_id"]).strip(), application=str(data["application"]).strip(),
        text=str(data["text"]).strip(), developers=tuple(d.strip() for d in developers), work_start=start,
        work_end=end, baseline=baseline, manual_package=package, notes=str(data.get("notes") or "").strip(),
        gold_add=add, gold_remove=remove, path=path)


def load_stories(paths: list[Path], *, include_examples: bool = False) -> list[Story]:
    """Load story files (a directory means its `*.yaml`). `example*.yaml` is skipped unless asked for."""
    files: list[Path] = []
    for p in paths:
        if p.is_dir():
            files += sorted(p.glob("*.yaml")) + sorted(p.glob("*.yml"))
        else:
            files.append(p)
    stories: list[Story] = []
    seen: dict[str, str] = {}
    for f in files:
        if not include_examples and f.name.casefold().startswith("example") and f not in paths:
            continue
        try:
            data = yaml.safe_load(f.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise StoryError(f"{f}: not valid YAML: {exc}") from exc
        if isinstance(data, dict) and data.get("example") and not include_examples:
            continue
        story = parse_story(data, str(f))
        if story.ticket_id in seen:
            raise StoryError(f"{f}: ticket_id {story.ticket_id!r} is already used by {seen[story.ticket_id]}")
        seen[story.ticket_id] = str(f)
        stories.append(story)
    return stories


def split_holdout(stories: list[Story], holdout_ids: list[str]) -> tuple[list[Story], list[Story]]:
    """`(tuning set, holdout set)`. An id that matches no story is an error: a typo must not leak a story."""
    wanted = {h.strip() for h in holdout_ids if h.strip()}
    known = {s.ticket_id for s in stories}
    unknown = sorted(wanted - known)
    if unknown:
        raise StoryError(f"--holdout: no such story: {unknown}")
    return [s for s in stories if s.ticket_id not in wanted], [s for s in stories if s.ticket_id in wanted]


# --------------------------------------------------------------------------- #
# The as-of, read-only hub
# --------------------------------------------------------------------------- #
class AsOfHub:
    """The Dev MCP as it looked at `work_end`, read-only.

    * only get*, list* and validate* tools are allowed (anything else raises `ReplayReadOnlyError`);
    * `listObjectVersions` hides every version saved after `work_end` (drafts included);
    * `listObjects` shows each object's last modification as of `work_end`, and hides objects that had
      no version yet;
    * `getObjectDependents` (today's state) is cached in memory, and optionally in a replay cache file;
    * other pure reads (no output file) are cached in memory, so a sweep does not repeat them.
    """

    def __init__(self, inner: Any, work_end: datetime, *, cache_path: Path | None = None):
        self.inner = inner
        self.work_end = work_end
        self.calls: list[str] = []
        self.notes: list[str] = []
        self.dependents: dict[str, Any] = {}          # object uuid -> getObjectDependents answer (today's)
        self.cache_path = cache_path
        self._cache: dict[str, Any] = {}
        self._versions: dict[str, list[dict[str, Any]] | Exception] = {}
        self._objects: dict[str, list[dict[str, Any]]] = {}
        if cache_path is not None and cache_path.exists():
            self.dependents.update(load_replay_cache(cache_path))

    # -- plumbing ------------------------------------------------------------- #
    async def _raw(self, server: str, tool: str, args: dict[str, Any], **kw: Any) -> Any:
        self.calls.append(tool)
        return await self.inner.call(server, tool, args, **kw)

    def _note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    async def call(self, server: str, tool: str, arguments: dict[str, Any] | None = None, **kw: Any) -> Any:
        if not str(tool).startswith(ALLOWED_PREFIXES):
            raise ReplayReadOnlyError(f"refused: {tool} is not a read tool (a replay only reads)")
        args = dict(arguments or {})
        if tool == "listObjectVersions":
            return await self._list_versions(server, args, kw)
        if tool == "listObjects":
            return await self._list_objects(server, args, kw)
        if tool == "getObjectDependents":
            key = str(args.get("object"))
            if key not in self.dependents:
                self.dependents[key] = await self._raw(server, tool, args, **kw)
            return copy.deepcopy(self.dependents[key])
        if tool == "getCustomDataType":
            data = await self._cached(server, tool, args, kw)
            changed = parse_ts(data.get("lastModifiedAt")) if isinstance(data, dict) else None
            if changed is not None and changed > self.work_end:
                self._note(f"custom data type {args.get('typeReference')} was changed after work_end "
                           f"({changed.isoformat()}); it is read at its current state")
            return data
        if tool.startswith(("get", "list")) and "expressionFilePath" not in args:
            return await self._cached(server, tool, args, kw)
        return await self._raw(server, tool, args, **kw)

    async def _cached(self, server: str, tool: str, args: dict[str, Any], kw: dict[str, Any]) -> Any:
        key = tool + json.dumps(args, sort_keys=True, default=str)
        if key not in self._cache:
            self._cache[key] = await self._raw(server, tool, args, **kw)
        return copy.deepcopy(self._cache[key])

    # -- versions ---------------------------------------------------------------- #
    async def _all_versions(self, server: str, uuid: str) -> list[dict[str, Any]]:
        """Every version of an object saved at or before work_end, newest first (all pages read once)."""
        cached = self._versions.get(uuid)
        if isinstance(cached, Exception):
            raise cached
        if cached is None:
            rows: list[dict[str, Any]] = []
            offset = 0
            try:
                for _ in range(200):
                    page = await self._raw(server, "listObjectVersions",
                                           {"uuid": uuid, "limit": VERSION_PAGE, "offset": offset})
                    if not isinstance(page, dict) or not isinstance(page.get("versions"), list):
                        raise _Passthrough(page)
                    got = [r for r in page["versions"] if isinstance(r, dict)]
                    rows += got
                    offset += len(got)
                    total = page.get("total")
                    if not got or (isinstance(total, int) and offset >= total):
                        break
            except Exception as exc:  # noqa: BLE001 - "no version history" is remembered and re-raised as is
                self._versions[uuid] = exc
                raise
            visible = [r for r in rows if (t := parse_ts(r.get("savedOn"))) is not None and t <= self.work_end]
            hidden = len(rows) - len(visible)
            if hidden:
                self._note(f"{hidden} version(s) of {uuid} saved after work_end were ignored")
            for i, r in enumerate(visible):
                r["isCurrent"] = i == 0
            self._versions[uuid] = visible
            cached = visible
        return cached

    async def _list_versions(self, server: str, args: dict[str, Any], kw: dict[str, Any]) -> Any:
        uuid = str(args.get("uuid"))
        try:
            rows = await self._all_versions(server, uuid)
        except _Passthrough as exc:
            return exc.page                         # not a version list: hand it on, the caller decides
        limit = int(args.get("limit", 50))
        offset = int(args.get("offset", 0))
        return {"uuid": uuid, "versions": copy.deepcopy(rows[offset:offset + limit]), "total": len(rows),
                "limit": limit, "offset": offset}

    # -- object listing ----------------------------------------------------------- #
    async def _list_objects(self, server: str, args: dict[str, Any], kw: dict[str, Any]) -> Any:
        scan_args = {k: v for k, v in args.items() if k not in ("limit", "offset")}
        key = json.dumps(scan_args, sort_keys=True, default=str)
        if key not in self._objects:
            raw: list[dict[str, Any]] = []
            offset = 0
            for _ in range(500):
                page = await self._raw(server, "listObjects", {**scan_args, "limit": 50, "offset": offset})
                if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                    return page
                rows = [r for r in page["items"] if isinstance(r, dict)]
                raw += rows
                offset += len(rows)
                total = page.get("total")
                if not rows or (isinstance(total, int) and offset >= total):
                    break
            self._objects[key] = await self._as_of(server, raw)
        items = self._objects[key]
        limit = int(args.get("limit", 25))
        offset = int(args.get("offset", 0))
        return {"items": copy.deepcopy(items[offset:offset + limit]), "total": len(items), "limit": limit,
                "offset": offset}

    async def _as_of(self, server: str, raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[tuple[datetime, dict[str, Any]]] = []
        for item in raw:
            row = dict(item)
            modified = parse_ts(row.get("lastModifiedOn"))
            if modified is not None and modified > self.work_end and row.get("type") != "DATA_TYPE" \
                    and not str(row.get("uuid", "")).endswith("?list"):
                try:
                    versions = await self._all_versions(server, str(row["uuid"]))
                except Exception:  # noqa: BLE001 - no history to look at: keep today's values and say so
                    self._note(f"{row.get('name')} keeps no readable version history; its lastModifiedOn is today's")
                    out.append((modified, row))
                    continue
                published = [v for v in versions if not v.get("isDraft")]
                if not versions:
                    continue                        # it did not exist yet
                if published:
                    newest = published[0]
                    row["lastModifiedOn"] = newest.get("savedOn")
                    row["lastModifiedBy"] = newest.get("savedBy")
                    modified = parse_ts(newest.get("savedOn")) or modified
            out.append((modified or datetime.min.replace(tzinfo=timezone.utc), row))
        out.sort(key=lambda p: p[0], reverse=True)
        return [r for _, r in out]

    # -- the replay cache -------------------------------------------------------------- #
    def save_cache(self) -> None:
        if self.cache_path is not None:
            save_replay_cache(self.cache_path, self.dependents)


class _Passthrough(Exception):
    def __init__(self, page: Any):
        super().__init__("not a version list")
        self.page = page


CACHE_NOTE = ("Derived data for replays only: getObjectDependents answers, which reflect the application as it is "
              "TODAY. Safe to delete. Never read by the orchestrator and never the ledger.")


def _check_cache_path(path: Path) -> None:
    if path.suffix.casefold() in (".db", ".sqlite", ".sqlite3"):
        raise StoryError(f"{path}: the replay cache is a JSON file, never a database (and never the ledger)")


def load_replay_cache(path: Path) -> dict[str, Any]:
    _check_cache_path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    deps = data.get("getObjectDependents") if isinstance(data, dict) else None
    return dict(deps) if isinstance(deps, dict) else {}


def save_replay_cache(path: Path, dependents: dict[str, Any]) -> None:
    _check_cache_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"note": CACHE_NOTE, "getObjectDependents": dependents}, indent=1, default=str),
                    encoding="utf-8")


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #
def compute_metrics(auto: set[str], review: set[str], gold: set[str]) -> dict[str, Any]:
    """Per-story outcome, from the definitions the plan agreed.

    fully automatic       auto == gold
    correct with review   auto is a subset of gold, and gold is a subset of auto + review
                          (a fully automatic story is also correct with review)
    silent over-pick      an auto object that is not in gold
    silent miss           a gold object in neither auto nor review
    false review          a review object that is not in gold
    """
    over = sorted(auto - gold)
    miss = sorted(gold - auto - review)
    false_review = sorted(review - gold)
    fully = auto == gold
    correct = auto <= gold and gold <= (auto | review)
    if over and miss:
        outcome = "silent over-pick and silent miss"
    elif over:
        outcome = "silent over-pick"
    elif miss:
        outcome = "silent miss"
    elif fully:
        outcome = "fully automatic"
    else:
        outcome = "correct with review"
    return {
        "auto": len(auto), "review": len(review), "gold": len(gold), "true_auto": len(auto & gold),
        "fully_automatic": fully, "correct_with_review": correct, "outcome": outcome,
        "silent_over_picks": over, "silent_misses": miss, "false_reviews": false_review,
        "gold_in_review": len(gold & review),
    }


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def aggregate(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Totals over the stories that ran. Precision and recall are micro-averaged (summed over stories)."""
    scored = [r for r in results if r.get("status") == "ok"]
    failed = [r for r in results if r.get("status") != "ok"]
    m = [r["metrics"] for r in scored]
    n = len(scored)
    true_auto = sum(x["true_auto"] for x in m)
    n_auto = sum(x["auto"] for x in m)
    n_gold = sum(x["gold"] for x in m)
    n_review = sum(x["review"] for x in m)
    over = sum(len(x["silent_over_picks"]) for x in m)
    miss = sum(len(x["silent_misses"]) for x in m)
    return {
        "stories": len(results), "scored": n, "failed": len(failed),
        "precision_auto": _ratio(true_auto, n_auto),
        "recall_auto": _ratio(true_auto, n_gold),
        "recall_auto_or_review": _ratio(n_gold - miss, n_gold),
        "fully_automatic_rate": _ratio(sum(x["fully_automatic"] for x in m), n),
        "correct_with_review_rate": _ratio(sum(x["correct_with_review"] for x in m), n),
        "silent_over_picks": over, "stories_with_silent_over_pick": sum(1 for x in m if x["silent_over_picks"]),
        "stories_without_silent_over_pick_rate": _ratio(sum(1 for x in m if not x["silent_over_picks"]), n),
        "silent_misses": miss, "stories_with_silent_miss": sum(1 for x in m if x["silent_misses"]),
        "review_rate": _ratio(n_review, n_auto + n_review),
        "false_reviews": sum(len(x["false_reviews"]) for x in m),
        "totals": {"auto": n_auto, "review": n_review, "gold": n_gold, "true_auto": true_auto},
    }


# --------------------------------------------------------------------------- #
# Running a story
# --------------------------------------------------------------------------- #
@contextmanager
def replay_settings(story: Story, ledger_dir: Path, *, text_threshold: float | None = None,
                    strong_threshold: float | None = None) -> Iterator[Any]:
    """Point the orchestrator at this story: v2, its baseline and developers, a ledger that is never created."""
    import appian_webhook_server as a

    names = ("PICKER_MODE", "PICKER_V2_EVIDENCE", "EVIDENCE_CONFIG", "PICKER_DB_PATH", "_ledgers", "PICKER_TMP_DIR")
    saved = {n: getattr(a, n) for n in names}
    env_saved = {k: os.environ.get(k) for k in ("TEXT_MATCH_THRESHOLD", "TEXT_MATCH_STRONG_THRESHOLD")}
    try:
        a.PICKER_MODE = "v2"
        a.PICKER_V2_EVIDENCE = False
        fmt = a.EVIDENCE_CONFIG.jira_id_format
        a.EVIDENCE_CONFIG = replace(
            a.EVIDENCE_CONFIG, baseline_default=story.baseline, baselines={},
            user_map={normalize_jira_id(d, fmt): d for d in story.developers})
        a.PICKER_DB_PATH = str(ledger_dir / "never-created" / "picker.db")
        a._ledgers = {}
        a.PICKER_TMP_DIR = None
        if text_threshold is not None:
            os.environ["TEXT_MATCH_THRESHOLD"] = str(text_threshold)
        if strong_threshold is not None:
            os.environ["TEXT_MATCH_STRONG_THRESHOLD"] = str(strong_threshold)
        yield a
    finally:
        for n, v in saved.items():
            setattr(a, n, v)
        for k, v in env_saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


async def read_gold(call: Callable[[str, dict[str, Any]], Any], app_uuid: str, package_name: str) -> list[dict[str, Any]]:
    """The objects of the hand-built package: `listPackages` finds it by name, `getPackage` lists it."""
    import appian_webhook_server as a
    from picker_deploy import package_objects

    matches: list[dict[str, Any]] = []
    offset = 0
    for _ in range(50):
        page = await call("listPackages", {"appUuid": app_uuid, "limit": 100, "offset": offset})
        rows = a.PackagingWorkflow._rows(page, "items")
        matches += [r for r in rows if str(r.get("name") or "").strip().casefold() == package_name.casefold()]
        offset += len(rows)
        total = page.get("total") if isinstance(page, dict) else None
        if not rows or (isinstance(total, int) and offset >= total):
            break
    if not matches:
        raise StoryError(f"manual_package {package_name!r} was not found in the application")
    if len(matches) > 1:
        raise StoryError(f"manual_package {package_name!r} matches {len(matches)} packages; rename one")
    return await package_objects(call, str(matches[0]["uuid"]), a.normalize_object_type)


def apply_gold_overrides(gold: list[dict[str, Any]], story: Story) -> tuple[dict[str, dict[str, Any]], list[dict[str, str]]]:
    """The gold set after the story's overrides, and a note for each override applied."""
    out = {g["uuid"]: dict(g) for g in gold}
    applied: list[dict[str, str]] = []
    for o in story.gold_add:
        out.setdefault(o.uuid, {"uuid": o.uuid, "name": None, "type": None})
        applied.append({"action": "add", "uuid": o.uuid, "reason": o.reason})
    for o in story.gold_remove:
        out.pop(o.uuid, None)
        applied.append({"action": "remove", "uuid": o.uuid, "reason": o.reason})
    return out, applied


def _slim(entry: dict[str, Any], tier: str) -> dict[str, Any]:
    return {
        "uuid": entry.get("uuid"), "name": entry.get("name"), "type": entry.get("type"), "tier": tier,
        "confidence": entry.get("confidence"), "origin": entry.get("origin"), "reason": entry.get("reason"),
        "reasons": entry.get("reasons") or [], "signals": entry.get("signals") or [],
        "conflicts": entry.get("conflicts") or [],
    }


def diagnose_miss(uuid: str, report_steps: list[Any], proposal: dict[str, Any]) -> list[str]:
    """Why a gold object is in neither auto nor review, from what the run recorded."""
    why: list[str] = []
    for e in proposal.get("excluded", []):
        if e.get("uuid") == uuid:
            why.append(f"it was EXCLUDED: {e.get('reason')}")
            why += [f"signal {s.get('source')}={s.get('value')}" for s in e.get("signals", [])]
            return why
    data = next((s.data for s in report_steps if s.name == "evidence_shadow" and s.data), {}) or {}
    pending = {p["uuid"]: p for p in (data.get("pending") or {}).get("pending", [])}
    attributed = {o["uuid"]: o for o in (data.get("attribution") or {}).get("objects", [])}
    intent = {c["uuid"]: c for c in (data.get("intent") or {}).get("candidates", [])}
    if uuid not in pending:
        why.append("it was not pending as of work_end: no version after the baseline, or it did not exist yet")
    else:
        p = pending[uuid]
        why.append(f"it was pending ({p.get('pending_count')} version(s)) but nothing connected it to the ticket")
        if uuid in attributed:
            a_ = attributed[uuid]
            why.append(f"its versions were attributed {a_.get('counts')}; signals {a_.get('signals')}")
    if uuid in intent:
        c = intent[uuid]
        why.append(f"text score {c.get('text_score')} (matched {c.get('matched_terms')}, strong={c.get('strong')}, "
                   f"eligible={c.get('eligible')}: {c.get('eligible_reason')})")
    else:
        why.append("it did not appear among the text-match candidates")
    return why


def score_story(story: Story, proposal: dict[str, Any], steps: list[Any], gold_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare a proposal with the story's gold set. Pure: no calls, so it is easy to test."""
    gold, applied = apply_gold_overrides(gold_rows, story)
    if not gold:
        raise StoryError("the gold set is empty (the manual package has no objects, or the overrides removed them all)")
    tiers = {t: {e["uuid"]: e for e in proposal.get(t, []) if e.get("uuid")} for t in ("auto", "review", "excluded")}
    metrics = compute_metrics(set(tiers["auto"]), set(tiers["review"]), set(gold))
    names = {u: (e.get("name"), e.get("type")) for t in tiers.values() for u, e in t.items()}

    def gold_row(u: str) -> dict[str, Any]:
        g = gold[u]
        n, t = names.get(u, (None, None))
        return {"uuid": u, "name": g.get("name") or n, "type": g.get("type") or t}

    return dict(
        status="ok", mode=proposal.get("attribution_mode"), mode_reason=proposal.get("attribution_mode_reason"),
        auto=[_slim(e, "auto") for e in tiers["auto"].values()],
        review=[_slim(e, "review") for e in tiers["review"].values()],
        excluded=[_slim(e, "excluded") for e in tiers["excluded"].values()],
        gold=[gold_row(u) for u in sorted(gold)], gold_overrides=applied, metrics=metrics,
        over_picks=[_slim(tiers["auto"][u], "auto") for u in metrics["silent_over_picks"]],
        misses=[{**gold_row(u), "why": diagnose_miss(u, steps, proposal), "excluded_by_picker": u in tiers["excluded"]}
                for u in metrics["silent_misses"]],
        false_reviews=[_slim(tiers["review"][u], "review") for u in metrics["false_reviews"]],
        warnings=proposal.get("warnings", []),
    )


async def run_story(
    story: Story, hub: AsOfHub, ledger_dir: Path, *, text_threshold: float | None = None,
    strong_threshold: float | None = None,
) -> dict[str, Any]:
    """Replay one story. Never raises for a story-level problem: the result says `status: error` and why."""
    result: dict[str, Any] = {
        "ticket_id": story.ticket_id, "application": story.application, "status": "error",
        "manual_package": story.manual_package, "work_end": story.work_end.isoformat(),
        "settings": {"text_threshold": text_threshold, "strong_threshold": strong_threshold},
        "notes": story.notes, "asof_notes": [],
    }
    try:
        with replay_settings(story, ledger_dir, text_threshold=text_threshold, strong_threshold=strong_threshold) as a:
            meta: dict[str, Any] = {
                "target_env": "target", "application_name": story.application, "comments": [story.text],
                "work_started_at": story.work_start.isoformat(), "developers": list(story.developers)}
            payload = a.JiraWebhookPayload.model_validate({
                "ticket_id": story.ticket_id, "status": a.TRIGGER_STATUS, "timestamp": story.work_end.isoformat(),
                "metadata": meta})
            report = a.RunReport(run_id=f"replay-{story.ticket_id}", ticket_id=story.ticket_id,
                                 jira_status=a.TRIGGER_STATUS, target_env="target", dry_run=True)
            await a.PackagingWorkflow(hub).run(payload, report, dry_run=True)       # always a dry run
            proposal = report.proposal or {}
            ledger_file = Path(a.PICKER_DB_PATH)
            writes = next((s.data.get("ledger_writes") for s in report.steps
                           if s.name == "evidence_shadow" and s.data), None)

            async def call(tool: str, args: dict[str, Any]) -> Any:
                return await hub.call(a.DEV_MCP, tool, args)

            gold_rows = await read_gold(call, report.application_uuid or "", story.manual_package)
        if ledger_file.exists() or writes:
            raise RuntimeError(f"a replay wrote to the ledger ({ledger_file}, writes={writes}); this is a bug")
        result.update(score_story(story, proposal, report.steps, gold_rows))
    except Exception as exc:  # noqa: BLE001 - one story must not stop the others
        result["error"] = f"{type(exc).__name__}: {str(exc)[:500]}"
    result["asof_notes"] = list(hub.notes)
    result["calls"] = len(hub.calls)
    return result


# --------------------------------------------------------------------------- #
# Sweeps
# --------------------------------------------------------------------------- #
def sweep_grid(thresholds: list[float], strongs: list[float]) -> list[tuple[float, float]]:
    """Every `(TEXT_MATCH_THRESHOLD, TEXT_MATCH_STRONG_THRESHOLD)` pair where strong is not below the threshold."""
    return [(t, s) for t in thresholds for s in strongs if s >= t]


def sweep_row(settings: tuple[float, float], results: list[dict[str, Any]]) -> dict[str, Any]:
    agg = aggregate(results)
    return {"text_threshold": settings[0], "strong_threshold": settings[1], **{
        k: agg[k] for k in ("scored", "failed", "precision_auto", "recall_auto", "fully_automatic_rate",
                            "correct_with_review_rate", "silent_over_picks", "silent_misses", "review_rate")}}


async def run_all(
    stories: list[Story], hub_for: Callable[[Story], AsOfHub], ledger_dir: Path, *,
    text_threshold: float | None = None, strong_threshold: float | None = None,
    progress: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for story in stories:                                      # sequential, one MCP call at a time
        if progress:
            progress(f"replaying {story.ticket_id}")
        out.append(await run_story(story, hub_for(story), ledger_dir, text_threshold=text_threshold,
                                   strong_threshold=strong_threshold))
    return out


async def run_sweep(
    tuning: list[Story], hub_for: Callable[[Story], AsOfHub], ledger_dir: Path, grid: list[tuple[float, float]],
    *, progress: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """One row per setting, over the TUNING stories only. The holdout never comes through here."""
    rows = []
    for t, s in grid:
        if progress:
            progress(f"sweep {t} / {s}")
        results = await run_all(tuning, hub_for, ledger_dir, text_threshold=t, strong_threshold=s)
        rows.append(sweep_row((t, s), results))
    return rows


def few_stories_warning(n: int) -> str | None:
    if n < MIN_STORIES:
        return (f"only {n} stories (fewer than {MIN_STORIES}): these numbers are anecdotal, and tuning thresholds "
                "on so few stories will overfit them")
    return None


# --------------------------------------------------------------------------- #
# Reports
# --------------------------------------------------------------------------- #
def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _signals(entry: dict[str, Any]) -> str:
    return "; ".join(f"{s.get('source')}={str(s.get('value'))[:80]} (w {s.get('weight')})" for s in entry.get("signals", []))


def _agg_table(agg: dict[str, Any]) -> list[str]:
    rows = [
        ("Stories scored / failed", f"{agg['scored']} / {agg['failed']}"),
        ("Precision of auto", _pct(agg["precision_auto"])),
        ("Recall of auto", _pct(agg["recall_auto"])),
        ("Recall of auto + review", _pct(agg["recall_auto_or_review"])),
        ("Fully automatic rate", _pct(agg["fully_automatic_rate"])),
        ("Correct with review rate", _pct(agg["correct_with_review_rate"])),
        ("Silent over-picks (objects)", f"{agg['silent_over_picks']} in {agg['stories_with_silent_over_pick']} story(ies)"),
        ("Stories with no silent over-pick", _pct(agg["stories_without_silent_over_pick_rate"])),
        ("Silent misses (objects)", f"{agg['silent_misses']} in {agg['stories_with_silent_miss']} story(ies)"),
        ("Review rate (review / auto + review)", _pct(agg["review_rate"])),
        ("False reviews (objects)", str(agg["false_reviews"])),
    ]
    return ["| Metric | Value |", "| --- | --- |"] + [f"| {k} | {v} |" for k, v in rows]


def _story_table(results: list[dict[str, Any]]) -> list[str]:
    lines = ["| Story | Auto | Review | Excluded | Gold | Outcome |", "| --- | --- | --- | --- | --- | --- |"]
    for r in results:
        if r["status"] != "ok":
            lines.append(f"| {r['ticket_id']} | | | | | ERROR: {r.get('error', '')[:120]} |")
            continue
        m = r["metrics"]
        lines.append(f"| {r['ticket_id']} | {m['auto']} | {m['review']} | {len(r['excluded'])} | {m['gold']} | {m['outcome']} |")
    return lines


def _problems(results: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    over = [(r, e) for r in results if r["status"] == "ok" for e in r["over_picks"]]
    miss = [(r, e) for r in results if r["status"] == "ok" for e in r["misses"]]
    lines += ["", f"### Silent over-picks ({len(over)}): auto objects that are not in the manual package", ""]
    if not over:
        lines.append("None.")
    for r, e in over:
        lines += [f"- **{r['ticket_id']}: {e['name'] or e['uuid']}** [{e['type']}] confidence {e['confidence']}, "
                  f"origin {e['origin']}", f"  - reason: {e['reason']}"]
        lines += [f"  - also: {x}" for x in e["reasons"][1:]]
        lines.append(f"  - signals: {_signals(e)}")
    lines += ["", f"### Silent misses ({len(miss)}): in the manual package, in neither auto nor review", ""]
    if not miss:
        lines.append("None.")
    for r, e in miss:
        lines.append(f"- **{r['ticket_id']}: {e['name'] or e['uuid']}** [{e['type']}]")
        lines += [f"  - {w}" for w in e["why"]]
    return lines


def render_markdown(report: dict[str, Any]) -> str:
    """The readable report, from the dict that is also written as JSON."""
    out = ["# Replay report", "",
           f"Generated {report['generated_at']}. Mode: v2, as_of each story's work_end. Read-only: nothing was "
           "claimed, packaged, exported or deployed, and no ledger was written.", ""]
    settings = report["settings"]
    out.append(f"Settings: TEXT_MATCH_THRESHOLD={settings['text_threshold'] or 'default'}, "
               f"TEXT_MATCH_STRONG_THRESHOLD={settings['strong_threshold'] or 'default'}")
    for w in report["warnings"]:
        out += ["", f"> **Warning:** {w}"]
    out += ["", "## Known limitations", ""] + [f"- {x}" for x in report["limitations"]]
    for label, key in (("Tuning set" if report["holdout"] else "All stories", "tuning"), ("Holdout (reported separately)", "holdout")):
        block = report.get(key)
        if not block or not block["results"]:
            continue
        out += ["", f"## {label}", ""] + _agg_table(block["aggregate"]) + [""] + _story_table(block["results"])
        out += _problems(block["results"])
        for r in block["results"]:
            if r["status"] == "ok" and r["false_reviews"]:
                out.append("")
                out.append(f"False reviews in {r['ticket_id']}: " + ", ".join(e["name"] or e["uuid"] for e in r["false_reviews"]))
        notes = sorted({n for r in block["results"] for n in r.get("asof_notes", [])})
        if notes:
            out += ["", "As-of notes:"] + [f"- {n}" for n in notes[:30]]
    if report.get("sweep"):
        out += ["", "## Threshold sweep (tuning set only)", "",
                "| TEXT_MATCH_THRESHOLD | STRONG | Precision | Recall | Fully automatic | Correct w/ review | "
                "Over-picks | Misses | Review rate |", "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
        for r in report["sweep"]:
            out.append(f"| {r['text_threshold']} | {r['strong_threshold']} | {_pct(r['precision_auto'])} | "
                       f"{_pct(r['recall_auto'])} | {_pct(r['fully_automatic_rate'])} | "
                       f"{_pct(r['correct_with_review_rate'])} | {r['silent_over_picks']} | {r['silent_misses']} | "
                       f"{_pct(r['review_rate'])} |")
        out += ["", "The holdout stories were not used for this table. Pick a setting here, then look at the holdout "
                "section to see whether it holds."]
    return "\n".join(out) + "\n"


def build_report(
    tuning: list[dict[str, Any]], holdout: list[dict[str, Any]], *, settings: tuple[float | None, float | None],
    sweep: list[dict[str, Any]] | None, n_stories: int, now: datetime | None = None,
) -> dict[str, Any]:
    warnings = []
    few = few_stories_warning(n_stories)
    if few:
        warnings.append(few)
    if sweep is not None and len(tuning) < MIN_STORIES and not few:
        warnings.append(f"the tuning set has only {len(tuning)} stories (fewer than {MIN_STORIES}) after the holdout was set aside")
    for r in tuning + holdout:
        if r["status"] != "ok":
            warnings.append(f"{r['ticket_id']} could not be replayed: {r.get('error')}")
    return {
        "generated_at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
        "settings": {"text_threshold": settings[0], "strong_threshold": settings[1]},
        "limitations": list(LIMITATIONS), "warnings": warnings,
        "tuning": {"aggregate": aggregate(tuning), "results": tuning},
        "holdout": {"aggregate": aggregate(holdout), "results": holdout} if holdout else None,
        **({"sweep": sweep} if sweep is not None else {}),
    }


def write_reports(report: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    js, md = out_dir / "replay-report.json", out_dir / "replay-report.md"
    js.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    md.write_text(render_markdown(report), encoding="utf-8")
    return js, md


def temp_ledger_dir() -> Path:
    return Path(tempfile.mkdtemp(prefix="replay-"))


def cleanup(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
