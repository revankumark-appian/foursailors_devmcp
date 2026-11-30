"""The Dev MCP contract check (scripts/devmcp_contract_check.py).

Two parts:

* Offline: the check's own logic, driven by a fake Dev MCP that follows the
  shapes captured in the spikes. This runs everywhere, so a broken check is
  caught without a live MCP.
* Live: the check itself against the real Dev MCP. Opt-in and read-only; skipped
  unless DEVMCP_CONTRACT_CHECK=1.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import devmcp_contract_check as cc  # noqa: E402

import appian_webhook_server as a  # noqa: E402
from appian_mcp_client import McpToolError  # noqa: E402
from evidence_support import EvidenceHub, FakeCdt, World, pt_world  # noqa: E402
from picking_support import ScriptedHub, pt_application_objects, pt_dependents, pt_hub  # noqa: E402

CDT = "{urn:com:appian:types:PT}PT_Order"


def _getter(world: World):
    def handler(args: dict[str, Any]) -> dict[str, Any]:
        obj = world.objects[args["uuid"]]
        published = [v for v in obj.versions if not v["draft"]]
        wanted = args.get("version")
        match = next((v for v in published if v["token"] == wanted), None) if wanted else published[-1]
        out: dict[str, Any] = {"uuid": obj.uuid, "name": obj.name, "inputs": [],
                               "versionId": match["token"] if match else None}
        if obj.type == "RECORD_TYPE":
            out.update(fields=[], listColumns=[])
        path = args.get("expressionFilePath")
        if path:
            Path(path).write_text("a!localVariables()", encoding="utf-8")
            out["expressionFilePath"] = path
        return out

    return handler


def _paging(tool_to_key: dict[str, str]):
    def make(key: str):
        def handler(args: dict[str, Any]) -> dict[str, Any]:
            items = pt_application_objects()[key]["items"]
            limit, offset = int(args["limit"]), int(args["offset"])
            return {"items": items[offset:offset + limit], "total": len(items), "limit": limit, "offset": offset}
        return handler
    return {tool: make(key) for tool, key in tool_to_key.items()}


def contract_hub(world: World | None = None, **overrides: Any) -> EvidenceHub:
    world = world or pt_world()
    responses: dict[str, Any] = dict(pt_hub().responses)
    responses.update(world.handlers())
    getter = _getter(world)
    responses.update({
        "getInterface": getter, "getExpressionRule": getter, "getRecordType": getter,
        "getProcessModel": getter, "getConstant": getter,
        "getObjectDependents": lambda args: pt_dependents(args["object"]),
        "listApplicationCustomDataTypes": lambda args: {
            "items": [{"typeReference": c.type_reference, "name": c.type_reference.split("}")[1], "id": 1,
                       "description": "", "isHidden": False} for c in world.cdts.values()],
            "total": len(world.cdts), "limit": 5, "offset": 0},
    })
    responses.update(_paging({tool: key for key, tool in a.APP_INVENTORY_LIST_TOOLS.items()
                              if tool != "listApplicationCustomDataTypes"}))
    responses.update(overrides)
    return EvidenceHub(responses)


async def check(hub: ScriptedHub) -> dict[str, cc.CheckResult]:
    async def call(tool: str, args: dict[str, Any]) -> Any:
        return await hub.call(a.DEV_MCP, tool, args)

    return {r.name: r for r in await cc.run_checks(call)}


def statuses(results: dict[str, cc.CheckResult]) -> dict[str, str]:
    return {name: r.status for name, r in results.items()}


# --------------------------------------------------------------------------- #
# Offline: the check logic
# --------------------------------------------------------------------------- #
async def test_a_conforming_dev_mcp_passes_every_check():
    world = pt_world()
    world.cdts[CDT] = FakeCdt(CDT, "v-1", "2026-11-24T10:00:00+00:00")
    results = await check(contract_hub(world))
    failed = {n: r.detail for n, r in results.items() if r.status == cc.FAIL}
    assert failed == {}
    s = statuses(results)
    for expected in (
        "listApplications.shape", "inventory.total_equals_loaded[Project Tracker]", "listObjects.shape",
        "listObjects.page_cap_50", "listObjects.date_only_filter", "listObjects.date_filter_accepted",
        "listObjects.last_modified_by_case_sensitive", "listObjectVersions.shape", "processModel.draft_shape",
        "getInterface.version_argument", "getRecordType.version_argument", "getRecordType.version_keys",
        "expressionFilePath.empty_body_writes_no_file", "getObjectDependents.shape",
        "customDataType.list_item_keyed_by_typeReference", "getCustomDataType.version_fields",
        "customDataType.has_no_version_history", "listRecordTypes.paging_shape", "listInterfaces.paging_shape",
    ):
        assert s.get(expected) == cc.PASS, (expected, s.get(expected))


async def test_checks_with_nothing_to_probe_are_skipped_not_failed():
    results = await check(contract_hub(pt_world()))          # Project Tracker has no custom data types
    s = statuses(results)
    assert s["customDataType.shapes"] == cc.SKIP
    assert cc.FAIL not in s.values()


async def test_the_check_only_calls_get_and_list_tools():
    hub = contract_hub()
    await check(hub)
    assert hub.tools() and all(t.startswith(("get", "list")) for t in hub.tools())
    assert hub.max_in_flight == 1


async def test_a_write_tool_is_refused_before_it_reaches_the_mcp():
    hub = contract_hub()
    guarded = cc._read_only(lambda tool, args: hub.call(a.DEV_MCP, tool, args))
    for tool in ("createPackage", "updateInterface", "deleteConstant", "addPackageObjects", "logout"):
        with pytest.raises(PermissionError):
            await guarded(tool, {})
    assert hub.calls == []
    assert await guarded("listApplications", {"limit": 1})


async def test_inventory_total_that_differs_from_the_loaded_count_fails():
    listing = pt_application_objects()
    listing["interfaces"]["total"] = 4                       # claims 4, returns 3
    results = await check(contract_hub(listApplicationObjects=listing))
    r = results["inventory.total_equals_loaded[Project Tracker]"]
    assert r.status == cc.FAIL and "interfaces" in r.detail


async def test_an_inventory_bucket_that_cannot_be_paged_in_full_fails():
    listing = pt_application_objects()
    listing["interfaces"] = {"truncated": True, "total": 250}
    results = await check(contract_hub(
        listApplicationObjects=listing, listInterfaces=lambda args: {"items": [], "total": 250, "limit": 100, "offset": 0}))
    assert results["inventory.total_equals_loaded[Project Tracker]"].status == cc.FAIL


async def test_a_listobjects_that_accepts_a_timestamp_fails_the_date_only_check():
    world = pt_world()
    lenient = lambda args: world.list_objects({k: v for k, v in args.items() if k != "lastModifiedFrom"})  # noqa: E731
    results = await check(contract_hub(world, listObjects=lenient))
    assert results["listObjects.date_only_filter"].status == cc.FAIL


async def test_a_listobjects_page_cap_other_than_fifty_fails():
    world = pt_world()

    def bigger(args):
        out = world.list_objects({**args, "limit": 50})
        out["limit"] = 100
        return out

    results = await check(contract_hub(world, listObjects=bigger))
    assert results["listObjects.page_cap_50"].status == cc.FAIL


async def test_a_case_insensitive_user_filter_fails_the_case_sensitivity_check():
    world = pt_world()

    def insensitive(args):
        by = [u.casefold() for u in args.get("lastModifiedBy") or []]
        rows = world.list_objects({k: v for k, v in args.items() if k != "lastModifiedBy"})
        if by:
            rows["items"] = [r for r in rows["items"] if r["lastModifiedBy"].casefold() in by]
            rows["total"] = len(rows["items"])
        return rows

    results = await check(contract_hub(world, listObjects=insensitive))
    assert results["listObjects.last_modified_by_case_sensitive"].status == cc.FAIL


async def test_a_cdt_that_gains_a_uuid_or_a_history_fails():
    world = pt_world()
    world.cdts[CDT] = FakeCdt(CDT, "v-1", "2026-11-24T10:00:00+00:00")
    hub = contract_hub(
        world,
        listApplicationCustomDataTypes=lambda args: {"items": [{"uuid": "u-1", "typeReference": CDT, "name": "PT_Order"}],
                                                     "total": 1, "limit": 5, "offset": 0},
    )
    results = await check(hub)
    assert results["customDataType.list_item_keyed_by_typeReference"].status == cc.FAIL

    world.add(CDT, "PT_Order", "DATA_TYPE", [{"token": "1", "by": "x", "at": "2026-11-24T10:00:00+00:00", "draft": False}])
    results = await check(contract_hub(world))
    assert results["customDataType.has_no_version_history"].status == cc.FAIL


async def test_a_getter_that_ignores_the_version_argument_fails():
    def ignores(args):
        return {"uuid": args["uuid"], "name": "x", "inputs": [], "versionId": "999"}

    results = await check(contract_hub(getInterface=ignores))
    assert results["getInterface.version_argument"].status == cc.FAIL


async def test_a_key_without_a_file_fails_the_empty_body_check():
    def lies(args):
        return {"uuid": args["uuid"], "name": "x", "inputs": [], "versionId": "1",
                "expressionFilePath": args.get("expressionFilePath")}

    results = await check(contract_hub(getInterface=lies, getExpressionRule=lies))
    assert results["expressionFilePath.empty_body_writes_no_file"].status == cc.FAIL


async def test_a_pm_draft_with_a_version_token_fails_the_draft_check():
    world = pt_world()
    for v in world.objects["0002f0c2-4bc7-8000-f9e7-7f0000014e7a"].versions:
        if v["draft"]:
            v["draft"] = True
    real = world.list_versions

    def bad_token(args):
        out = real(args)
        for row in out["versions"]:
            if row["isDraft"]:
                row["version"] = "5.0"
        return out

    results = await check(contract_hub(world, listObjectVersions=bad_token))
    assert results["processModel.draft_shape"].status == cc.FAIL


async def test_one_broken_probe_fails_that_check_and_the_rest_still_run():
    results = await check(contract_hub(listObjectVersions=RuntimeError("boom")))
    assert results["versions"].status == cc.FAIL and "boom" in results["versions"].detail
    assert results["listObjects.shape"].status == cc.PASS
    assert results["getObjectDependents.shape"].status == cc.PASS


def test_summary_counts():
    rs = [cc.CheckResult("a", cc.PASS), cc.CheckResult("b", cc.FAIL), cc.CheckResult("c", cc.SKIP), cc.CheckResult("d", cc.PASS)]
    assert cc.summarize(rs) == {"pass": 2, "fail": 1, "skip": 1}


# --------------------------------------------------------------------------- #
# Live: opt-in, read-only
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(
    os.getenv("DEVMCP_CONTRACT_CHECK") != "1",
    reason="opt-in: set DEVMCP_CONTRACT_CHECK=1 to run the read-only contract check against the live Dev MCP",
)
async def test_live_dev_mcp_contract():
    results, info = await cc._connect_and_run()
    if results is None:
        pytest.skip(info)
    failed = [f"{r.name}: {r.detail}" for r in results if r.status == cc.FAIL]
    assert not failed, "\n".join(failed)
