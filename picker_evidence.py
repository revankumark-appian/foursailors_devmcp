"""Change evidence for object picking (plan v2.1, Phase 2).

Two questions, answered from what the Dev MCP and the ledger can show:

* `discover_pending`: which objects have saved versions that have not been
  shipped to the target yet?
* `attribute_changes`: for each pending version, does it belong to this ticket
  (mine), to someone else or earlier work (foreign), or to another ticket that
  already claimed it?

Nothing here picks objects. The orchestrator runs this in shadow mode next to
today's picking and only records what it found.

Rules this module keeps, from the spikes and the plan:

* Every MCP call is sequential and goes through `EvidenceContext.call`, which
  counts it. Nothing is gathered: a queued call's timeout starts when it is
  queued (spike 10).
* Only read tools are called (`listObjects`, `listObjectVersions`,
  `getCustomDataType`).
* `listObjects.lastModifiedFrom` takes a date only, so the scan starts one day
  before the baseline and the exact comparison is done here, in UTC, with a
  1 second tolerance (`savedOn` is rounded for interfaces and rules).
* Process model drafts never ship (spike 4). They are ignored when deciding
  what is pending, and the ledger token is the newest non-draft version.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Mapping

from appian_mcp_client import McpToolError, McpUnexpectedResponseError, require_dict

log = logging.getLogger("appian.evidence")

CallFn = Callable[[str, dict[str, Any]], Awaitable[Any]]

TOLERANCE = timedelta(seconds=1)
LIST_OBJECTS_PAGE = 50          # the server caps listObjects at 50
VERSIONS_PAGE = 50
_MAX_PAGES = 2000

JIRA_ID_FORMATS = ("account_id", "email", "display_name")

# Attribution classes (the plan's vocabulary, plus the two that cannot be attributed).
MINE = "mine"
FOREIGN = "foreign"
CLAIMED = "claimed_by_other"
SYSTEM = "system"      # saved by a shared or service account
UNKNOWN = "unknown"    # the save carries no author (custom data types)

MODE_USER_AND_WINDOW = "user_and_window"
MODE_WINDOW_ONLY = "window_only"


class EvidenceError(RuntimeError):
    """The evidence could not be computed (a malformed MCP response, a runaway page loop)."""


# --------------------------------------------------------------------------- #
# Time and tokens
# --------------------------------------------------------------------------- #
def parse_ts(value: Any) -> datetime | None:
    """Parse any timestamp the Dev MCP or the ledger produces, as aware UTC.

    `listObjects` gives `2026-11-24 12:32:25.472` (UTC, no zone marker);
    `listObjectVersions` gives `2026-11-24T12:32:26+00:00`.
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip().replace(" ", "T", 1)
        if text[-1:] in ("Z", "z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def token_key(token: Any) -> tuple[int, ...] | None:
    """Order a version token within one object: `"6"` and `"4.0"` both work.

    Trailing `.0` is ignored, so `"4"` and `"4.0"` are the same version.
    Returns None for a draft (`""`) or anything that is not numeric.
    """
    if token is None:
        return None
    text = str(token).strip()
    if not text:
        return None
    try:
        parts = [int(p) for p in text.split(".")]
    except ValueError:
        return None
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
def normalize_jira_id(raw: Any, fmt: str) -> str:
    """Normalize a Jira identifier the way the configured format compares.

    Emails are case-insensitive. Display names ignore repeated whitespace.
    Account IDs are opaque and compared exactly.
    """
    text = str(raw).strip()
    if fmt == "email":
        return text.casefold()
    if fmt == "display_name":
        return re.sub(r"\s+", " ", text)
    return text


@dataclass(frozen=True)
class Developer:
    jira: str
    appian: str | None  # exact-case Appian username, None when unmapped


@dataclass(frozen=True)
class EvidenceConfig:
    baseline_default: datetime | None = None
    baselines: Mapping[str, datetime] = field(default_factory=dict)  # app uuid or name -> baseline
    user_map: Mapping[str, str] = field(default_factory=dict)        # normalized jira id -> Appian username
    jira_id_format: str = "account_id"
    window_buffer_minutes: int = 15
    system_accounts: frozenset[str] = frozenset()

    @property
    def window_buffer(self) -> timedelta:
        return timedelta(minutes=self.window_buffer_minutes)

    def baseline_for(self, app_uuid: str, app_name: str | None = None) -> datetime | None:
        if app_uuid in self.baselines:
            return self.baselines[app_uuid]
        if app_name:
            for key, value in self.baselines.items():
                if key.casefold() == app_name.casefold():
                    return value
        return self.baseline_default

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "EvidenceConfig":
        """Read the settings. A malformed value raises ValueError at startup, so a
        typo in the user map cannot silently turn into "everyone is unmapped"."""
        env = os.environ if env is None else env

        fmt = (env.get("JIRA_USER_ID_FORMAT") or "account_id").strip().lower()
        if fmt not in JIRA_ID_FORMATS:
            raise ValueError(f"JIRA_USER_ID_FORMAT must be one of {JIRA_ID_FORMATS}, got {fmt!r}")

        baseline_default: datetime | None = None
        baselines: dict[str, datetime] = {}
        raw_baseline = (env.get("PICKER_BASELINE_ISO") or "").strip()
        if raw_baseline.startswith("{"):
            try:
                data = json.loads(raw_baseline)
            except json.JSONDecodeError as exc:
                raise ValueError(f"PICKER_BASELINE_ISO is not valid JSON: {exc}") from exc
            for key, value in data.items():
                parsed = parse_ts(value)
                if parsed is None:
                    raise ValueError(f"PICKER_BASELINE_ISO[{key!r}] is not an ISO time: {value!r}")
                baselines[str(key)] = parsed
        elif raw_baseline:
            baseline_default = parse_ts(raw_baseline)
            if baseline_default is None:
                raise ValueError(f"PICKER_BASELINE_ISO is not an ISO time: {raw_baseline!r}")

        user_map: dict[str, str] = {}
        raw_map = (env.get("JIRA_TO_APPIAN_USERS") or "").strip()
        if raw_map:
            try:
                data = json.loads(raw_map)
            except json.JSONDecodeError as exc:
                raise ValueError(f"JIRA_TO_APPIAN_USERS is not valid JSON: {exc}") from exc
            if not isinstance(data, dict):
                raise ValueError("JIRA_TO_APPIAN_USERS must be a JSON object of jira id -> Appian username")
            for jira_id, username in data.items():
                if not isinstance(username, str) or not username.strip():
                    raise ValueError(f"JIRA_TO_APPIAN_USERS[{jira_id!r}] must be a non-empty username")
                user_map[normalize_jira_id(jira_id, fmt)] = username  # exact case, never stripped of case

        try:
            buffer_minutes = int(env.get("WORK_WINDOW_BUFFER_MINUTES") or 15)
        except ValueError as exc:
            raise ValueError("WORK_WINDOW_BUFFER_MINUTES must be an integer") from exc
        if buffer_minutes < 0:
            raise ValueError("WORK_WINDOW_BUFFER_MINUTES cannot be negative")

        system = frozenset(
            s.strip() for s in (env.get("PICKER_SYSTEM_ACCOUNTS") or "").split(",") if s.strip()
        )
        return cls(
            baseline_default=baseline_default,
            baselines=baselines,
            user_map=user_map,
            jira_id_format=fmt,
            window_buffer_minutes=buffer_minutes,
            system_accounts=system,
        )


def map_developers(jira_ids: list[str], cfg: EvidenceConfig) -> list[Developer]:
    """Map Jira identifiers to Appian usernames. Unmapped ones keep `appian=None`."""
    out: list[Developer] = []
    for raw in dict.fromkeys(str(j).strip() for j in jira_ids if str(j).strip()):
        out.append(Developer(raw, cfg.user_map.get(normalize_jira_id(raw, cfg.jira_id_format))))
    return out


# --------------------------------------------------------------------------- #
# Calls
# --------------------------------------------------------------------------- #
class EvidenceContext:
    """Wraps the MCP call function for one run: counts calls and caches scans.

    Every call is awaited one at a time by the callers in this module.
    """

    def __init__(self, call: CallFn):
        self._call = call
        self.calls: Counter[str] = Counter()
        self._scans: dict[tuple[str, date | None], list["ScanItem"]] = {}
        # uuid -> the newest page of versions already read this run, so the
        # draft check never re-reads an object that discovery already read.
        self._first_version_pages: dict[str, list["Version"]] = {}

    async def call(self, tool: str, args: dict[str, Any]) -> Any:
        self.calls[tool] += 1
        return await self._call(tool, args)

    async def call_dict(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        """A call whose answer must be a JSON object. Plain text raises
        McpUnexpectedResponseError (a McpToolError) via the shared `require_dict`."""
        return require_dict(await self.call(tool, args), tool=tool)


@dataclass(frozen=True)
class ScanItem:
    uuid: str
    name: str | None
    type: str | None
    last_modified_by: str | None
    last_modified_on: datetime | None


async def scan_objects(ctx: EvidenceContext, app_uuid: str, from_date: date | None) -> list[ScanItem]:
    """Page `listObjects` for an application to exhaustion (50 per page, sequential).

    `from_date` is sent as `yyyy-MM-dd`; the endpoint rejects a full timestamp.
    """
    key = (app_uuid, from_date)
    if key in ctx._scans:
        return ctx._scans[key]
    items: list[ScanItem] = []
    offset = 0
    for _ in range(_MAX_PAGES):
        args: dict[str, Any] = {"appUuid": app_uuid, "limit": LIST_OBJECTS_PAGE, "offset": offset}
        if from_date is not None:
            args["lastModifiedFrom"] = from_date.isoformat()
        page = await ctx.call_dict("listObjects", args)
        rows = page.get("items")
        if not isinstance(rows, list):
            raise EvidenceError(f"listObjects returned no items list at offset {offset}")
        for row in rows:
            if isinstance(row, dict) and row.get("uuid"):
                items.append(
                    ScanItem(
                        uuid=str(row["uuid"]),
                        name=row.get("name"),
                        type=row.get("type"),
                        last_modified_by=row.get("lastModifiedBy") or None,
                        last_modified_on=parse_ts(row.get("lastModifiedOn")),
                    )
                )
        offset += len(rows)
        total = page.get("total")
        if not rows or (isinstance(total, int) and offset >= total):
            break
    else:
        raise EvidenceError("listObjects did not finish paging")
    ctx._scans[key] = items
    return items


async def take_snapshot(ctx: EvidenceContext, app_uuid: str) -> dict[str, datetime]:
    """`{uuid: lastModifiedOn}` for every object in the application right now."""
    items = await scan_objects(ctx, app_uuid, None)
    return {
        i.uuid: i.last_modified_on
        for i in items
        if i.last_modified_on is not None and not i.uuid.endswith("?list")
    }


# --------------------------------------------------------------------------- #
# discover_pending
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Version:
    token: str | None
    is_draft: bool
    saved_by: str | None
    saved_on: datetime | None
    is_current: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "saved_by": self.saved_by,
            "saved_on": iso(self.saved_on),
            "is_draft": self.is_draft,
        }


def _version(row: dict[str, Any]) -> Version:
    token = row.get("version")
    token = None if token is None else str(token)
    return Version(
        token=token or None,
        is_draft=bool(row.get("isDraft")) or token == "",
        saved_by=row.get("savedBy") or None,
        saved_on=parse_ts(row.get("savedOn")),
        is_current=bool(row.get("isCurrent")),
    )


@dataclass
class PendingObject:
    uuid: str
    name: str | None
    type: str | None
    source: str                       # versions | cdt | no_history
    basis: str                        # token | saved_on_fallback | baseline | cdt_version_id | no_history
    pending: list[Version]
    ledger_token: str | None          # newest non-draft token: what a claim or shipped row would record
    shipped_token: str | None = None
    never_published: bool = False
    draft_newer_than_published: bool = False
    last_modified_on: datetime | None = None
    last_modified_by: str | None = None
    previous_token: str | None = None   # newest published version before the pending ones (diff baseline)
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "uuid": self.uuid,
            "name": self.name,
            "type": self.type,
            "source": self.source,
            "basis": self.basis,
            "pending_count": len(self.pending),
            "pending": [v.to_dict() for v in self.pending[:20]],
            "ledger_token": self.ledger_token,
            "shipped_token": self.shipped_token,
            "previous_token": self.previous_token,
            "never_published": self.never_published,
            "draft_newer_than_published": self.draft_newer_than_published,
            "last_modified_on": iso(self.last_modified_on),
            "last_modified_by": self.last_modified_by,
            **({"detail": self.detail} if self.detail else {}),
        }


