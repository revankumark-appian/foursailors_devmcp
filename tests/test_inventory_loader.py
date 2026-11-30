"""Inventory loading: the fence around everything the picker may choose.

Covers handoff gaps 6 (truncated types silently dropped) and 7 (CDTs have no
UUID), in both loaders: packaging and the deploy auto-fix.
"""

from __future__ import annotations

import pytest

import appian_webhook_server as a
from appian_mcp_client import McpToolError, McpUnavailableError
from picking_support import (
    PT_APP_UUID,
    PT_PACKAGEABLE,
    PT_PROCESS_NAMES,
    ScriptedHub,
    pt_application_objects,
)

APP = "app-big"
CDT_ORDER = "{urn:com:appian:types:S}S_Order"
CDT_LINE = "{urn:com:appian:types:S}S_OrderLine"


def _interface(i: int) -> dict:
    return {"uuid": f"iface-{i:04d}", "name": f"S_Interface{i:04d}", "description": ""}


def _paged(items: list[dict], *, server_cap: int | None = None, report_total: bool = True):
    """A type-specific list tool that pages `items` by limit/offset."""

    def handler(args: dict) -> dict:
        limit = args["limit"] if server_cap is None else min(args["limit"], server_cap)
        offset = args["offset"]
        page = {"items": items[offset:offset + limit], "limit": limit, "offset": offset}
        if report_total:
            page["total"] = len(items)
        return page

    return handler


def _listing(**buckets: dict) -> dict:
    """A listApplicationObjects response with every requested bucket present."""
    listing = {key: {"total": 0, "items": []} for key in a.APP_INVENTORY_KEYS}
    listing.update(buckets)
    return listing


async def _load(hub: ScriptedHub, app_uuid: str = APP):
    async def call(tool, args):
        return await hub.call(a.DEV_MCP, tool, args)

    return await a.load_app_inventory(call, app_uuid)


# --------------------------------------------------------------------------- #
# Real Project Tracker shape
# --------------------------------------------------------------------------- #
async def test_project_tracker_inventory_has_all_14_packageable_objects():
    hub = ScriptedHub({"listApplicationObjects": lambda args: pt_application_objects()})
    inventory, issues = await _load(hub, PT_APP_UUID)
    assert issues == []
    assert set(inventory) == PT_PACKAGEABLE
    assert inventory["bb89681e-bbb8-4ca2-bb16-0b621363761b"] == {"name": "Project", "type": "RECORD_TYPE"}
    # Process model names arrive as {locale: text} and are flattened.
    assert {inventory[u]["name"] for u in PT_PROCESS_NAMES} == set(PT_PROCESS_NAMES.values())
    # One listApplicationObjects call, asking only for packageable buckets.
    assert hub.tools() == ["listApplicationObjects"]
    assert hub.args_for("listApplicationObjects")[0] == {
        "appUuid": PT_APP_UUID, "objectTypes": list(a.APP_INVENTORY_KEYS),
    }


async def test_bucket_without_total_still_loads():
    # The deploy tests' stub omits `total`; that shape must keep working.
    hub = ScriptedHub({"listApplicationObjects": {"recordTypes": {"items": [{"uuid": "u-1", "name": "Customer"}]}}})
    inventory, issues = await _load(hub)
    assert issues == []
    assert inventory == {"u-1": {"name": "Customer", "type": "RECORD_TYPE"}}


async def test_items_without_identifier_are_skipped():
    hub = ScriptedHub({"listApplicationObjects": _listing(
        interfaces={"total": 2, "items": [{"name": "no id"}, _interface(1)]},
    )})
    inventory, issues = await _load(hub)
    assert list(inventory) == ["iface-0001"]
    assert issues == []


# --------------------------------------------------------------------------- #
# Truncation (gap 6)
# --------------------------------------------------------------------------- #
async def test_truncated_bucket_is_paged_with_the_type_specific_tool():
    interfaces = [_interface(i) for i in range(250)]
    hub = ScriptedHub({
        "listApplicationObjects": _listing(
            interfaces={"truncated": True, "total": 250, "message": "250 interfaces exceed the inline limit"},
            constants={"total": 1, "items": [{"uuid": "c-1", "name": "S_LIMIT"}]},
        ),
        "listInterfaces": _paged(interfaces),
    })
    inventory, issues = await _load(hub)
    assert issues == []
    assert sum(1 for m in inventory.values() if m["type"] == "INTERFACE") == 250
    assert inventory["c-1"]["type"] == "CONSTANT"
    offsets = [args["offset"] for args in hub.args_for("listInterfaces")]
    assert offsets == [0, 100, 200]
    assert all(args["limit"] == a.INVENTORY_PAGE_SIZE and args["appUuid"] == APP
               for args in hub.args_for("listInterfaces"))


