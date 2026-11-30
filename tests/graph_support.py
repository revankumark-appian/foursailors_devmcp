"""Helpers for the Phase 4 tests: pending objects, dependents and plan rules, on Project Tracker."""

from __future__ import annotations

from typing import Any

import appian_webhook_server as a
from diff_fixtures import diff_hub, diff_world
from evidence_support import ADMIN, ctx_for, dt
from picker_diff import ChangeSummary, DefinitionFetcher
from picker_evidence import PendingObject, PendingResult, Version
from picker_graph import GraphRules, build_v2_plan
from picking_support import PT_APP_UUID, pt_inventory

APP_ROW = {"uuid": PT_APP_UUID, "type": "APPLICATION", "name": "Project Tracker", "breadcrumb": "Application"}


def row(uuid: str, type_: str, name: str, breadcrumb: str = "Interface Definition > Line: 1") -> dict[str, Any]:
    return {"uuid": uuid, "type": type_, "name": name, "breadcrumb": breadcrumb}


def pend(uuid: str, name: str, type_: str, token: str | None = "1", previous: str | None = None, *,
         source: str = "versions", never_published: bool = False) -> PendingObject:
    version = Version(token, False, ADMIN, dt("2026-11-24T12:00:00Z"))
    return PendingObject(uuid=uuid, name=name, type=type_, source=source, basis="baseline", pending=[version],
                         ledger_token=token, previous_token=previous, never_published=never_published)


def pending_of(*objects: PendingObject) -> PendingResult:
    result = PendingResult(app_uuid=PT_APP_UUID, env="target", baseline=None, baseline_source=None, scan_from_date=None)
    result.objects = list(objects)
    return result


def summary(uuid: str, name: str, type_: str, *, breaking: bool = False, reasons: list[str] | None = None) -> ChangeSummary:
    return ChangeSummary(uuid=uuid, name=name, type=type_, is_breaking=breaking, breaking_reasons=reasons or [],
                         summary_text="breaking change" if breaking else "additive change")


def rules(max_objects: int = 40) -> GraphRules:
    return GraphRules(
        package_types=frozenset(a.PACKAGE_OBJECT_TYPES), blocklist=frozenset(a.EXPANSION_TYPE_BLOCKLIST),
        normalize_type=a.normalize_object_type, raw_token=a.raw_type_token, max_objects=max_objects,
        application_uuid=PT_APP_UUID)


def dependents_hub(world, deps: dict[str, Any], **overrides: Any):
    """A hub whose `getObjectDependents` answers from `deps` (rows, or an exception to raise).
    An object with no entry has only the application row, as the real tool answers."""
    def answer(args: dict[str, Any]) -> Any:
        value = deps.get(args["object"], [APP_ROW])
        if isinstance(value, BaseException):
            raise value
        return {"object": args["object"], "dependents": value, "totalCount": len(value)}

    return diff_hub(world, **{"getObjectDependents": answer, **overrides})


async def plan_for(
    tmp_path, *, pending: PendingResult, deps: dict[str, Any], seeds: dict[str, str] | None = None,
    eligible: dict[str, str] | None = None, classes: dict[str, list[str]] | None = None,
    summaries: dict[str, ChangeSummary] | None = None, today: dict[str, dict[str, Any]] | None = None,
    inventory: dict[str, dict[str, Any]] | None = None, world=None, max_objects: int = 40, **hub_overrides: Any,
):
    """Run `build_v2_plan` against a scripted hub. Returns `(plan, hub)`."""
    world = world or diff_world()
    hub = dependents_hub(world, deps, **hub_overrides)
    ctx = ctx_for(hub)
    plan = await build_v2_plan(
        ctx, DefinitionFetcher(ctx, tmp_path / "defs"), pending=pending, inventory=inventory or pt_inventory(),
        seeds=seeds or {}, eligible=eligible or {},
        classes=classes if classes is not None else {o.uuid: ["mine"] for o in pending.objects},
        summaries=summaries or {}, today=today or {}, rules=rules(max_objects))
    return plan, hub


def names(rows: list[dict[str, Any]]) -> list[str]:
    return [r.get("name") or r.get("uuid") for r in rows]