@dataclass
class PendingResult:
    app_uuid: str
    env: str
    baseline: datetime | None
    baseline_source: str | None
    scan_from_date: date | None
    scanned: int = 0
    candidates: int = 0
    outside_inventory: int = 0
    users_seen: set[str] = field(default_factory=set)
    objects: list[PendingObject] = field(default_factory=list)
    draft_warnings: list[dict[str, Any]] = field(default_factory=list)
    token_fallbacks: list[dict[str, Any]] = field(default_factory=list)
    history_fallbacks: list[dict[str, Any]] = field(default_factory=list)
    draft_checks: int = 0            # extra listObjectVersions calls made only to look for drafts
    warnings: list[dict[str, Any]] = field(default_factory=list)

    def by_uuid(self) -> dict[str, PendingObject]:
        return {o.uuid: o for o in self.objects}

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline": iso(self.baseline),
            "baseline_source": self.baseline_source,
            "scan_from_date": self.scan_from_date.isoformat() if self.scan_from_date else None,
            "scanned": self.scanned,
            "candidates": self.candidates,
            "outside_inventory": self.outside_inventory,
            "users_seen": sorted(self.users_seen),
            "pending_count": len(self.objects),
            "pending": [o.to_dict() for o in self.objects],
            "draft_warnings": self.draft_warnings,
            "draft_checks": self.draft_checks,
            "token_fallbacks": self.token_fallbacks,
            "history_fallbacks": self.history_fallbacks,
            "warnings": self.warnings,
        }