async def test_paging_survives_a_server_page_cap_below_our_page_size():
    interfaces = [_interface(i) for i in range(120)]
    hub = ScriptedHub({
        "listApplicationObjects": _listing(interfaces={"truncated": True, "total": 120}),
        "listInterfaces": _paged(interfaces, server_cap=50),
    })
    inventory, issues = await _load(hub)
    assert issues == []
    assert len(inventory) == 120
    assert [args["offset"] for args in hub.args_for("listInterfaces")] == [0, 50, 100]


async def test_paging_without_total_stops_only_on_an_empty_page():
    interfaces = [_interface(i) for i in range(130)]
    hub = ScriptedHub({
        "listApplicationObjects": _listing(interfaces={"truncated": True}),
        "listInterfaces": _paged(interfaces, report_total=False),
    })
    inventory, issues = await _load(hub)
    assert issues == []
    assert len(inventory) == 130
    assert [args["offset"] for args in hub.args_for("listInterfaces")] == [0, 100, 130]


async def test_paging_without_total_survives_a_server_page_cap():
    # A 50-row server cap and no total anywhere: a short page is not the end.
    interfaces = [_interface(i) for i in range(130)]
    hub = ScriptedHub({
        "listApplicationObjects": _listing(interfaces={"truncated": True}),
        "listInterfaces": _paged(interfaces, server_cap=50, report_total=False),
    })
    inventory, issues = await _load(hub)
    assert issues == []
    assert len(inventory) == 130


async def test_a_failing_page_is_an_issue_not_a_crash():
    hub = ScriptedHub({
        "listApplicationObjects": _listing(interfaces={"truncated": True, "total": 250}),
        "listInterfaces": lambda args: (
            {"items": [_interface(i) for i in range(100)], "total": 250}
            if args["offset"] == 0
            else McpToolError("Internal server error", server=a.DEV_MCP, tool="listInterfaces")
        ),
    })
    inventory, issues = await _load(hub)
    assert len(inventory) == 100
    assert "listInterfaces failed at offset 100" in issues[0]["problem"]

    with pytest.raises(a.InventoryIncompleteError):
        await a.PackagingWorkflow(hub)._load_inventory(APP)
    # The deploy auto-fix keeps going with what it has.
    assert len(await a.DeploymentWorkflow(hub)._load_inventory(APP)) == 100


async def test_an_unavailable_server_while_paging_still_propagates():
    hub = ScriptedHub({
        "listApplicationObjects": _listing(interfaces={"truncated": True, "total": 250}),
        "listInterfaces": McpUnavailableError("gone", server=a.DEV_MCP),
    })
    with pytest.raises(McpUnavailableError):
        await _load(hub)


async def test_paging_that_comes_up_short_is_reported():
    hub = ScriptedHub({
        "listApplicationObjects": _listing(interfaces={"truncated": True, "total": 250}),
        # The tool claims 250 but stops returning rows after 180.
        "listInterfaces": lambda args: {
            "items": [_interface(i) for i in range(250)][args["offset"]:min(args["offset"] + args["limit"], 180)],
            "total": 250,
        },
    })
    inventory, issues = await _load(hub)
    assert len(inventory) == 180
    assert issues and issues[0]["bucket"] == "interfaces"
    assert "180 of 250" in issues[0]["problem"]


async def test_untruncated_bucket_with_missing_items_is_reported():
    hub = ScriptedHub({"listApplicationObjects": _listing(
        interfaces={"total": 3, "items": [_interface(1)]},
    )})
    _, issues = await _load(hub)
    assert issues and "reported 3 objects but returned 1" in issues[0]["problem"]


