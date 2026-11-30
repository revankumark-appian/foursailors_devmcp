"""Read-only contract check for the Dev MCP shapes the picker depends on.

Run it before and after any Dev MCP plugin upgrade (the plugin stays pinned at
26.6.110 until it passes on the new version):

    uv run python scripts/devmcp_contract_check.py            # human summary
    uv run python scripts/devmcp_contract_check.py --json     # machine readable

Exit code 0: every check passed or was skipped. 1: at least one check failed.
2: the Dev MCP could not be reached (nothing was checked).

Opt-in and read-only:

* It only calls tools whose names start with `get` or `list`; anything else is
  refused before it reaches the MCP (see `_ReadOnlyCall`).
* It creates, updates and deletes nothing, and runs no export or inspection.
* It discovers objects from the applications on the site instead of hard-coding
  UUIDs, so it runs against any environment. A check that finds nothing to
  probe (no custom data types, no process model with a draft) is SKIPPED.
* It prints names and statuses only. Configuration and credentials are never read
  into the output.

The probes are the Phase 2 spikes (docs/object-picking/spike-findings.md), plus
the Phase 1 loader check: for every application, each object type's
`listApplicationObjects` total must equal the number of objects the picker's
inventory loader actually loads.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import appian_webhook_server as server  # noqa: E402  (the loader under test)
from appian_mcp_client import McpError, McpToolError, require_dict  # noqa: E402

CallFn = Callable[[str, dict[str, Any]], Awaitable[Any]]

PASS, FAIL, SKIP = "pass", "fail", "skip"
SYSTEM_APP = "SYSTEM_APPLICATIONS_HOME"
LIST_OBJECTS_KEYS = {"uuid", "name", "type", "lastModifiedBy", "lastModifiedOn"}
VERSION_KEYS = {"version", "isCurrent", "isDraft", "name", "description", "savedBy", "savedOn"}
DEPENDENT_KEYS = {"uuid", "type", "name", "breadcrumb"}
VERSIONED_GETTERS = {
    "INTERFACE": "getInterface",
    "EXPRESSION_RULE": "getExpressionRule",
    "RECORD_TYPE": "getRecordType",
    "PROCESS_MODEL": "getProcessModel",
    "CONSTANT": "getConstant",
    "INTEGRATION": "getIntegration",
    "WEB_API": "getWebApi",
}


@dataclass
class CheckResult:
    name: str
    status: str
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


@dataclass
class _Probe:
    call: CallFn
    apps: list[dict[str, Any]] = field(default_factory=list)
    listings: dict[str, dict[str, Any]] = field(default_factory=dict)
    inventories: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    versions: dict[str, dict[str, Any]] = field(default_factory=dict)

    async def object_versions(self, uuid: str) -> dict[str, Any]:
        if uuid not in self.versions:
            self.versions[uuid] = await self.call("listObjectVersions", {"uuid": uuid, "limit": 50, "offset": 0})
        return self.versions[uuid]

    def objects_of(self, *types: str) -> list[tuple[str, str, dict[str, Any]]]:
        """(app uuid, object uuid, meta) for every inventory object of these types."""
        return [
            (app, uuid, meta)
            for app, inv in self.inventories.items()
            for uuid, meta in inv.items()
            if meta.get("type") in types
        ]


def _read_only(call: CallFn) -> CallFn:
    """Refuse anything that is not a get* or list* tool, and require an object back.

    Every tool this check calls answers with a JSON object. The Dev MCP reports
    some failures as plain text (a rejected date filter, "No version history
    available for ..."), so the shared `require_dict` turns any non-object answer
    into McpUnexpectedResponseError, a McpToolError.
    """

    async def guarded(tool: str, args: dict[str, Any]) -> Any:
        if not tool.startswith(("get", "list")):
            raise PermissionError(f"contract check is read-only; refused {tool!r}")
        return require_dict(await call(tool, args), tool=tool)

    return guarded


# --------------------------------------------------------------------------- #
# Checks. Each returns CheckResults and never raises.
# --------------------------------------------------------------------------- #
async def _check_applications(p: _Probe) -> list[CheckResult]:
    page = await p.call("listApplications", {"limit": 100})
    rows = page.get("items") if isinstance(page, dict) else None
    if not isinstance(rows, list):
        return [CheckResult("listApplications.shape", FAIL, "no items list")]
    p.apps = [r for r in rows if isinstance(r, dict) and r.get("uuid") and r["uuid"] != SYSTEM_APP]
    if not p.apps:
        return [CheckResult("listApplications.shape", SKIP, "no applications besides Home")]
    return [CheckResult("listApplications.shape", PASS, f"{len(p.apps)} application(s)")]


async def _check_inventory_totals(p: _Probe) -> list[CheckResult]:
    """Each type's listApplicationObjects total must equal the loaded count."""
    out: list[CheckResult] = []
    for app in p.apps:
        uuid, name = str(app["uuid"]), app.get("name") or app["uuid"]
        label = f"inventory.total_equals_loaded[{name}]"
        listing = await p.call(
            "listApplicationObjects", {"appUuid": uuid, "objectTypes": list(server.APP_INVENTORY_KEYS)}
        )
        p.listings[uuid] = listing
        inventory, issues = await server.load_app_inventory(p.call, uuid)
        p.inventories[uuid] = inventory
        loaded = Counter(m.get("type") for m in inventory.values())
        mismatches: list[str] = []
        for key, obj_type in server.APP_INVENTORY_KEYS.items():
            bucket = listing.get(key) if isinstance(listing, dict) else None
            if not isinstance(bucket, dict):
                continue
            total = bucket.get("total")
            if isinstance(total, int) and total != loaded.get(obj_type, 0):
                mismatches.append(f"{key}: total {total} but loaded {loaded.get(obj_type, 0)}")
        problems = mismatches + [f"{i['bucket']}: {i['problem']}" for i in issues]
        out.append(CheckResult(label, FAIL if problems else PASS, "; ".join(problems) or f"{sum(loaded.values())} objects"))
    return out or [CheckResult("inventory.total_equals_loaded", SKIP, "no applications")]


async def _check_list_objects(p: _Probe) -> list[CheckResult]:
    if not p.apps:
        return [CheckResult("listObjects", SKIP, "no applications")]
    app = str(p.apps[0]["uuid"])
    results: list[CheckResult] = []

    page = await p.call("listObjects", {"appUuid": app, "limit": 100, "offset": 0})
    items = page.get("items") if isinstance(page, dict) else None
    if not isinstance(items, list) or not items:
        return [CheckResult("listObjects.shape", SKIP, "the first application has no objects")]
    missing = LIST_OBJECTS_KEYS - set(items[0])
    results.append(CheckResult("listObjects.shape", FAIL if missing else PASS,
                               f"missing keys {sorted(missing)}" if missing else "uuid, name, type, lastModifiedBy, lastModifiedOn"))
    capped = page.get("limit") == 50 and len(items) <= 50
    results.append(CheckResult("listObjects.page_cap_50", PASS if capped else FAIL,
                               f"asked 100, got limit={page.get('limit')} with {len(items)} item(s)"))

    stamp = str(items[0].get("lastModifiedOn") or "")
    try:
        await p.call("listObjects", {"appUuid": app, "limit": 1, "lastModifiedFrom": "2026-11-24T00:00:00Z"})
        results.append(CheckResult("listObjects.date_only_filter", FAIL, "a full timestamp was accepted; the plan assumes date-only"))
    except McpToolError as exc:
        # Rejected either through the MCP error flag or, as on 26.6.110, as a
        # plain-text answer that require_dict raises. Both count as rejected.
        ok = "yyyy-mm-dd" in str(exc).lower()
        how = "as plain text" if getattr(exc, "body", None) is not None else "as a tool error"
        results.append(CheckResult("listObjects.date_only_filter", PASS if ok else FAIL,
                                   f"a timestamp is rejected ({how})" if ok else f"rejected with an unexpected message: {str(exc)[:120]}"))
    try:
        dated = await p.call("listObjects", {"appUuid": app, "limit": 1, "lastModifiedFrom": stamp[:10] or "2000-01-01"})
        results.append(CheckResult("listObjects.date_filter_accepted", PASS if "items" in dated else FAIL, "yyyy-MM-dd accepted"))
    except McpError as exc:
        results.append(CheckResult("listObjects.date_filter_accepted", FAIL, str(exc)[:160]))

    user = next((i.get("lastModifiedBy") for i in items if i.get("lastModifiedBy")), None)
    if not user or user.swapcase() == user:
        results.append(CheckResult("listObjects.last_modified_by_case_sensitive", SKIP, "no user name with letters to flip"))
    else:
        exact = await p.call("listObjects", {"appUuid": app, "limit": 1, "lastModifiedBy": [user]})
        flipped = await p.call("listObjects", {"appUuid": app, "limit": 1, "lastModifiedBy": [user.swapcase()]})
        ok = exact.get("total", 0) > 0 and flipped.get("total", 0) == 0
        results.append(CheckResult("listObjects.last_modified_by_case_sensitive", PASS if ok else FAIL,
                                   "exact case matches, flipped case does not" if ok else
                                   f"exact total={exact.get('total')}, flipped total={flipped.get('total')}"))
    return results


async def _check_versions(p: _Probe) -> list[CheckResult]:
    candidates = p.objects_of("INTERFACE", "EXPRESSION_RULE", "RECORD_TYPE", "PROCESS_MODEL", "CONSTANT")
    if not candidates:
        return [CheckResult("listObjectVersions.shape", SKIP, "no versioned objects")]
    _, uuid, meta = candidates[0]
    page = await p.object_versions(uuid)
    rows = page.get("versions") if isinstance(page, dict) else None
    if not isinstance(rows, list) or not rows:
        return [CheckResult("listObjectVersions.shape", FAIL, "no versions list")]
    missing = VERSION_KEYS - set(rows[0])
    paging = {"total", "limit", "offset"} - set(page)
    problems = ([f"version keys missing {sorted(missing)}"] if missing else []) + \
               ([f"paging keys missing {sorted(paging)}"] if paging else []) + \
               ([] if rows[0].get("isCurrent") else ["the first entry is not the current version (not newest first)"])
    return [CheckResult("listObjectVersions.shape", FAIL if problems else PASS, "; ".join(problems) or meta.get("name") or uuid)]


async def _check_pm_draft(p: _Probe) -> list[CheckResult]:
    for _, uuid, meta in p.objects_of("PROCESS_MODEL"):
        rows = (await p.object_versions(uuid)).get("versions") or []
        drafts = [r for r in rows if r.get("isDraft")]
        if drafts:
            bad = [r for r in drafts if r.get("version") != ""]
            return [CheckResult("processModel.draft_shape", FAIL if bad else PASS,
                                "a draft has a non-empty version token" if bad else f"{meta.get('name')}: draft has version ''")]
    return [CheckResult("processModel.draft_shape", SKIP, "no process model with an unpublished draft")]


async def _check_versioned_getters(p: _Probe) -> list[CheckResult]:
    results: list[CheckResult] = []
    for obj_type, getter in VERSIONED_GETTERS.items():
        for _, uuid, meta in p.objects_of(obj_type):
            rows = [r for r in ((await p.object_versions(uuid)).get("versions") or []) if not r.get("isDraft")]
            if len(rows) < 2:
                continue
            old = rows[-1]["version"]
            data = await p.call(getter, {"uuid": uuid, "version": old})
            ok = isinstance(data, dict) and str(data.get("versionId")) == str(old)
            results.append(CheckResult(f"{getter}.version_argument", PASS if ok else FAIL,
                                       f"{meta.get('name')}: version {old} returned versionId {data.get('versionId') if isinstance(data, dict) else '?'}"))
            if obj_type == "RECORD_TYPE" and ok:
                missing = {"fields", "listColumns"} - set(data)
                results.append(CheckResult("getRecordType.version_keys", FAIL if missing else PASS,
                                           f"missing {sorted(missing)}" if missing else "fields, listColumns"))
            break
        else:
            results.append(CheckResult(f"{getter}.version_argument", SKIP, f"no {obj_type} with two published versions"))

    # An empty expression writes no file and returns no expressionFilePath.
    for _, uuid, meta in p.objects_of("INTERFACE", "EXPRESSION_RULE"):
        getter = VERSIONED_GETTERS[meta["type"]]
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "body.sail"
            data = await p.call(getter, {"uuid": uuid, "expressionFilePath": str(target)})
            wrote = target.exists() and target.stat().st_size > 0
            has_key = isinstance(data, dict) and "expressionFilePath" in data
            ok = wrote == has_key
            results.append(CheckResult("expressionFilePath.empty_body_writes_no_file", PASS if ok else FAIL,
                                       f"{meta.get('name')}: key present={has_key}, file written={wrote}"))
        break
    else:
        results.append(CheckResult("expressionFilePath.empty_body_writes_no_file", SKIP, "no interface or rule"))
    return results


async def _check_dependents(p: _Probe) -> list[CheckResult]:
    candidates = p.objects_of("RECORD_TYPE", "INTERFACE", "EXPRESSION_RULE", "CONSTANT")
    if not candidates:
        return [CheckResult("getObjectDependents.shape", SKIP, "no objects")]
    for app, uuid, meta in candidates:
        data = await p.call("getObjectDependents", {"object": uuid})
        rows = data.get("dependents") if isinstance(data, dict) else None
        if not isinstance(rows, list) or "totalCount" not in data:
            return [CheckResult("getObjectDependents.shape", FAIL, "no dependents list or totalCount")]
        if rows:
            missing = DEPENDENT_KEYS - set(rows[0])
            has_app = any(r.get("type") == "APPLICATION" for r in rows)
            problems = ([f"missing {sorted(missing)}"] if missing else []) + ([] if has_app else ["no APPLICATION row"])
            return [CheckResult("getObjectDependents.shape", FAIL if problems else PASS,
                                "; ".join(problems) or f"{meta.get('name')}: {len(rows)} row(s)")]
    return [CheckResult("getObjectDependents.shape", SKIP, "no object has dependents")]


async def _check_cdts(p: _Probe) -> list[CheckResult]:
    for app in p.apps:
        page = await p.call("listApplicationCustomDataTypes", {"appUuid": str(app["uuid"]), "limit": 5, "offset": 0})
        rows = page.get("items") if isinstance(page, dict) else None
        if not rows:
            continue
        first = rows[0]
        problems = ([] if first.get("typeReference") else ["no typeReference"]) + (["has a uuid"] if first.get("uuid") else [])
        out = [CheckResult("customDataType.list_item_keyed_by_typeReference", FAIL if problems else PASS,
                           "; ".join(problems) or "typeReference present, no uuid")]
        data = await p.call("getCustomDataType", {"typeReference": first.get("typeReference")})
        missing = {"versionId", "lastModifiedAt"} - set(data if isinstance(data, dict) else {})
        out.append(CheckResult("getCustomDataType.version_fields", FAIL if missing else PASS,
                               f"missing {sorted(missing)}" if missing else "versionId, lastModifiedAt"))
        try:
            await p.call("listObjectVersions", {"uuid": first["typeReference"]})
            out.append(CheckResult("customDataType.has_no_version_history", FAIL, "a CDT now has version history; revisit plan 3.1"))
        except McpToolError:
            out.append(CheckResult("customDataType.has_no_version_history", PASS, "listObjectVersions refuses a CDT"))
        return out
    return [CheckResult("customDataType.shapes", SKIP, "no application has a custom data type")]


async def _check_paging_tools(p: _Probe) -> list[CheckResult]:
    """The type-specific list tools used to page truncated inventory buckets."""
    if not p.apps:
        return [CheckResult("typeListTools.paging_shape", SKIP, "no applications")]
    app = str(p.apps[0]["uuid"])
    listing = p.listings.get(app, {})
    out: list[CheckResult] = []
    for key, tool in server.APP_INVENTORY_LIST_TOOLS.items():
        bucket = listing.get(key)
        if not isinstance(bucket, dict) or not bucket.get("total"):
            continue
        page = await p.call(tool, {"appUuid": app, "limit": 1, "offset": 0})
        missing = {"items", "total", "limit", "offset"} - set(page if isinstance(page, dict) else {})
        out.append(CheckResult(f"{tool}.paging_shape", FAIL if missing else PASS,
                               f"missing {sorted(missing)}" if missing else "items, total, limit, offset"))
    return out or [CheckResult("typeListTools.paging_shape", SKIP, "the first application has no objects of those types")]


CHECKS: tuple[Callable[[_Probe], Awaitable[list[CheckResult]]], ...] = (
    _check_applications,
    _check_inventory_totals,
    _check_list_objects,
    _check_versions,
    _check_pm_draft,
    _check_versioned_getters,
    _check_dependents,
    _check_cdts,
    _check_paging_tools,
)


async def run_checks(call: CallFn) -> list[CheckResult]:
    """Run every check through a read-only call. One failing check never stops the rest."""
    probe = _Probe(call=_read_only(call))
    results: list[CheckResult] = []
    for check in CHECKS:
        try:
            results.extend(await check(probe))
        except Exception as exc:  # noqa: BLE001 - a broken probe is a failed check, not a crash
            results.append(CheckResult(check.__name__.removeprefix("_check_"), FAIL, f"{type(exc).__name__}: {str(exc)[:200]}"))
    return results


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def summarize(results: list[CheckResult]) -> dict[str, int]:
    counts = Counter(r.status for r in results)
    return {PASS: counts[PASS], FAIL: counts[FAIL], SKIP: counts[SKIP]}


async def _connect_and_run() -> tuple[list[CheckResult] | None, str]:
    from appian_mcp_client import McpHub, load_mcp_configs

    configs = load_mcp_configs(workspace_root=ROOT)
    name = os.getenv("DEV_MCP_SERVER", "appian-devmcp")
    if name not in configs:
        return None, f"{name!r} is not defined in mcp.json"
    hub = McpHub({name: configs[name]})
    errors = await hub.start([name])
    if errors.get(name):
        await hub.stop()
        return None, f"could not connect to {name}: {errors[name]}"
    try:
        async def call(tool: str, args: dict[str, Any]) -> Any:
            return await hub.call(name, tool, args)

        return await run_checks(call), name
    finally:
        await hub.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true", help="print machine-readable results")
    args = parser.parse_args()
    results, info = asyncio.run(_connect_and_run())
    if results is None:
        print(f"SKIPPED: {info}", file=sys.stderr)
        return 2
    totals = summarize(results)
    if args.json:
        print(json.dumps({"server": info, "totals": totals, "checks": [r.to_dict() for r in results]}, indent=2))
    else:
        for r in results:
            print(f"{r.status.upper():5} {r.name}: {r.detail}")
        print(f"\n{totals[PASS]} passed, {totals[FAIL]} failed, {totals[SKIP]} skipped")
    return 1 if totals[FAIL] else 0


if __name__ == "__main__":
    raise SystemExit(main())