@dataclass
class _Evaluation:
    pending: list[Version]
    basis: str
    ledger_token: str | None
    never_published: bool
    draft_newer: bool
    newest_draft: Version | None
    fallback: dict[str, Any] | None = None
    previous_token: str | None = None


def evaluate_versions(versions: list[Version], shipped: Any, baseline: datetime | None) -> _Evaluation:
    """Decide which of an object's versions are pending. Pure, so it is easy to test.

    `shipped` is a ledger `ShippedRow` or None. Drafts are never pending, except
    for a model that was never published, where the draft is what would ship.
    """
    published = [v for v in versions if not v.is_draft]
    drafts = [v for v in versions if v.is_draft]
    newest_draft = drafts[0] if drafts else None
    ledger_token = published[0].token if published else None
    fallback: dict[str, Any] | None = None

    if shipped is not None:
        key_s = token_key(shipped.version_token)
        known = {token_key(v.token) for v in published}
        if key_s is not None and key_s in known:
            basis = "token"
            pending = [v for v in published if (k := token_key(v.token)) is not None and k > key_s]
        else:
            basis = "saved_on_fallback"
            cutoff = shipped.version_saved_on or shipped.shipped_at
            fallback = {
                "shipped_token": shipped.version_token,
                "cutoff": iso(cutoff),
                "cutoff_source": "version_saved_on" if shipped.version_saved_on else "shipped_at",
            }
            pending = [v for v in published if v.saved_on is not None and v.saved_on > cutoff]
    else:
        basis = "baseline"
        pending = [v for v in published if baseline is None or v.saved_on is None or v.saved_on > baseline]

    never_published = not published and newest_draft is not None
    if never_published and (baseline is None or newest_draft.saved_on is None or newest_draft.saved_on > baseline):
        pending = [newest_draft]

    draft_newer = bool(
        newest_draft is not None
        and (not published or (newest_draft.saved_on and published[0].saved_on and newest_draft.saved_on > published[0].saved_on))
    )
    pending_keys = {id(v) for v in pending}
    previous = next((v.token for v in published if id(v) not in pending_keys and v.token), None)
    return _Evaluation(pending, basis, ledger_token, never_published, draft_newer, newest_draft, fallback, previous)