async def test_packaging_refuses_a_partial_inventory():
    hub = ScriptedHub({
        "listApplicationObjects": _listing(interfaces={"truncated": True, "total": 250}),
        "listInterfaces": lambda args: {"items": [], "total": 250},
    })
    with pytest.raises(a.InventoryIncompleteError) as err:
        await a.PackagingWorkflow(hub)._load_inventory(APP)
    assert err.value.code == "inventory_incomplete"
    assert a.http_status_for(err.value) == 502
    assert err.value.details[0]["bucket"] == "interfaces"


async def test_deploy_autofix_loader_pages_and_tolerates_a_partial_inventory():
    interfaces = [_interface(i) for i in range(150)]
    hub = ScriptedHub({
        "listApplicationObjects": _listing(interfaces={"truncated": True, "total": 150}),
        "listInterfaces": _paged(interfaces),
    })
    inventory = await a.DeploymentWorkflow(hub)._load_inventory(APP)
    assert len(inventory) == 150

    short = ScriptedHub({
        "listApplicationObjects": _listing(interfaces={"truncated": True, "total": 150}),
        "listInterfaces": lambda args: {"items": interfaces[:40] if args["offset"] == 0 else [], "total": 150},
    })
    # Logged, not raised: unmappable references already end at needs_attention.
    inventory = await a.DeploymentWorkflow(short)._load_inventory(APP)
    assert len(inventory) == 40


# --------------------------------------------------------------------------- #
# CDTs (gap 7)
# --------------------------------------------------------------------------- #
def _cdt(type_reference: str, cdt_id: int) -> dict:
    # Real listCustomDataTypes item shape: no `uuid` key at all.
    name = type_reference.split("}", 1)[1]
    return {"typeReference": type_reference, "name": name, "id": cdt_id, "description": "", "isHidden": False}


async def test_cdts_are_keyed_by_type_reference_and_list_twins_skipped():
    hub = ScriptedHub({"listApplicationObjects": _listing(customDataTypes={"total": 3, "items": [
        _cdt(CDT_ORDER, 101),
        _cdt(CDT_ORDER + "?list", 102),
        _cdt(CDT_LINE, 103),
    ]})})
    inventory, issues = await _load(hub)
    assert issues == []
    assert set(inventory) == {CDT_ORDER, CDT_LINE}
    assert inventory[CDT_ORDER] == {"name": "S_Order", "type": "DATA_TYPE", "typeReference": CDT_ORDER}


async def test_truncated_cdts_are_paged_with_list_application_custom_data_types():
    cdts = [_cdt(f"{{urn:com:appian:types:S}}S_Type{i:03d}", i) for i in range(110)]
    cdts += [_cdt(f"{{urn:com:appian:types:S}}S_Type{i:03d}?list", 1000 + i) for i in range(5)]
    hub = ScriptedHub({
        "listApplicationObjects": _listing(customDataTypes={"truncated": True, "total": len(cdts)}),
        "listApplicationCustomDataTypes": _paged(cdts),
    })
    inventory, issues = await _load(hub)
    assert issues == []
    assert len(inventory) == 110
    assert not any(key.endswith("?list") for key in inventory)


async def test_both_loaders_key_cdts_the_same_way():
    listing = _listing(customDataTypes={"total": 2, "items": [_cdt(CDT_ORDER, 1), _cdt(CDT_ORDER + "?list", 2)]})
    packaging = await a.PackagingWorkflow(ScriptedHub({"listApplicationObjects": listing}))._load_inventory(APP)
    deploy = await a.DeploymentWorkflow(ScriptedHub({"listApplicationObjects": listing}))._load_inventory(APP)
    assert packaging == deploy == {CDT_ORDER: {"name": "S_Order", "type": "DATA_TYPE", "typeReference": CDT_ORDER}}


def test_inventory_key_rules():
    assert a.inventory_key({"uuid": "u-1", "typeReference": "{x}Y"}) == "u-1"
    assert a.inventory_key({"typeReference": "{x}Y"}) == "{x}Y"
    assert a.inventory_key({"typeReference": "{x}Y?list"}) is None
    assert a.inventory_key({"name": "nothing"}) is None


def test_bare_qualified_name_seed_is_treated_as_an_identifier():
    meta = a.JiraMetadata.model_validate({
        "target_env": "target",
        "appian_objects_to_package": [CDT_ORDER, "Project"],
    })
    assert meta.appian_objects_to_package[0].uuid == CDT_ORDER
    assert meta.appian_objects_to_package[1].name == "Project"
