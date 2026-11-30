"""Reference graph, required precedents and conditional dependents
(object picking v2.1, Phase 4, SHADOW MODE).

Given what the ticket is about (its seeds, and the pending objects the matcher
calls eligible), this works out what v2 would ADD to a package, and why. It never
changes today's picks and it makes only read calls, one at a time.

Two directions:

* **Precedents (what a picked object uses).** A precedent matters only if it is
  itself pending. For each PENDING object Y, `getObjectDependents(Y)` lists what
  references Y; Y is a precedent of X when X appears in that list. The identifiers
  parsed from X's FULL current definition (`picker_diff.full_references`, string
  literals skipped) are a cross-check, and any disagreement is recorded.
  Required precedents are added to a fixed point (cycles are handled), ignore
  expansion depth, and respect `max_objects`: if the cap would drop a required
  object the plan fails loudly with `PrecedentCapExceeded`.
* **Dependents (what uses a picked object), conditionally** (plan 3.6). A dependent
  D of picked X is included only when D is pending and this ticket's change, or X's
  change is breaking and D is pending. A breaking X with a dependent that is not
  pending becomes a review item. Everything else is excluded with a reason.

Special cases go to review instead of the package: groups and folders and objects
outside the application (`required_but_not_packageable`), plug-in smart service
nodes, custom data types (adding one to a package is unverified), and a precedent
that is pending but not this ticket's (a conflict candidate, resolved in Phase 5).

Nothing is invented: every object in a plan exists in the application inventory.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from appian_mcp_client import McpError, McpTimeoutError, McpToolError, McpUnavailableError
from picker_diff import DefinitionFetcher, DiffError, GETTERS, full_references

log = logging.getLogger("appian.graph")

NOT_PACKAGEABLE_TYPES = frozenset({"GROUP", "FOLDER", "KNOWLEDGE_CENTER", "APPLICATION"})
CDT_TYPE = "DATA_TYPE"
MAX_PENDING_DEPENDENT_CALLS = 40
MAX_EDGES_REPORTED = 200


class PrecedentCapExceeded(RuntimeError):
    """Required precedents would not fit in `max_objects`. A plan must never drop one silently."""

    code = "precedent_cap_exceeded"

    def __init__(self, message: str, *, max_objects: int, needed: int, required: list[dict[str, Any]]):
        super().__init__(message)
        self.max_objects = max_objects
        self.needed = needed
        self.required = required

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self), "max_objects": self.max_objects,
                "needed": self.needed, "required": self.required}


@dataclass(frozen=True)
class GraphRules:
    """What the server treats as packageable, passed in so this module does not import it."""

    package_types: frozenset[str]
    blocklist: frozenset[str]
    normalize_type: Callable[[str | None], str | None]
    raw_token: Callable[[str | None], str]
    max_objects: int
    application_uuid: str | None = None


def dependent_rows(result: Any) -> list[dict[str, Any]]:
    """The rows of a `getObjectDependents` answer."""
    if isinstance(result, dict):
        for key in ("dependents", "items", "results"):
            value = result.get(key)
            if isinstance(value, list):
                return [r for r in value if isinstance(r, dict)]
        return []
    return [r for r in result if isinstance(r, dict)] if isinstance(result, list) else []


class DependentsCache:
    """`getObjectDependents`, one call at a time, cached per run by object and version."""

    def __init__(self, ctx: Any):
        self.ctx = ctx
        self._rows: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.calls: list[dict[str, Any]] = []
        self.failures: dict[str, str] = {}

    async def get(self, uuid: str, version: str | None, name: str | None = None) -> list[dict[str, Any]] | None:
        key = (uuid, version or "")
        if key in self._rows:
            self.calls.append({"object": uuid, "name": name, "version": version, "cached": True})
            return self._rows[key]
        if uuid in self.failures:
            return None
        self.calls.append({"object": uuid, "name": name, "version": version, "cached": False})
        try:
            result = await self.ctx.call_dict("getObjectDependents", {"object": uuid})
        except (McpUnavailableError, McpTimeoutError):
            raise
        except (McpToolError, McpError) as exc:
            log.warning("dependents lookup failed for %s: %s", uuid, exc)
            self.failures[uuid] = str(exc)[:300]
            return None
        rows = dependent_rows(result)
        self._rows[key] = rows
        return rows


@dataclass
class GraphData:
    """Everything read from the Dev MCP for one plan."""

    dependents: dict[str, list[dict[str, Any]]] = field(default_factory=dict)   # object -> what references it
    dependents_failed: dict[str, str] = field(default_factory=dict)
    parsed: dict[str, dict[str, Any]] = field(default_factory=dict)             # object -> full_references()
    parse_failed: dict[str, str] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)

    def dependent_uuids(self, uuid: str) -> set[str]:
        return {str(r.get("uuid")) for r in self.dependents.get(uuid, []) if r.get("uuid")}


@dataclass
class V2Plan:
    """What v2 would pick, and why. Recorded only; never applied."""

    base: list[dict[str, Any]] = field(default_factory=list)
    required: list[dict[str, Any]] = field(default_factory=list)
    included_dependents: list[dict[str, Any]] = field(default_factory=list)
    excluded_dependents: list[dict[str, Any]] = field(default_factory=list)
    review_items: list[dict[str, Any]] = field(default_factory=list)
    required_but_not_packageable: list[dict[str, Any]] = field(default_factory=list)
    conflict_candidates: list[dict[str, Any]] = field(default_factory=list)
    final: list[dict[str, Any]] = field(default_factory=list)
    edges: list[dict[str, Any]] = field(default_factory=list)
    disagreements: list[dict[str, Any]] = field(default_factory=list)
    lookup_failures: list[dict[str, Any]] = field(default_factory=list)
    parse_failures: list[dict[str, Any]] = field(default_factory=list)
    comparison: dict[str, Any] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)
    capped: bool = False
    max_objects: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_objects": self.max_objects, "capped": self.capped,
            "base": self.base, "required_precedents": self.required,
            "conditional_dependents": {"included": self.included_dependents, "excluded": self.excluded_dependents},
            "review_items": self.review_items,
            "required_but_not_packageable": self.required_but_not_packageable,
            "conflict_candidates": self.conflict_candidates,
            "final": self.final,
            "graph": {
                "edges": self.edges[:MAX_EDGES_REPORTED], "edge_count": len(self.edges),
                "disagreements": self.disagreements, "dependents_lookup_failures": self.lookup_failures,
                "parse_failures": self.parse_failures, "calls": self.calls,
            },
            "comparison": self.comparison,
        }


def _entry(uuid: str, inventory: Mapping[str, Mapping[str, Any]], **extra: Any) -> dict[str, Any]:
    meta = inventory.get(uuid, {})
    return {"uuid": uuid, "name": meta.get("name"), "type": meta.get("type"), **extra}


class Planner:
    """The decisions, as pure functions over the data that was read."""

    def __init__(
        self, *, graph: GraphData, pending: Mapping[str, Any], classes: Mapping[str, list[str]],
        summaries: Mapping[str, Any], inventory: Mapping[str, Mapping[str, Any]], rules: GraphRules,
    ):
        self.graph, self.pending, self.classes, self.summaries = graph, pending, classes, summaries
        self.inventory, self.rules = inventory, rules
        self.plan = V2Plan(max_objects=rules.max_objects)
        self.members: dict[str, dict[str, Any]] = {}
        self._seen_review: set[tuple[str, str, str]] = set()

    # -- facts ------------------------------------------------------------- #
    def name(self, uuid: str) -> str:
        return str(self.inventory.get(uuid, {}).get("name") or uuid)

    def type_of(self, uuid: str) -> str | None:
        return self.inventory.get(uuid, {}).get("type")

    def attribution_of(self, uuid: str) -> str:
        """`mine` (some save is this ticket's), `not_mine`, or `unknown` (no attribution)."""
        klasses = [k for k in self.classes.get(uuid, []) if k]
        if not klasses or all(k == "unknown" for k in klasses):
            return "unknown"
        return "mine" if "mine" in klasses else "not_mine"

    def is_breaking(self, uuid: str) -> bool:
        s = self.summaries.get(uuid)
        return bool(s is not None and s.is_breaking)

    def precedents_of(self, x: str) -> list[str]:
        """Pending objects that X uses: X is in their dependents (or, where the
        dependents lookup failed, the parsed definition of X names them)."""
        out: list[str] = []
        for y in self.pending:
            if y == x:
                continue
            if y in self.graph.dependents:
                if x in self.graph.dependent_uuids(y):
                    out.append(y)
            elif y in self.graph.dependents_failed and y in set(self.graph.parsed.get(x, {}).get("uuids", [])):
                out.append(y)
        return out

    def _review(self, kind: str, x: str | None, y: str | None, reason: str, **extra: Any) -> None:
        key = (kind, str(x), str(y))
        if key in self._seen_review:
            return
        self._seen_review.add(key)
        self.plan.review_items.append({
            "kind": kind, "object": _entry(y, self.inventory) if y else None,
            "related_to": _entry(x, self.inventory) if x else None, "reason": reason, **extra})

    # -- base -------------------------------------------------------------- #
    def add_base(self, uuid: str, why: str) -> None:
        if uuid in self.members or uuid not in self.inventory:
            return
        row = _entry(uuid, self.inventory, origin="seed" if why == "seed" else "inferred", reason=why)
        self.members[uuid] = row
        self.plan.base.append(row)

    # -- required precedents, to a fixed point ----------------------------- #
    def close_precedents(self, start: list[str]) -> list[str]:
        """Add every pending precedent of the given objects, and of what that adds. Returns what was added."""
        added: list[str] = []
        queue = list(start)
        classified: set[str] = set()
        while queue:
            x = queue.pop(0)
            for y in self.precedents_of(x):
                if y in classified and y not in self.members:
                    continue
                if y in self.members:
                    self._note_required_by(y, x)
                    continue
                classified.add(y)
                if self._admit_precedent(y, x):
                    added.append(y)
                    queue.append(y)
        return added

    def _note_required_by(self, y: str, x: str) -> None:
        # Also for an object that is already picked (a seed or an eligible match): it is still
        # something X needs, which the tiers use as corroboration.
        for row in self.plan.required + self.plan.base:
            if row["uuid"] == y:
                names = row.setdefault("required_by", [])
                uuids = row.setdefault("required_by_uuids", [])
                if self.name(x) not in names:
                    names.append(self.name(x))
                if x not in uuids:
                    uuids.append(x)

    def _admit_precedent(self, y: str, x: str) -> bool:
        ytype = self.type_of(y)
        pend = self.pending.get(y)
        if ytype in NOT_PACKAGEABLE_TYPES:
            self.plan.required_but_not_packageable.append(_entry(
                y, self.inventory, required_by=self.name(x), required_by_uuid=x, kind=str(ytype).lower(),
                reason=f"{self.name(x)} needs this {str(ytype).lower()}, which a package does not carry"))
            return False
        if ytype == CDT_TYPE or getattr(pend, "source", None) == "cdt":
            self._review("cdt_precedent", x, y,
                         "a custom data type is required, but adding one to a package is unverified; review by hand")
            return False
        if ytype not in self.rules.package_types:
            self.plan.required_but_not_packageable.append(_entry(
                y, self.inventory, required_by=self.name(x), required_by_uuid=x, kind="not_a_package_type",
                reason=f"{ytype} is not a package object type"))
            return False
        attribution = self.attribution_of(y)
        if attribution == "not_mine":
            self.plan.conflict_candidates.append(_entry(
                y, self.inventory, required_by=self.name(x), required_by_uuid=x, classes=sorted(set(self.classes.get(y, []))),
                reason=f"required by {self.name(x)}, but every pending version is someone else's or already claimed: "
                       "a conflict, resolved in Phase 5"))
            return False
        note = {"unknown": " (attribution unavailable)", "mine": ""}[attribution]
        mixed = attribution == "mine" and any(k != "mine" for k in self.classes.get(y, []))
        row = _entry(y, self.inventory, origin="dependent", depth=0,
                     reason=f"required by {self.name(x)}{note}", required_by=[self.name(x)],
                     required_by_uuids=[x], attribution=attribution)
        if mixed:
            row["note"] = "also has saves that are not this ticket's"
            self.plan.conflict_candidates.append(_entry(
                y, self.inventory, required_by=self.name(x), classes=sorted(set(self.classes.get(y, []))),
                included=True, reason="included, but it also holds saves that are not this ticket's"))
        self.members[y] = row
        self.plan.required.append(row)
        return True

    def check_cap(self) -> None:
        needed = len(self.members)
        if needed > self.rules.max_objects:
            required = [{"uuid": r["uuid"], "name": r["name"], "required_by": r["required_by"]} for r in self.plan.required]
            raise PrecedentCapExceeded(
                f"v2 needs {needed} objects ({len(self.plan.base)} picked and {len(self.plan.required)} required "
                f"precedents) but max_objects is {self.rules.max_objects}; refusing to drop a required object. "
                "Raise max_objects or split the work.",
                max_objects=self.rules.max_objects, needed=needed, required=required)

    # -- conditional dependents (plan 3.6) --------------------------------- #
    def dependents_of(self, x: str) -> dict[str, dict[str, Any]]:
        """Distinct dependents of X that could be picked: in this application, a package type, not structural."""
        out: dict[str, dict[str, Any]] = {}
        for row in self.graph.dependents.get(x, []):
            d = str(row.get("uuid") or "")
            if not d or d == x or d in out or d == self.rules.application_uuid:
                continue
            if self.rules.raw_token(row.get("type")) in self.rules.blocklist:
                continue
            if d not in self.inventory:
                continue                                        # another application
            dtype = self.rules.normalize_type(row.get("type")) or self.inventory[d].get("type")
            if dtype not in self.rules.package_types:
                continue
            out[d] = row
        return out

    def decide_dependents(self, picked: list[str]) -> list[str]:
        added: list[str] = []
        for x in picked:
            if x not in self.graph.dependents:
                if x in self.graph.dependents_failed:
                    self._review("dependents_unavailable", None, x,
                                 f"dependents of {self.name(x)} could not be read, so what uses it is unknown",
                                 error=self.graph.dependents_failed[x])
                continue
            breaking = self.is_breaking(x)
            x_has_change = x in self.pending
            for d in self.dependents_of(x):
                if d in self.members:
                    continue
                d_pending = d in self.pending
                attribution = self.attribution_of(d) if d_pending else None
                dtype = self.type_of(d)
                if dtype == CDT_TYPE:
                    self._review("cdt_dependent", x, d, "a custom data type depends on this object; adding one to a "
                                 "package is unverified; review by hand")
                    continue
                if d_pending and attribution == "mine":
                    self._include(x, d, f"dependent of {self.name(x)}; pending and changed in this work", added)
                elif d_pending and breaking:
                    if attribution == "unknown":
                        self._include(x, d, f"dependent of {self.name(x)}, whose change is breaking; pending "
                                            "(attribution unavailable)", added)
                    else:
                        self.plan.conflict_candidates.append(_entry(
                            d, self.inventory, required_by=self.name(x), classes=sorted(set(self.classes.get(d, []))),
                            reason=f"dependent of {self.name(x)}, whose change is breaking, and pending, but not this "
                                   "ticket's: a conflict, resolved in Phase 5"))
                elif d_pending:
                    self._exclude(x, d, "dependent pending, but " + (
                        "attribution is unavailable" if attribution == "unknown" else "not this ticket's change")
                        + ", and the change is additive")
                elif breaking:
                    self._review("breaking_change_dependent_unchanged", x, d,
                                 f"{self.name(x)} changed in a breaking way (" + "; ".join(
                                     getattr(self.summaries.get(x), "breaking_reasons", []) or ["details unavailable"]) +
                                 f") and {self.name(d)} uses it but has not changed")
                else:
                    self._exclude(x, d, "dependent unchanged, additive change" if x_has_change
                                  else "dependent unchanged: the seed itself has no pending change")
        return added

    def _include(self, x: str, d: str, reason: str, added: list[str]) -> None:
        if len(self.members) >= self.rules.max_objects:
            self.plan.capped = True
            self._exclude(x, d, f"over max_objects={self.rules.max_objects}")
            return
        row = _entry(d, self.inventory, origin="dependent", depth=1, reason=reason, dependent_of=self.name(x),
                     dependent_of_uuid=x)
        self.members[d] = row
        self.plan.included_dependents.append(row)
        added.append(d)

    def _exclude(self, x: str, d: str, reason: str) -> None:
        self.plan.excluded_dependents.append(_entry(d, self.inventory, dependent_of=self.name(x), dependent_of_uuid=x,
                                                    reason=reason))

    # -- the cross-check ---------------------------------------------------- #
    def cross_check(self, candidates: list[str]) -> None:
        for x in candidates:
            parsed = self.graph.parsed.get(x)
            if parsed is None:
                continue
            parsed_set = set(parsed["uuids"])
            for y in self.pending:
                if y == x or y not in self.graph.dependents:
                    continue
                dep = x in self.graph.dependent_uuids(y)
                par = y in parsed_set
                if dep != par:
                    self.plan.disagreements.append({
                        "x": _entry(x, self.inventory), "y": _entry(y, self.inventory),
                        "dependents_say": dep, "parsed_definition_says": par,
                        "note": ("getObjectDependents lists it, but the parsed definition does not name it"
                                 if dep else "the parsed definition names it, but getObjectDependents does not list it")})
            for u in parsed.get("unresolved", []):
                if u["kind"] == "recordType":
                    self.plan.required_but_not_packageable.append({
                        "uuid": u.get("ref"), "name": u.get("name"), "type": "RECORD_TYPE", "kind": "outside_application",
                        "required_by": self.name(x), "required_by_uuid": x,
                        "reason": f"{self.name(x)} references a record type that is not in this application"})
            for node in parsed.get("plugin_nodes", []):
                self.plan.required_but_not_packageable.append({
                    "uuid": node.get("uuid"), "name": node.get("name"), "type": node.get("type"),
                    "kind": "plugin_smart_service", "required_by": self.name(x), "required_by_uuid": x,
                    "reason": f"{self.name(x)} uses the plug-in smart service {node.get('type')}; the target needs the plug-in"})

    def collect_edges(self) -> None:
        picked = set(self.members)
        for y in self.pending:
            for x in sorted(self.graph.dependent_uuids(y)):
                if x in self.inventory and (x in picked or y in picked):
                    parsed = self.graph.parsed.get(x)
                    self.plan.edges.append({
                        "x": self.name(x), "uses": self.name(y), "x_uuid": x, "y_uuid": y,
                        "sources": ["dependents"] + (["parsed"] if parsed and y in parsed["uuids"] else [])})


def compare_with_today(plan: V2Plan, today: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Today's expansion against v2, with a reason for every difference."""
    v2 = {row["uuid"]: row for row in plan.final}
    excluded = {row["uuid"]: row["reason"] for row in plan.excluded_dependents}
    both = [{"uuid": u, "name": r.get("name"), "today": today[u].get("reason") or today[u].get("origin"),
             "v2": r.get("reason")} for u, r in v2.items() if u in today]
    today_only = []
    for u, t in today.items():
        if u in v2:
            continue
        if u in excluded:
            why = f"v2 excludes it: {excluded[u]}"
        else:
            why = "v2 does not pick it: it is not pending or required, and nothing breaking points at it"
        today_only.append({"uuid": u, "name": t.get("name"), "today": t.get("reason") or t.get("origin"), "v2": why})
    v2_only = [{"uuid": u, "name": r.get("name"), "origin": r.get("origin"), "v2": r.get("reason")}
               for u, r in v2.items() if u not in today]
    return {"today": len(today), "v2": len(v2), "both": both, "today_only": today_only, "v2_only": v2_only}


async def build_v2_plan(
    ctx: Any,
    fetcher: DefinitionFetcher,
    *,
    pending: Any,                              # a PendingResult
    inventory: Mapping[str, Mapping[str, Any]],
    seeds: Mapping[str, str],                  # uuid -> why (today's seeds)
    eligible: Mapping[str, str],               # uuid -> why (the matcher's eligible objects)
    classes: Mapping[str, list[str]],          # uuid -> attribution class of each pending version
    summaries: Mapping[str, Any],              # uuid -> primary ChangeSummary
    today: Mapping[str, Mapping[str, Any]],    # uuid -> today's SelectedObject as a dict
    rules: GraphRules,
) -> V2Plan:
    """Read the graph (sequentially) and decide. Raises `PrecedentCapExceeded` when a required object cannot fit."""
    pending_by = {o.uuid: o for o in pending.objects}
    data = GraphData()
    cache = DependentsCache(ctx)

    # 1. Dependents of every PENDING object, once each, in order.
    for obj in pending.objects[:MAX_PENDING_DEPENDENT_CALLS]:
        version = obj.ledger_token or (obj.pending[0].token if obj.pending else None)
        rows = await cache.get(obj.uuid, version, obj.name)
        if rows is None:
            data.dependents_failed[obj.uuid] = cache.failures.get(obj.uuid, "unknown error")
        else:
            data.dependents[obj.uuid] = rows

    planner = Planner(graph=data, pending=pending_by, classes=classes, summaries=summaries,
                      inventory=inventory, rules=rules)
    for uuid, why in seeds.items():
        planner.add_base(uuid, "seed")
    for uuid, why in eligible.items():
        planner.add_base(uuid, f"auto-eligible: {why}")
    base = list(planner.members)

    # 2. The cross-check: identifiers parsed from the FULL current definition of each candidate.
    for uuid in base:
        obj_type = inventory.get(uuid, {}).get("type")
        if obj_type not in GETTERS:
            continue
        pend = pending_by.get(uuid)
        version = None if pend is None or pend.never_published else pend.ledger_token
        try:
            definition = await fetcher.fetch(obj_type, uuid, version)
            data.parsed[uuid] = full_references(obj_type, definition, inventory)
        except (McpUnavailableError, McpTimeoutError):
            raise
        except (McpToolError, McpError, DiffError) as exc:
            data.parse_failed[uuid] = str(exc)[:300]
    planner.cross_check(base)

    # 3. Required precedents, to a fixed point; the cap is checked before anything else is added.
    planner.close_precedents(base)
    planner.check_cap()

    # 4. Conditional dependents of everything picked. A picked object that is not pending has
    #    no cached dependents yet; read them now.
    for uuid in list(planner.members):
        if uuid not in data.dependents and uuid not in data.dependents_failed:
            rows = await cache.get(uuid, None, planner.name(uuid))
            if rows is None:
                data.dependents_failed[uuid] = cache.failures.get(uuid, "unknown error")
            else:
                data.dependents[uuid] = rows
    added = planner.decide_dependents(list(planner.members))

    # 5. What an included dependent itself needs (its pending precedents), then the cap again.
    if added:
        planner.close_precedents(added)
        planner.check_cap()

    plan = planner.plan
    plan.final = list(planner.members.values())
    plan.lookup_failures = [{"uuid": u, "name": planner.name(u), "error": e} for u, e in data.dependents_failed.items()]
    plan.parse_failures = [{"uuid": u, "name": planner.name(u), "error": e} for u, e in data.parse_failed.items()]
    planner.collect_edges()
    plan.calls = cache.calls
    plan.comparison = compare_with_today(plan, today)
    return plan