async def _load_versions(
    ctx: EvidenceContext, uuid: str, stop: Callable[[list[Version]], bool]
) -> list[Version]:
    """Page `listObjectVersions` (newest first) until `stop` says we have enough."""
    versions: list[Version] = []
    offset = 0
    for _ in range(_MAX_PAGES):
        # The Dev MCP answers "No version history available for ..." as plain
        # text; call_dict turns that into McpUnexpectedResponseError.
        page = await ctx.call_dict("listObjectVersions", {"uuid": uuid, "limit": VERSIONS_PAGE, "offset": offset})
        rows = page.get("versions")
        if not isinstance(rows, list):
            raise McpUnexpectedResponseError(f"listObjectVersions({uuid}) returned no versions list",
                                             tool="listObjectVersions", body=page)
        versions.extend(_version(r) for r in rows if isinstance(r, dict))
        if offset == 0:
            ctx._first_version_pages[uuid] = list(versions)
        offset += len(rows)
        total = page.get("total")
        if not rows or (isinstance(total, int) and offset >= total):
            return versions
        if stop(versions):
            return versions
    raise EvidenceError(f"listObjectVersions({uuid}) did not finish paging")


def _stop_predicate(shipped: Any, baseline: datetime | None) -> Callable[[list[Version]], bool]:
    published = lambda vs: [v for v in vs if not v.is_draft]  # noqa: E731

    if shipped is not None:
        key_s = token_key(shipped.version_token)
        cutoff = shipped.version_saved_on or shipped.shipped_at
        if key_s is not None:
            # Found the shipped token, or paged past it (so it is not in the history).
            return lambda vs: any((k := token_key(v.token)) is not None and k <= key_s for v in published(vs))
        return lambda vs: any(v.saved_on is not None and v.saved_on <= cutoff for v in published(vs))
    if baseline is not None:
        return lambda vs: any(v.saved_on is not None and v.saved_on <= baseline for v in published(vs))
    return lambda vs: False


async def _evaluate_object(
    ctx: EvidenceContext, item: ScanItem, meta: dict[str, Any], shipped: Any, baseline: datetime | None,
    result: PendingResult,
) -> None:
    try:
        versions = await _load_versions(ctx, item.uuid, _stop_predicate(shipped, baseline))
    except McpToolError as exc:
        # Some object types keep no version history, and the Dev MCP says so in
        # plain text. Fall back to lastModifiedOn, and record that we did: it
        # can only over-report.
        cutoff = (shipped.version_saved_on or shipped.shipped_at) if shipped is not None else baseline
        result.history_fallbacks.append({
            "uuid": item.uuid, "name": meta.get("name"), "type": meta.get("type"),
            "last_modified_on": iso(item.last_modified_on), "reason": str(exc)[:200],
        })
        log.warning("no version history for %s (%s); fell back to lastModifiedOn: %s",
                    item.uuid, meta.get("name"), str(exc)[:200])
        if cutoff is None or item.last_modified_on is None or item.last_modified_on > cutoff:
            version = Version(None, False, item.last_modified_by, item.last_modified_on)
            result.objects.append(
                PendingObject(
                    uuid=item.uuid, name=meta.get("name"), type=meta.get("type"), source="no_history",
                    basis="no_history", pending=[version], ledger_token=None,
                    shipped_token=shipped.version_token if shipped is not None else None,
                    last_modified_on=item.last_modified_on, last_modified_by=item.last_modified_by,
                    detail={"reason": str(exc)[:200]},
                )
            )
        return

    ev = evaluate_versions(versions, shipped, baseline)
    if ev.fallback is not None:
        entry = {"uuid": item.uuid, "name": meta.get("name"), **ev.fallback}
        result.token_fallbacks.append(entry)
        log.warning(
            "shipped token %r for %s (%s) is not in its version history; fell back to savedOn > %s (%s)",
            ev.fallback["shipped_token"], item.uuid, meta.get("name"), ev.fallback["cutoff"], ev.fallback["cutoff_source"],
        )
    if ev.draft_newer and not ev.never_published:
        result.draft_warnings.append(_draft_warning(item.uuid, meta.get("name"), ev.newest_draft, "discovery"))
    if not ev.pending:
        return
    result.objects.append(
        PendingObject(
            uuid=item.uuid, name=meta.get("name"), type=meta.get("type"), source="versions", basis=ev.basis,
            pending=ev.pending, ledger_token=ev.ledger_token,
            shipped_token=shipped.version_token if shipped is not None else None,
            never_published=ev.never_published, draft_newer_than_published=ev.draft_newer,
            last_modified_on=item.last_modified_on, last_modified_by=item.last_modified_by,
            previous_token=ev.previous_token,
        )
    )


