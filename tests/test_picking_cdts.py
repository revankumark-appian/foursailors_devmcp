"""CDTs in the inventory must not change what real runs pick.

CDTs are now keyed by `typeReference`, so they are part of the fence: they can
be matched by identifier (seeds, expansion and the deploy auto-fix). They are
deliberately kept out of name and prose matching, because CDT names often
mirror record types (PT_Project backs Project), and adding a CDT to a package
by qualified name is not verified live yet.
"""

from __future__ import annotations

import pytest

import appian_webhook_server as a
from appian_mcp_client import McpToolError
from picking_support import (
    PROJECT,
    PT_DASHBOARD,
    PT_PROJECTLIST,
    TASK,
    ScriptedHub,
    make_payload,
    make_report,
    mutating_dev_calls,
    pt_application_objects_with_cdts,
    pt_hub,
    pt_inventory_with_cdts,
)

CDT_PROJECT = "{urn:com:appian:types:PT}Project"
CDT_PT_PROJECT = "{urn:com:appian:types:PT}PT_Project"
CDTS = ((CDT_PROJECT, "Project"), (CDT_PT_PROJECT, "PT_Project"))


def test_prose_never_matches_a_cdt():
    inventory = pt_inventory_with_cdts(*CDTS)
    accepted, rejected = a.infer_objects_from_text(
        "I changed the Project record type and the PT_Project data", inventory
    )
    assert [m.uuid for m in accepted] == [PROJECT]
    assert all(m.type != "DATA_TYPE" for m in accepted + rejected)


async def test_name_seed_prefers_the_non_cdt_object():
    wf = a.PackagingWorkflow(ScriptedHub())
    inventory = pt_inventory_with_cdts(*CDTS)
    got = await wf._resolve_one(a.ObjectRef(name="Project"), inventory)
    assert isinstance(got, a.SelectedObject) and got.uuid == PROJECT


async def test_name_seed_pinned_to_data_type_resolves_the_cdt():
    wf = a.PackagingWorkflow(ScriptedHub())
    inventory = pt_inventory_with_cdts(*CDTS)
    got = await wf._resolve_one(a.ObjectRef(name="Project", type="DATA_TYPE"), inventory)
    assert isinstance(got, a.SelectedObject) and got.uuid == CDT_PROJECT and got.type == "DATA_TYPE"


async def test_type_reference_seed_in_the_inventory_resolves_without_calls():
    hub = ScriptedHub()
    got = await a.PackagingWorkflow(hub)._resolve_one(a.ObjectRef(uuid=CDT_PROJECT), pt_inventory_with_cdts(*CDTS))
    assert isinstance(got, a.SelectedObject) and got.type == "DATA_TYPE"
    assert hub.calls == []


async def test_type_reference_seed_from_another_app_is_explained():
    other = "{urn:com:appian:types:JEIM}JEIM_Policy_Comment"
    hub = ScriptedHub({"getCustomDataType": {"typeReference": other, "name": "JEIM_Policy_Comment", "id": 4984}})
    got = await a.PackagingWorkflow(hub)._resolve_one(a.ObjectRef(uuid=other), pt_inventory_with_cdts(*CDTS))
    assert isinstance(got, a.UnresolvedSeed)
    assert "data type exists but is not part of the target application" in got.error
    assert hub.tools() == ["getCustomDataType"]  # the UUID getters are not probed


async def test_unknown_type_reference_seed_is_unresolved():
    hub = ScriptedHub({"getCustomDataType": McpToolError("API error (HTTP 404): not found",
                                                         server=a.DEV_MCP, tool="getCustomDataType")})
    got = await a.PackagingWorkflow(hub)._resolve_one(
        a.ObjectRef(uuid="{urn:com:appian:types:X}Nope"), pt_inventory_with_cdts(*CDTS)
    )
    assert isinstance(got, a.UnresolvedSeed) and got.error == "no such data type in Appian"


async def test_list_twin_seed_gets_a_specific_error_without_calls():
    hub = ScriptedHub()
    got = await a.PackagingWorkflow(hub)._resolve_one(
        a.ObjectRef(uuid=CDT_PROJECT + "?list"), pt_inventory_with_cdts(*CDTS)
    )
    assert isinstance(got, a.UnresolvedSeed) and "list form of a data type" in got.error
    assert hub.calls == []


def test_deploy_autofix_name_match_ignores_cdts_but_identifier_match_works():
    inventory = pt_inventory_with_cdts(*CDTS)
    by_name = a.DeploymentWorkflow._resolve_ref_in_inventory({"name": "Project"}, inventory)
    assert by_name is not None and by_name[0] == PROJECT
    by_id = a.DeploymentWorkflow._resolve_ref_in_inventory({"uuid": CDT_PROJECT}, inventory)
    assert by_id is not None and by_id[0] == CDT_PROJECT


async def test_full_dry_run_picks_are_unchanged_by_cdts_in_the_app():
    hub = pt_hub(listApplicationObjects=lambda args: pt_application_objects_with_cdts(*CDTS))
    report = make_report()
    await a.PackagingWorkflow(hub).run(
        make_payload(["I changed the Project record type by adding a region field."]), report, dry_run=True
    )
    assert {s.uuid for s in report.selected} == {PROJECT, PT_PROJECTLIST, PT_DASHBOARD, TASK}
    inventory_step = next(s for s in report.steps if s.name == "resolve_application")
    assert {o["uuid"] for o in inventory_step.data["inventory"]} >= {CDT_PROJECT, CDT_PT_PROJECT}
    assert mutating_dev_calls(hub) == []


@pytest.mark.parametrize("seed", [CDT_PROJECT, {"name": "Project", "type": "DATA_TYPE"}])
async def test_explicit_cdt_seed_reaches_the_dry_run_package_preview(seed):
    hub = pt_hub(listApplicationObjects=lambda args: pt_application_objects_with_cdts(*CDTS))
    report = make_report()
    await a.PackagingWorkflow(hub).run(
        make_payload(["x"], objects=[seed], expand_dependencies=False), report, dry_run=True
    )
    preview = next(s for s in report.steps if s.name == "create_package").data["objects"]
    assert preview == [{"uuid": CDT_PROJECT, "type": "DATA_TYPE"}]
