"""Today's seed resolution (`_resolve_one`, `_step_resolve_seeds`) and
dependents expansion (`_step_expand`), driven by a scripted hub with the real
Project Tracker inventory and dependents.
"""

from __future__ import annotations

import pytest

import appian_webhook_server as a
from appian_mcp_client import McpToolError
from picking_support import (
    CUSTOMER,
    PROJECT,
    PT_APP_UUID,
    PT_DASHBOARD,
    PT_PROJECTLIST,
    PT_REV,
    PT_REVC,
    TASK,
    ScriptedHub,
    make_payload,
    make_report,
    pt_dependents,
    pt_hub,
    pt_inventory,
    selected_seed,
)


def _not_found(tool: str = "getRecordType") -> McpToolError:
    return McpToolError("API error (HTTP 404): object not found", server=a.DEV_MCP, tool=tool)


def _probes_all_fail() -> dict:
    return {getter: _not_found(getter) for _, getter in a.TYPE_PROBES}


# --------------------------------------------------------------------------- #
# Resolution by UUID
# --------------------------------------------------------------------------- #
async def test_uuid_in_inventory_resolves_without_any_mcp_call():
    hub = ScriptedHub()
    got = await a.PackagingWorkflow(hub)._resolve_one(a.ObjectRef(uuid=PROJECT), pt_inventory())
    assert isinstance(got, a.SelectedObject)
    assert (got.uuid, got.name, got.type, got.origin, got.reason) == (
        PROJECT, "Project", "RECORD_TYPE", "seed", "named in ticket",
    )
    assert hub.calls == []


async def test_uuid_outside_the_app_that_exists_elsewhere_is_unresolved_with_a_reason():
    other = "11111111-2222-3333-4444-555555555555"
    hub = ScriptedHub({**_probes_all_fail(), "getRecordType": {"uuid": other, "name": "Invoice"}})
    got = await a.PackagingWorkflow(hub)._resolve_one(a.ObjectRef(uuid=other), pt_inventory())
    assert isinstance(got, a.UnresolvedSeed)
    assert "exists as Invoice (RECORD_TYPE) but is not part of the target application" in got.error


async def test_unknown_uuid_probes_every_getter_then_is_unresolved():
    hub = ScriptedHub(_probes_all_fail())
    got = await a.PackagingWorkflow(hub)._resolve_one(
        a.ObjectRef(uuid="99999999-9999-9999-9999-999999999999"), pt_inventory()
    )
    assert isinstance(got, a.UnresolvedSeed)
    assert "no such object" in got.error
    assert hub.tools() == [getter for _, getter in a.TYPE_PROBES]


async def test_getter_returning_a_string_does_not_count_as_found():
    hub = ScriptedHub({**_probes_all_fail(), "getRecordType": "Record type not found"})
    got = await a.PackagingWorkflow(hub)._resolve_one(
        a.ObjectRef(uuid="99999999-9999-9999-9999-999999999999"), pt_inventory()
    )
    assert isinstance(got, a.UnresolvedSeed) and "no such object" in got.error


# --------------------------------------------------------------------------- #
# Resolution by name
# --------------------------------------------------------------------------- #
async def test_name_resolves_case_insensitively_from_the_inventory():
    hub = ScriptedHub()
    got = await a.PackagingWorkflow(hub)._resolve_one(a.ObjectRef(name="pt_dashboard"), pt_inventory())
    assert isinstance(got, a.SelectedObject) and got.uuid == PT_DASHBOARD
    assert hub.calls == []


async def test_duplicate_name_is_ambiguous_until_pinned_by_type():
    inventory = pt_inventory()
    inventory["dup-iface"] = {"name": "Project", "type": "INTERFACE"}
    wf = a.PackagingWorkflow(ScriptedHub())
    with pytest.raises(a.AmbiguousObjectError):
        await wf._resolve_one(a.ObjectRef(name="Project"), inventory)
    got = await wf._resolve_one(a.ObjectRef(name="Project", type="interface"), inventory)
    assert isinstance(got, a.SelectedObject) and got.uuid == "dup-iface"


async def test_name_outside_inventory_falls_back_to_global_search_current_behavior():
    # Current behavior: an exact global match resolves even though the object
    # is not in this application's inventory. v2's closed-world rule tightens this.
    hub = ScriptedHub({"listObjects": {"items": [
        {"uuid": "g-1", "name": "S_Test", "type": "INTERFACE"},
        {"uuid": "g-2", "name": "S_Test2", "type": "INTERFACE"},
    ]}})
    got = await a.PackagingWorkflow(hub)._resolve_one(a.ObjectRef(name="S_Test"), pt_inventory())
    assert isinstance(got, a.SelectedObject) and got.uuid == "g-1" and got.type == "INTERFACE"
    assert hub.args_for("listObjects") == [{"query": "S_Test", "limit": 50}]


async def test_name_with_no_exact_global_match_is_unresolved_with_suggestions():
    hub = ScriptedHub({"listObjects": {"items": [{"uuid": "g-2", "name": "S_Test2", "type": "INTERFACE"}]}})
    got = await a.PackagingWorkflow(hub)._resolve_one(a.ObjectRef(name="S_Test"), pt_inventory())
    assert isinstance(got, a.UnresolvedSeed)
    assert "similar: S_Test2" in got.error


async def test_unresolved_seed_fails_the_step_and_reports_it():
    hub = ScriptedHub({"listObjects": {"items": []}})
    report = make_report()
    seeds = [a.ObjectRef(name="Project"), a.ObjectRef(name="Nope")]
    with pytest.raises(a.ObjectsNotFoundError):
        await a.PackagingWorkflow(hub)._step_resolve_seeds(seeds, pt_inventory(), report)
    assert [u.requested for u in report.unresolved] == ["Nope"]
    assert report.steps[-1].status == "failed"