def _draft_warning(uuid: str, name: Any, draft: Version | None, found_by: str) -> dict[str, Any]:
    return {
        "uuid": uuid, "name": name, "code": "draft_not_shipped",
        "message": "unpublished process model changes are newer than the published version and will NOT ship",
        "draft_saved_by": draft.saved_by if draft else None,
        "draft_saved_on": iso(draft.saved_on) if draft else None,
        "found_by": found_by,
    }


async def _check_pm_drafts(
    ctx: EvidenceContext, inventory: Mapping[str, Mapping[str, Any]], result: PendingResult
) -> None:
    """Warn about unpublished process model drafts that discovery cannot see.

    A draft does not move `lastModifiedOn`, so a model whose only change is a
    draft is never a candidate. Every process model in the inventory is
    therefore checked here: one `listObjectVersions` call (first page, newest
    first) for each model discovery did not already read, sequentially, cached
    per run. A draft newer than the newest published version will not ship.
    """
    warned = {w["uuid"] for w in result.draft_warnings}
    for uuid, meta in inventory.items():
        if meta.get("type") != "PROCESS_MODEL" or uuid in warned:
            continue
        page = ctx._first_version_pages.get(uuid)
        if page is None:
            result.draft_checks += 1
            try:
                data = await ctx.call_dict("listObjectVersions", {"uuid": uuid, "limit": VERSIONS_PAGE, "offset": 0})
            except McpToolError as exc:
                result.warnings.append({"code": "draft_check_failed", "uuid": uuid, "name": meta.get("name"),
                                        "message": str(exc)[:200]})
                continue
            rows = data.get("versions")
            page = [_version(r) for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
            ctx._first_version_pages[uuid] = page
        published = [v for v in page if not v.is_draft]
        drafts = [v for v in page if v.is_draft]
        if not drafts or not published:
            continue          # no draft, or never published (the draft is what ships)
        draft, newest = drafts[0], published[0]
        if draft.saved_on and newest.saved_on and draft.saved_on > newest.saved_on:
            result.draft_warnings.append(_draft_warning(uuid, meta.get("name"), draft, "draft_check"))


async def _evaluate_cdt(
    ctx: EvidenceContext, ref: str, meta: dict[str, Any], shipped: Any, baseline: datetime | None,
    result: PendingResult,
) -> None:
    """Custom data types have no version history: use `versionId` and `lastModifiedAt`."""
    try:
        data = await ctx.call_dict("getCustomDataType", {"typeReference": meta.get("typeReference") or ref})
    except McpToolError as exc:          # includes a plain-text answer
        result.warnings.append({"code": "cdt_unreadable", "uuid": ref, "message": str(exc)[:200]})
        return
    version_id = data.get("versionId")
    version_id = None if version_id is None else str(version_id)
    modified = parse_ts(data.get("lastModifiedAt"))
    if shipped is not None:
        pending = version_id != shipped.version_token
        basis = "cdt_version_id"
    elif baseline is None:
        pending, basis = True, "baseline"
    elif modified is None:
        pending, basis = True, "baseline"
        result.warnings.append({"code": "cdt_no_timestamp", "uuid": ref, "message": "no lastModifiedAt; counted as pending"})
    else:
        pending, basis = modified > baseline, "baseline"
    if not pending:
        return
    result.objects.append(
        PendingObject(
            uuid=ref, name=meta.get("name"), type="DATA_TYPE", source="cdt", basis=basis,
            pending=[Version(version_id, False, None, modified)], ledger_token=version_id,
            shipped_token=shipped.version_token if shipped is not None else None,
            last_modified_on=modified,
            detail={"created_by": data.get("createdBy"), "note": "custom data types do not record who saved them"},
        )
    )


async def discover_pending(
    ctx: EvidenceContext,
    ledger: Any,
    cfg: EvidenceConfig,
    *,
    app_uuid: str,
    app_name: str | None,
    env: str,
    inventory: Mapping[str, Mapping[str, Any]],
) -> PendingResult:
    """Find the objects with at least one version that has not shipped to `env`."""
    ledger_baseline = ledger.get_baseline(app_uuid, env)
    config_baseline = cfg.baseline_for(app_uuid, app_name)
    baseline = ledger_baseline or config_baseline
    source = "ledger" if ledger_baseline else ("config" if config_baseline else None)
    shipped = ledger.shipped_for(app_uuid, env)

    scan_from: datetime | None = None
    if baseline is not None:
        earliest = ledger.earliest_shipped_at(app_uuid, env)
        scan_from = min(baseline, earliest) if earliest else baseline
    from_date = (scan_from - timedelta(days=1)).date() if scan_from else None

    result = PendingResult(app_uuid=app_uuid, env=env, baseline=baseline, baseline_source=source,
                           scan_from_date=from_date)
    if baseline is None:
        result.warnings.append({
            "code": "no_baseline",
            "message": "no baseline for this application and environment; every object is treated as pending "
                       "(set PICKER_BASELINE_ISO to the last time source and target matched)",
        })

    scan = await scan_objects(ctx, app_uuid, from_date)
    result.scanned = len(scan)
    result.users_seen = {i.last_modified_by for i in scan if i.last_modified_by}

    for item in scan:
        if item.uuid.endswith("?list"):
            continue
        meta = inventory.get(item.uuid)
        if meta is None:
            result.outside_inventory += 1
            continue
        if meta.get("type") == "DATA_TYPE":
            continue  # handled below, through getCustomDataType
        if scan_from is not None and item.last_modified_on is not None and item.last_modified_on < scan_from - TOLERANCE:
            continue  # the date-only filter let it through; the exact time says it is older
        result.candidates += 1
        await _evaluate_object(ctx, item, dict(meta), shipped.get(item.uuid), baseline, result)

    for ref, meta in inventory.items():
        if meta.get("type") == "DATA_TYPE":
            result.candidates += 1
            await _evaluate_cdt(ctx, ref, dict(meta), shipped.get(ref), baseline, result)

    await _check_pm_drafts(ctx, inventory, result)

    result.users_seen |= {v.saved_by for o in result.objects for v in o.pending if v.saved_by}
    return result


# --------------------------------------------------------------------------- #
# attribute_changes
# --------------------------------------------------------------------------- #
@dataclass
class AttributedVersion:
    token: str | None
    saved_by: str | None
    saved_on: datetime | None
    klass: str
    signals: list[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "saved_by": self.saved_by,
            "saved_on": iso(self.saved_on),
            "class": self.klass,
            "signals": self.signals,
            "reason": self.reason,
        }


@dataclass
class AttributedObject:
    uuid: str
    name: str | None
    type: str | None
    versions: list[AttributedVersion]
    overlap_tickets: list[str] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        return dict(Counter(v.klass for v in self.versions))

    @property
    def all_mine(self) -> bool:
        return bool(self.versions) and all(v.klass == MINE for v in self.versions)

    @property
    def signals(self) -> list[str]:
        return sorted({s for v in self.versions for s in v.signals})

    def to_dict(self) -> dict[str, Any]:
        return {
            "uuid": self.uuid,
            "name": self.name,
            "type": self.type,
            "counts": self.counts,
            "all_mine": self.all_mine,
            "signals": self.signals,
            "overlap_tickets": self.overlap_tickets,
            "versions": [v.to_dict() for v in self.versions[:20]],
        }


@dataclass
class AttributionResult:
    mode: str
    mode_reason: str
    developers: list[Developer]
    observed_users: list[str]
    window_start: datetime | None
    window_start_source: str | None
    window_end: datetime
    buffer_minutes: int
    changed_set_source: str            # snapshot | window | none
    snapshot_taken_at: datetime | None
    changed_count: int
    objects: list[AttributedObject]
    warnings: list[dict[str, Any]] = field(default_factory=list)

    def by_uuid(self) -> dict[str, AttributedObject]:
        return {o.uuid: o for o in self.objects}

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "mode_reason": self.mode_reason,
            "developers": [{"jira": d.jira, "appian": d.appian} for d in self.developers],
            "observed_users": self.observed_users,
            "window": {
                "start": iso(self.window_start),
                "start_source": self.window_start_source,
                "end": iso(self.window_end),
                "buffer_minutes": self.buffer_minutes,
            },
            "changed_set": {
                "source": self.changed_set_source,
                "snapshot_taken_at": iso(self.snapshot_taken_at),
                "changed_objects": self.changed_count,
            },
            "objects": [o.to_dict() for o in self.objects],
            "warnings": self.warnings,
        }


async def _changed_since(
    ctx: EvidenceContext, app_uuid: str, snapshot: Any
) -> dict[str, tuple[datetime | None, datetime | None]]:
    """Objects whose `lastModifiedOn` moved since the snapshot, as `{uuid: (was, now)}`.

    `was` is None for an object that did not exist at snapshot time. Derived
    from a date-bounded listing (an unchanged object cannot appear in it with a
    newer time), starting a day before the snapshot as the date filter requires.
    """
    from_date = (snapshot.taken_at - timedelta(days=1)).date()
    scan = await scan_objects(ctx, app_uuid, from_date)
    changed: dict[str, tuple[datetime | None, datetime | None]] = {}
    for item in scan:
        if item.uuid.endswith("?list") or item.last_modified_on is None:
            continue
        was = snapshot.objects.get(item.uuid)
        if was is None or item.last_modified_on != was:
            changed[item.uuid] = (was, item.last_modified_on)
    return changed


async def attribute_changes(
    ctx: EvidenceContext,
    ledger: Any,
    cfg: EvidenceConfig,
    pending: PendingResult,
    *,
    ticket_id: str,
    app_uuid: str,
    jira_developers: list[str],
    work_started_at: datetime | None,
    ended_at: datetime,
    claims: Mapping[str, list[Mapping[str, Any]]] | None = None,
    independent: bool = False,
) -> AttributionResult:
    """Classify every pending version as mine, foreign, claimed_by_other, system or unknown.

    `claims` is `{object_uuid: [{"token": ..., "ticket_id": ...}]}`. Phase 2 does
    not read the claims table, so the orchestrator passes nothing; the
    classification is here for the phases that create claims.

    `independent` (PICKER_INDEPENDENT_TICKETS): the work window is only this ticket's own In Progress ->
    Ready for Test span. The fallbacks to the developer's previous Ready for Test or to the baseline are
    not used, since they would borrow time from other tickets. Every version saved inside the window
    carries the `in_window` signal, whatever its class, so a claimed one can still be recognised.
    """
    claims = claims or {}
    warnings: list[dict[str, Any]] = []
    developers = map_developers(jira_developers, cfg)
    dev_users = {d.appian for d in developers if d.appian}
    system = cfg.system_accounts

    # -- mode -------------------------------------------------------------- #
    observed = set(pending.users_seen)
    observed |= {v.saved_by for o in pending.objects for v in o.pending if v.saved_by}
    observed = {u for u in observed if u not in system}
    unmapped = [d.jira for d in developers if not d.appian]
    if not developers:
        mode, reason = MODE_WINDOW_ONLY, "the ticket names no developer"
    elif unmapped:
        mode, reason = MODE_WINDOW_ONLY, f"unmapped developer(s): {', '.join(unmapped)}"
    elif independent:
        # The final flow: "modified by the assignee after In Progress" needs identity, and a mapped assignee
        # gives it, however many people have saved in the application.
        mode = MODE_USER_AND_WINDOW
        reason = f"assignee mapped ({', '.join(sorted(dev_users))}); saves are attributed by who made them"
    elif len(observed) <= 1:
        mode = MODE_WINDOW_ONLY
        reason = (
            f"the application shows {len(observed)} distinct non-system user(s) "
            f"({', '.join(sorted(observed)) or 'none'}), so saves cannot be told apart by user"
        )
    else:
        mode = MODE_USER_AND_WINDOW
        reason = f"developer(s) mapped and {len(observed)} distinct non-system users saved changes"
    if unmapped:
        warnings.append({"code": "unmapped_developer", "developers": unmapped})

    # -- work window ------------------------------------------------------- #
    inflight = ledger.current_inflight(ticket_id, app_uuid)
    start: datetime | None = None
    start_source: str | None = None
    if work_started_at is not None:
        start, start_source = work_started_at, "payload.work_started_at"
    elif inflight is not None and inflight.started_at is not None:
        start, start_source = inflight.started_at, "in_progress_event"
    elif independent:
        pass                                 # no In Progress event: this ticket has no window of its own
    else:
        previous = [
            t for d in developers if d.appian
            if (t := ledger.last_ready_at(app_uuid, d.appian, exclude_ticket=ticket_id, before=ended_at)) is not None
        ]
        if previous:
            start, start_source = min(previous), "previous_ready_for_test"
        elif pending.baseline is not None:
            start, start_source = pending.baseline, "baseline"
    buf = cfg.window_buffer
    window_lo = start - buf if start else None
    window_hi = ended_at + buf

    # -- changed set (primary) or window (fallback) ------------------------ #
    snapshot = ledger.latest_snapshot(ticket_id, app_uuid)
    changed: dict[str, tuple[datetime | None, datetime | None]] = {}
    if snapshot is not None:
        changed_source = "snapshot"
        changed = await _changed_since(ctx, app_uuid, snapshot)
    elif start is not None:
        changed_source = "window"
        warnings.append({"code": "no_snapshot", "message": "no In Progress snapshot; using the clock window"})
    else:
        changed_source = "none"
        warnings.append({"code": "no_window_start",
                         "message": "no snapshot, In Progress event, previous Ready for Test or baseline: "
                                    "no pending version can be placed in this ticket's work"})

    def in_scope(obj: PendingObject, v: Version) -> bool:
        if v.saved_on is None:
            return False
        if snapshot is not None:
            if obj.source == "cdt":
                return v.saved_on > snapshot.taken_at - TOLERANCE
            entry = changed.get(obj.uuid)
            if entry is None:
                return False
            was = entry[0]
            return was is None or v.saved_on > was + TOLERANCE
        if start is None:
            return False
        return window_lo <= v.saved_on <= window_hi

    # -- other in-flight tickets (window_only signal a) -------------------- #
    others: list[tuple[Any, dict[str, Any] | None]] = []
    if mode == MODE_WINDOW_ONLY:
        for other in ledger.other_in_progress(app_uuid, ticket_id):
            other_changed = None
            other_snap = ledger.latest_snapshot(other.ticket_id, app_uuid)
            if other_snap is not None:
                other_changed = await _changed_since(ctx, app_uuid, other_snap)
            others.append((other, other_changed))

    def claimed_by(uuid: str, token: str | None) -> list[str]:
        return sorted({
            str(c.get("ticket_id")) for c in claims.get(uuid, [])
            if c.get("ticket_id") != ticket_id and str(c.get("token")) == str(token)
        })

    # -- classify ---------------------------------------------------------- #
    objects: list[AttributedObject] = []
    for obj in pending.objects:
        versions: list[AttributedVersion] = []
        overlap_tickets: set[str] = set()
        for v in obj.pending:
            av = AttributedVersion(v.token, v.saved_by, v.saved_on, FOREIGN)
            scoped = in_scope(obj, v)
            claimed = claimed_by(obj.uuid, v.token)
            if scoped and independent:
                av.signals.append("in_window")          # read by the independent-ticket tier rules

            if claimed:
                av.klass, av.reason = CLAIMED, f"claimed by {', '.join(claimed)}"
                av.signals.append("claimed_by_other")
            elif v.saved_by is not None and v.saved_by in system:
                av.klass, av.reason = SYSTEM, f"saved by shared or system account {v.saved_by}"
                av.signals.append("system_account")
            elif mode == MODE_USER_AND_WINDOW:
                if v.saved_by is None:
                    av.klass, av.reason = UNKNOWN, "the save carries no author"
                elif v.saved_by in dev_users and scoped:
                    av.klass, av.reason = MINE, f"saved by {v.saved_by} during this ticket's work"
                elif v.saved_by in dev_users:
                    av.reason = f"saved by {v.saved_by}, but not during this ticket's work"
                    av.signals.append("outside_window")
                else:
                    av.reason = f"saved by {v.saved_by}, who is not a developer on this ticket"
            else:  # window_only: identity is ignored
                if scoped:
                    av.klass, av.reason = MINE, "saved during this ticket's work (identity not used)"
                    here: set[str] = set()
                    for other, other_changed in others:
                        lo_candidates = [t for t in (start, other.started_at) if t is not None]
                        in_window = bool(lo_candidates) and v.saved_on is not None and (
                            max(lo_candidates) - buf <= v.saved_on <= window_hi
                        )
                        both = other_changed is not None and obj.uuid in other_changed and obj.uuid in changed
                        if in_window or both:
                            here.add(other.ticket_id)
                    if here:
                        av.signals.append("overlap")
                        av.reason += f"; another ticket is in progress on it ({', '.join(sorted(here))})"
                        overlap_tickets |= here
                elif v.saved_on is not None and start is not None and v.saved_on > window_hi:
                    av.reason = "saved after this ticket's work window ended"
                    av.signals.append("after_window")
                else:
                    av.reason = "saved before this ticket's work began"
                    av.signals.append("predates_window")
            versions.append(av)

        objects.append(AttributedObject(
            uuid=obj.uuid, name=obj.name, type=obj.type, versions=versions,
            overlap_tickets=sorted(overlap_tickets),
        ))

    return AttributionResult(
        mode=mode, mode_reason=reason, developers=developers, observed_users=sorted(observed),
        window_start=start, window_start_source=start_source, window_end=ended_at,
        buffer_minutes=cfg.window_buffer_minutes, changed_set_source=changed_source,
        snapshot_taken_at=snapshot.taken_at if snapshot else None, changed_count=len(changed),
        objects=objects, warnings=warnings,
    )


# --------------------------------------------------------------------------- #
# Shadow comparison
# --------------------------------------------------------------------------- #
def compare_with_picks(
    pending: PendingResult,
    attribution: AttributionResult,
    picked: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Set today's picks against the evidence, for validation against real history.

    Describes only; it never changes what is picked.
    """
    pending_by = pending.by_uuid()
    attributed = attribution.by_uuid()

    def label(uuid: str, name: str | None) -> dict[str, Any]:
        obj = attributed.get(uuid)
        return {"uuid": uuid, "name": name, "counts": obj.counts if obj else {}, "signals": obj.signals if obj else []}

    picked_and_pending = [label(u, m.get("name")) for u, m in picked.items() if u in pending_by]
    picked_not_pending = [{"uuid": u, "name": m.get("name")} for u, m in picked.items() if u not in pending_by]
    pending_not_picked = [label(o.uuid, o.name) for o in pending.objects if o.uuid not in picked]
    return {
        "picked_and_pending": picked_and_pending,
        "picked_not_pending": picked_not_pending,
        "pending_not_picked": pending_not_picked,
    }