# --------------------------------------------------------------------------- #
# Expansion via dependents
# --------------------------------------------------------------------------- #
async def _expand(hub, seed, *, report=None, **meta):
    report = report or make_report(application_uuid=PT_APP_UUID)
    selected = await a.PackagingWorkflow(hub)._step_expand(
        make_payload(["x"], **meta), dict(seed), pt_inventory(), report
    )
    return selected, report


async def test_project_expands_to_its_three_distinct_dependents():
    hub = pt_hub()
    selected, report = await _expand(hub, selected_seed(PROJECT, "Project", "RECORD_TYPE"))
    added = {u: s for u, s in selected.items() if s.origin == "dependent"}
    # 12 rows collapse to 3 objects; the application row is skipped.
    assert set(added) == {PT_PROJECTLIST, PT_DASHBOARD, TASK}
    assert all(s.depth == 1 and s.reason == "references Project" for s in added.values())
    assert added[TASK].type == "RECORD_TYPE" and added[PT_PROJECTLIST].type == "INTERFACE"
    assert hub.args_for("getObjectDependents") == [{"object": PROJECT}]
    assert report.steps[-1].status == "ok"


async def test_freeform_rule_dependent_maps_to_expression_rule():
    selected, _ = await _expand(pt_hub(), selected_seed(PT_REV, "PT_rev", "CONSTANT"))
    assert selected[PT_REVC].type == "EXPRESSION_RULE"


async def test_depth_two_walks_the_next_hop_once():
    hub = pt_hub()
    selected, _ = await _expand(hub, selected_seed(CUSTOMER, "Customer", "RECORD_TYPE"), expansion_depth=2)
    depths = {u: s.depth for u, s in selected.items()}
    assert depths == {CUSTOMER: 0, PT_DASHBOARD: 1, PROJECT: 1, PT_PROJECTLIST: 2, TASK: 2}
    # Every object on the frontier is looked up once; depth-2 leaves are not.
    assert [args["object"] for args in hub.args_for("getObjectDependents")] == [CUSTOMER, PT_DASHBOARD, PROJECT]


async def test_max_objects_caps_expansion_with_a_warning():
    selected, report = await _expand(
        pt_hub(), selected_seed(PROJECT, "Project", "RECORD_TYPE"), max_objects=2
    )
    assert len(selected) == 2
    assert report.steps[-1].status == "warning"
    assert "stopped at max_objects=2" in report.steps[-1].detail


async def test_expansion_disabled_makes_no_calls():
    hub = ScriptedHub()
    selected, report = await _expand(
        hub, selected_seed(PROJECT, "Project", "RECORD_TYPE"), expand_dependencies=False
    )
    assert list(selected) == [PROJECT]
    assert report.steps[-1].status == "skipped"
    assert hub.calls == []


async def test_dependents_outside_the_inventory_are_never_added():
    def deps(args):
        result = pt_dependents(args["object"])
        result["dependents"].append({"uuid": "other-app-iface", "type": "INTERFACE", "name": "X_Other",
                                     "breadcrumb": "Interface Definition > Line: 1"})
        return result

    selected, _ = await _expand(pt_hub(getObjectDependents=deps), selected_seed(PROJECT, "Project", "RECORD_TYPE"))
    assert "other-app-iface" not in selected


async def test_a_failed_dependents_lookup_is_skipped_not_fatal_but_reported():
    # Not fatal (as before), but no longer silent: the step warns and names the object.
    hub = pt_hub(getObjectDependents=McpToolError("Internal server error", server=a.DEV_MCP,
                                                  tool="getObjectDependents"))
    selected, report = await _expand(hub, selected_seed(PROJECT, "Project", "RECORD_TYPE"))
    assert list(selected) == [PROJECT]
    step = report.steps[-1]
    assert step.status == "warning" and "dependents lookup failed for 1 object(s) (Project)" in step.detail
    assert step.issues[0]["uuid"] == PROJECT
    assert step.data == []                       # `data` keeps its shape: the list of added dependents


async def test_a_clean_expansion_keeps_the_original_step_data_shape():
    selected, report = await _expand(pt_hub(), selected_seed(PROJECT, "Project", "RECORD_TYPE"))
    assert isinstance(report.steps[-1].data, list) and report.steps[-1].status == "ok"
    assert report.steps[-1].issues is None


async def test_cdt_seed_expands_through_qualified_name_dependents():
    order = "{urn:com:appian:types:S}S_Order"
    holder = "{urn:com:appian:types:S}S_OrderHolder"
    inventory = pt_inventory()
    inventory[order] = {"name": "S_Order", "type": "DATA_TYPE", "typeReference": order}
    inventory[holder] = {"name": "S_OrderHolder", "type": "DATA_TYPE", "typeReference": holder}
    hub = ScriptedHub({"getObjectDependents": lambda args: {
        "object": args["object"],
        "dependents": [{"uuid": holder, "type": "DATA_TYPE", "name": "S_OrderHolder",
                        "breadcrumb": "Data Type Field > order"}] if args["object"] == order else [],
        "totalCount": 1,
    }})
    report = make_report(application_uuid=PT_APP_UUID)
    selected = await a.PackagingWorkflow(hub)._step_expand(
        make_payload(["x"]), selected_seed(order, "S_Order", "DATA_TYPE"), inventory, report
    )
    assert selected[holder].type == "DATA_TYPE" and selected[holder].depth == 1
