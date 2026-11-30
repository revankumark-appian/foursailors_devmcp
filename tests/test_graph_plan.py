"""Phase 4: the reference graph, required precedents and conditional dependents (plan v2.1, 3.5 and 3.6).

The plan is built from `getObjectDependents` for each PENDING object (once each, one at a
time) and cross-checked against identifiers parsed from the full definition of each
candidate. These tests use the real Project Tracker objects and shapes.
"""

from __future__ import annotations

import pytest

from appian_mcp_client import McpToolError
from diff_fixtures import PLUGIN_NODE, diff_world
from diff_fixtures import testtt_process_model as pm_body    # not a test: pytest collects names starting "test"
from graph_support import APP_ROW, names, pend, pending_of, plan_for, row, summary
from picker_diff import Definition, full_references
from picker_graph import PrecedentCapExceeded
from picking_support import (
    CUSTOMER, PROJECT, PT_ARTIFACTS_FOLDER, PT_DASHBOARD, PT_INTERFACE1, PT_PROJECTLIST, PT_REV, PT_REVC, PT_TESTTT,
    TASK, pt_dependents, pt_inventory,
)

USES_REV = "a!textField(label: cons!PT_rev, value: ri!title)"
DASH, PLIST, IFACE = PT_DASHBOARD, PT_PROJECTLIST, PT_INTERFACE1


def interface_world(expression: str, uuid: str = IFACE, token: str = "3"):
    world = diff_world()
    world.define(uuid, token, {"uuid": uuid, "name": "x", "inputs": []}, expression)
    return world


# --------------------------------------------------------------------------- #
# Scenario 2 (adapted): a field REMOVED and used by two interfaces, against a rename
# --------------------------------------------------------------------------- #
PROJECT_DEPENDENTS = pt_dependents(PROJECT)["dependents"]            # PT_ProjectList (x9), PT_Dashboard, Task


async def test_scenario_2_a_removed_field_is_breaking_so_dependents_follow(tmp_path):
    plan, _ = await plan_for(
        tmp_path, pending=pending_of(pend(PROJECT, "Project", "RECORD_TYPE", "6", "5"),
                                     pend(DASH, "PT_Dashboard", "INTERFACE", "2", "1")),
        deps={PROJECT: PROJECT_DEPENDENTS}, seeds={PROJECT: "seed"},
        summaries={PROJECT: summary(PROJECT, "Project", "RECORD_TYPE", breaking=True,
                                    reasons=['field "customerId" was removed'])})
    # PT_Dashboard changed in this work: it is included. PT_ProjectList and Task did not change.
    assert names(plan.included_dependents) == ["PT_Dashboard"]
    assert "pending and changed in this work" in plan.included_dependents[0]["reason"]
    items = {(i["kind"], i["object"]["name"]) for i in plan.review_items}
    assert items == {("breaking_change_dependent_unchanged", "PT_ProjectList"),
                     ("breaking_change_dependent_unchanged", "Task")}
    assert all('field "customerId" was removed' in i["reason"] and "has not changed" in i["reason"] for i in plan.review_items)
    assert plan.excluded_dependents == []
    assert [r["name"] for r in plan.final] == ["Project", "PT_Dashboard"]


async def test_scenario_2_a_renamed_field_is_not_breaking_so_unchanged_dependents_are_excluded(tmp_path):
    plan, _ = await plan_for(
        tmp_path, pending=pending_of(pend(PROJECT, "Project", "RECORD_TYPE", "6", "5"),
                                     pend(DASH, "PT_Dashboard", "INTERFACE", "2", "1")),
        deps={PROJECT: PROJECT_DEPENDENTS}, seeds={PROJECT: "seed"},
        summaries={PROJECT: summary(PROJECT, "Project", "RECORD_TYPE", breaking=False)})
    assert plan.review_items == []
    assert {r["name"]: r["reason"] for r in plan.excluded_dependents} == {
        "PT_ProjectList": "dependent unchanged, additive change", "Task": "dependent unchanged, additive change"}
    assert names(plan.included_dependents) == ["PT_Dashboard"]          # (a) pending and this ticket's


async def test_a_pending_dependent_that_is_not_this_tickets_is_not_included_by_an_additive_change(tmp_path):
    plan, _ = await plan_for(
        tmp_path, pending=pending_of(pend(PROJECT, "Project", "RECORD_TYPE", "6", "5"),
                                     pend(DASH, "PT_Dashboard", "INTERFACE", "2", "1")),
        deps={PROJECT: PROJECT_DEPENDENTS}, seeds={PROJECT: "seed"}, classes={PROJECT: ["mine"], DASH: ["foreign"]},
        summaries={PROJECT: summary(PROJECT, "Project", "RECORD_TYPE")})
    assert plan.included_dependents == []
    assert any(r["name"] == "PT_Dashboard" and "not this ticket's change" in r["reason"] for r in plan.excluded_dependents)


async def test_a_breaking_change_with_a_pending_foreign_dependent_is_a_conflict_candidate(tmp_path):
    plan, _ = await plan_for(
        tmp_path, pending=pending_of(pend(PROJECT, "Project", "RECORD_TYPE", "6", "5"),
                                     pend(DASH, "PT_Dashboard", "INTERFACE", "2", "1")),
        deps={PROJECT: PROJECT_DEPENDENTS}, seeds={PROJECT: "seed"}, classes={PROJECT: ["mine"], DASH: ["foreign"]},
        summaries={PROJECT: summary(PROJECT, "Project", "RECORD_TYPE", breaking=True)})
    assert plan.included_dependents == []
    assert names(plan.conflict_candidates) == ["PT_Dashboard"]
    assert "breaking" in plan.conflict_candidates[0]["reason"]


async def test_a_seed_with_no_pending_change_has_dependents_excluded_not_reviewed(tmp_path):
    plan, _ = await plan_for(tmp_path, pending=pending_of(), deps={PROJECT: PROJECT_DEPENDENTS}, seeds={PROJECT: "seed"})
    assert plan.review_items == [] and plan.included_dependents == []
    assert {r["reason"] for r in plan.excluded_dependents} == {"dependent unchanged: the seed itself has no pending change"}


async def test_unknown_is_breaking_objects_produce_review_items_not_inclusions(tmp_path):
    cdt = "{urn:com:appian:types:PT}PT_Row"
    inv = {**pt_inventory(), cdt: {"name": "PT_Row", "type": "DATA_TYPE", "typeReference": cdt}}
    plan, _ = await plan_for(
        tmp_path, pending=pending_of(pend(cdt, "PT_Row", "DATA_TYPE", "v7", None, source="cdt")),
        deps={cdt: [row(IFACE, "INTERFACE", "PT_interface1"), APP_ROW]}, seeds={cdt: "seed"}, inventory=inv,
        summaries={cdt: summary(cdt, "PT_Row", "DATA_TYPE", breaking=True)})
    assert plan.included_dependents == []
    assert [(i["kind"], i["object"]["name"]) for i in plan.review_items] == [
        ("breaking_change_dependent_unchanged", "PT_interface1")]


# --------------------------------------------------------------------------- #
# Scenario 3: a new interface and the new constant it uses, never named by the ticket
# --------------------------------------------------------------------------- #
async def test_scenario_3_the_constant_a_new_interface_uses_is_a_required_precedent(tmp_path):
    plan, _ = await plan_for(
        tmp_path, world=interface_world(USES_REV),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(PT_REV, "PT_rev", "CONSTANT", "1")),
        deps={PT_REV: [row(IFACE, "INTERFACE", "PT_interface1"), APP_ROW]},
        eligible={IFACE: "matches a change made in this work"}, today={IFACE: {"name": "PT_interface1", "origin": "seed"}})
    (req,) = plan.required
    assert req["uuid"] == PT_REV and req["origin"] == "dependent" and req["reason"] == "required by PT_interface1"
    assert req["required_by"] == ["PT_interface1"]
    assert [r["name"] for r in plan.final] == ["PT_interface1", "PT_rev"]
    assert plan.disagreements == []
    edge = next(e for e in plan.edges if e["uses"] == "PT_rev")
    assert edge["x"] == "PT_interface1" and edge["sources"] == ["dependents", "parsed"]


async def test_the_comparison_says_what_v2_adds_and_why(tmp_path):
    plan, _ = await plan_for(
        tmp_path, world=interface_world(USES_REV),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(PT_REV, "PT_rev", "CONSTANT", "1")),
        deps={PT_REV: [row(IFACE, "INTERFACE", "PT_interface1")]}, seeds={IFACE: "seed"},
        today={IFACE: {"name": "PT_interface1", "origin": "seed", "reason": "named in the ticket"},
               PLIST: {"name": "PT_ProjectList", "origin": "dependent", "reason": "references Project"}})
    cmp = plan.comparison
    assert [r["name"] for r in cmp["v2_only"]] == ["PT_rev"] and cmp["v2_only"][0]["v2"] == "required by PT_interface1"
    assert [r["name"] for r in cmp["today_only"]] == ["PT_ProjectList"]
    assert "references Project" in cmp["today_only"][0]["today"] and "not pending" in cmp["today_only"][0]["v2"]
    assert [r["name"] for r in cmp["both"]] == ["PT_interface1"] and (cmp["today"], cmp["v2"]) == (2, 2)


async def test_a_precedent_that_is_not_pending_is_not_added(tmp_path):
    plan, _ = await plan_for(
        tmp_path, world=interface_world(USES_REV), pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3")),
        deps={}, eligible={IFACE: "x"})
    assert plan.required == [] and [r["name"] for r in plan.final] == ["PT_interface1"]


async def test_precedents_ignore_expansion_depth_and_follow_chains_to_a_fixed_point(tmp_path):
    # interface -> PT_revc (rule) -> PT_rev (constant): both pending, neither named
    plan, _ = await plan_for(
        tmp_path, world=interface_world("a!textField(label: rule!PT_revc())"),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(PT_REVC, "PT_revc", "EXPRESSION_RULE", "6"),
                           pend(PT_REV, "PT_rev", "CONSTANT", "1")),
        deps={PT_REVC: [row(IFACE, "INTERFACE", "PT_interface1")], PT_REV: [row(PT_REVC, "FREEFORM_RULE", "PT_revc")]},
        eligible={IFACE: "x"})
    assert [(r["name"], r["required_by"]) for r in plan.required] == [("PT_revc", ["PT_interface1"]), ("PT_rev", ["PT_revc"])]


async def test_a_precedent_that_is_also_picked_keeps_its_place_and_records_who_needs_it(tmp_path):
    plan, _ = await plan_for(
        tmp_path, world=interface_world(USES_REV),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(PT_REV, "PT_rev", "CONSTANT", "1")),
        deps={PT_REV: [row(IFACE, "INTERFACE", "PT_interface1")]}, seeds={IFACE: "seed", PT_REV: "seed"})
    assert plan.required == []                                           # it was already picked in its own right
    rev = next(r for r in plan.base if r["uuid"] == PT_REV)
    assert rev["required_by"] == ["PT_interface1"] and rev["required_by_uuids"] == [IFACE]


async def test_a_precedent_needed_by_two_objects_names_both(tmp_path):
    plan, _ = await plan_for(
        tmp_path, world=interface_world(USES_REV),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(PT_REVC, "PT_revc", "EXPRESSION_RULE", "6"),
                           pend(PT_REV, "PT_rev", "CONSTANT", "1")),
        deps={PT_REV: [row(IFACE, "INTERFACE", "PT_interface1"), row(PT_REVC, "FREEFORM_RULE", "PT_revc")]},
        eligible={IFACE: "x", PT_REVC: "y"})
    (req,) = plan.required
    assert sorted(req["required_by"]) == ["PT_interface1", "PT_revc"]


# --------------------------------------------------------------------------- #
# Cycles and the cap
# --------------------------------------------------------------------------- #
async def test_cycles_terminate_and_nothing_is_added_twice(tmp_path):
    plan, hub = await plan_for(
        tmp_path, pending=pending_of(pend(DASH, "PT_Dashboard", "INTERFACE", "2", "1"),
                                     pend(PLIST, "PT_ProjectList", "INTERFACE", "1", None)),
        deps={DASH: [row(PLIST, "INTERFACE", "PT_ProjectList")], PLIST: [row(DASH, "INTERFACE", "PT_Dashboard")]},
        seeds={DASH: "seed"})
    assert [r["name"] for r in plan.final] == ["PT_Dashboard", "PT_ProjectList"]
    assert [r["name"] for r in plan.required] == ["PT_ProjectList"]


async def test_a_self_reference_is_not_a_precedent(tmp_path):
    plan, _ = await plan_for(
        tmp_path, pending=pending_of(pend(DASH, "PT_Dashboard", "INTERFACE", "2", "1")),
        deps={DASH: [row(DASH, "INTERFACE", "PT_Dashboard")]}, seeds={DASH: "seed"})
    assert plan.required == []


def _chain(n):
    objs = [(DASH, "PT_Dashboard", "INTERFACE"), (PLIST, "PT_ProjectList", "INTERFACE"), (IFACE, "PT_interface1", "INTERFACE")]
    return objs[:n]


async def test_cap_overflow_fails_loudly_and_names_the_required_objects(tmp_path):
    with pytest.raises(PrecedentCapExceeded) as err:
        await plan_for(
            tmp_path, pending=pending_of(pend(DASH, "PT_Dashboard", "INTERFACE", "2", "1"),
                                         pend(PLIST, "PT_ProjectList", "INTERFACE", "1"),
                                         pend(IFACE, "PT_interface1", "INTERFACE", "3")),
            deps={PLIST: [row(DASH, "INTERFACE", "PT_Dashboard")], IFACE: [row(DASH, "INTERFACE", "PT_Dashboard")]},
            seeds={DASH: "seed"}, max_objects=2)
    exc = err.value
    assert exc.code == "precedent_cap_exceeded" and exc.max_objects == 2 and exc.needed == 3
    assert {r["name"] for r in exc.required} == {"PT_ProjectList", "PT_interface1"}
    assert "refusing to drop a required object" in str(exc) and "max_objects is 2" in str(exc)


async def test_a_plan_that_exactly_fits_the_cap_is_fine(tmp_path):
    plan, _ = await plan_for(
        tmp_path, pending=pending_of(pend(DASH, "PT_Dashboard", "INTERFACE", "2", "1"), pend(PLIST, "PT_ProjectList", "INTERFACE", "1")),
        deps={PLIST: [row(DASH, "INTERFACE", "PT_Dashboard")]}, seeds={DASH: "seed"}, max_objects=2)
    assert len(plan.final) == 2 and plan.capped is False


async def test_dependents_stop_at_the_cap_but_precedents_never_do(tmp_path):
    plan, _ = await plan_for(
        tmp_path, pending=pending_of(pend(PROJECT, "Project", "RECORD_TYPE", "6", "5"),
                                     pend(DASH, "PT_Dashboard", "INTERFACE", "2", "1")),
        deps={PROJECT: PROJECT_DEPENDENTS}, seeds={PROJECT: "seed"}, max_objects=1,
        summaries={PROJECT: summary(PROJECT, "Project", "RECORD_TYPE")})
    assert plan.capped and plan.included_dependents == []
    assert any("over max_objects=1" in r["reason"] for r in plan.excluded_dependents)


# --------------------------------------------------------------------------- #
# Special cases
# --------------------------------------------------------------------------- #
async def test_a_cdt_precedent_goes_to_review_not_into_the_package(tmp_path):
    cdt = "{urn:com:appian:types:PT}PT_Row"
    inv = {**pt_inventory(), cdt: {"name": "PT_Row", "type": "DATA_TYPE", "typeReference": cdt}}
    plan, _ = await plan_for(
        tmp_path, world=interface_world("a!textField(label: \"x\")"), inventory=inv,
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(cdt, "PT_Row", "DATA_TYPE", "v7", None, source="cdt")),
        deps={cdt: [row(IFACE, "INTERFACE", "PT_interface1")]}, eligible={IFACE: "x"})
    assert plan.required == [] and [r["name"] for r in plan.final] == ["PT_interface1"]
    (item,) = plan.review_items
    assert item["kind"] == "cdt_precedent" and "unverified" in item["reason"] and item["object"]["name"] == "PT_Row"


async def test_a_plugin_smart_service_node_is_required_but_not_packageable(tmp_path):
    plan, _ = await plan_for(
        tmp_path, pending=pending_of(pend(PT_TESTTT, "PT_testtt", "PROCESS_MODEL", "4.0")), deps={},
        eligible={PT_TESTTT: "x"})
    (item,) = plan.required_but_not_packageable
    assert item["kind"] == "plugin_smart_service" and item["type"] == PLUGIN_NODE
    assert item["required_by"] == "PT_testtt" and "target needs the plug-in" in item["reason"]
    assert [r["name"] for r in plan.final] == ["PT_testtt"]


async def test_a_group_or_folder_precedent_is_required_but_not_packageable(tmp_path):
    group, folder = "g-0000f098-0001", "f-0000f098-0002"
    inv = {**pt_inventory(), group: {"name": "PT Users", "type": "GROUP"}, folder: {"name": "PT Docs", "type": "FOLDER"}}
    plan, _ = await plan_for(
        tmp_path, world=interface_world("a!textField()"), inventory=inv,
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(group, "PT Users", "GROUP", "1"),
                           pend(folder, "PT Docs", "FOLDER", "1")),
        deps={group: [row(IFACE, "INTERFACE", "PT_interface1")], folder: [row(IFACE, "INTERFACE", "PT_interface1")]},
        eligible={IFACE: "x"})
    assert {(r["name"], r["kind"]) for r in plan.required_but_not_packageable} == {("PT Users", "group"), ("PT Docs", "folder")}
    assert plan.required == [] and len(plan.final) == 1


async def test_a_record_type_outside_the_application_is_required_but_not_packageable(tmp_path):
    other = "aaaaaaaa-1111-4222-8333-444444444444"
    plan, _ = await plan_for(
        tmp_path, world=interface_world(f"a!f('recordType!{{{other}}}Elsewhere')"),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3")), deps={}, eligible={IFACE: "x"})
    (item,) = plan.required_but_not_packageable
    assert item["kind"] == "outside_application" and item["uuid"] == other and item["required_by"] == "PT_interface1"


async def test_a_foreign_precedent_is_a_conflict_candidate_not_a_required_object(tmp_path):
    for classes in (["foreign"], ["claimed_by_other"], ["foreign", "system"]):
        plan, _ = await plan_for(
            tmp_path, world=interface_world(USES_REV),
            pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(PT_REV, "PT_rev", "CONSTANT", "1")),
            deps={PT_REV: [row(IFACE, "INTERFACE", "PT_interface1")]}, eligible={IFACE: "x"},
            classes={IFACE: ["mine"], PT_REV: classes})
        assert plan.required == [] and [r["name"] for r in plan.final] == ["PT_interface1"], classes
        (c,) = plan.conflict_candidates
        assert c["name"] == "PT_rev" and c["classes"] == sorted(set(classes)) and c["required_by"] == "PT_interface1"
        assert "conflict" in c["reason"] and "Phase 5" in c["reason"]


async def test_a_precedent_with_both_mine_and_foreign_saves_is_included_and_flagged(tmp_path):
    plan, _ = await plan_for(
        tmp_path, world=interface_world(USES_REV),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(PT_REV, "PT_rev", "CONSTANT", "1")),
        deps={PT_REV: [row(IFACE, "INTERFACE", "PT_interface1")]}, eligible={IFACE: "x"},
        classes={IFACE: ["mine"], PT_REV: ["mine", "foreign"]})
    assert names(plan.required) == ["PT_rev"] and plan.required[0]["note"]
    assert plan.conflict_candidates[0]["included"] is True


async def test_without_attribution_a_precedent_is_included_and_says_so(tmp_path):
    plan, _ = await plan_for(
        tmp_path, world=interface_world(USES_REV),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(PT_REV, "PT_rev", "CONSTANT", "1")),
        deps={PT_REV: [row(IFACE, "INTERFACE", "PT_interface1")]}, eligible={IFACE: "x"}, classes={})
    assert plan.required[0]["reason"] == "required by PT_interface1 (attribution unavailable)"


# --------------------------------------------------------------------------- #
# The cross-check: dependents against the parsed definition
# --------------------------------------------------------------------------- #
def test_cons_inside_a_string_literal_is_not_extracted():
    d = Definition(data={}, expression='a!richTextItem(text: "see cons!PT_rev and rule!PT_revc")', token="1")
    assert full_references("INTERFACE", d, pt_inventory())["uuids"] == []
    d = Definition(data={}, expression='a!f(cons!PT_rev, "cons!PT_ARTIFACTS_FOLDER") /* rule!PT_revc */', token="1")
    assert full_references("INTERFACE", d, pt_inventory())["uuids"] == [PT_REV]


def test_full_references_cover_records_fields_constants_rules_and_unresolved_names():
    expr = ("a!f('recordType!{bb89681e-bbb8-4ca2-bb16-0b621363761b}Project.fields.{5d5679e7-ddc3-43ec-bb10-256e2a65166e}name1', "
            "cons!PT_rev, rule!PT_revc(), cons!Nowhere)")
    refs = full_references("INTERFACE", Definition(data={}, expression=expr, token="1"), pt_inventory())
    assert refs["uuids"] == [PROJECT, PT_REV, PT_REVC]
    assert [u["name"] for u in refs["unresolved"]] == ["Nowhere"]


def test_a_process_model_definition_gives_variables_nodes_and_plugin_nodes():
    refs = full_references("PROCESS_MODEL", Definition(data=pm_body(draft=False), token="4.0"), pt_inventory())
    assert refs["uuids"] == [PT_ARTIFACTS_FOLDER]                                  # cons!PT_rev is inside a string
    assert [p["type"] for p in refs["plugin_nodes"]] == [PLUGIN_NODE]


def test_a_record_types_relationships_reference_other_record_types():
    data = {"relationships": [{"relationshipUuid": "r1", "relationshipName": "customer", "targetRecordTypeUuid": CUSTOMER}]}
    assert full_references("RECORD_TYPE", Definition(data=data, token="6"), pt_inventory())["uuids"] == [CUSTOMER]


async def test_a_disagreement_between_the_two_sources_is_recorded(tmp_path):
    # dependents say the interface uses PT_rev; its definition does not mention it
    plan, _ = await plan_for(
        tmp_path, world=interface_world('a!textField(label: "plain")'),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(PT_REV, "PT_rev", "CONSTANT", "1")),
        deps={PT_REV: [row(IFACE, "INTERFACE", "PT_interface1")]}, eligible={IFACE: "x"})
    (d,) = plan.disagreements
    assert d["x"]["name"] == "PT_interface1" and d["y"]["name"] == "PT_rev"
    assert d["dependents_say"] is True and d["parsed_definition_says"] is False
    assert names(plan.required) == ["PT_rev"]                                      # dependents are the primary source


async def test_a_reference_only_the_parse_finds_is_recorded_and_not_added(tmp_path):
    plan, _ = await plan_for(
        tmp_path, world=interface_world(USES_REV),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(PT_REV, "PT_rev", "CONSTANT", "1")),
        deps={PT_REV: [APP_ROW]}, eligible={IFACE: "x"})
    (d,) = plan.disagreements
    assert d["dependents_say"] is False and d["parsed_definition_says"] is True
    assert plan.required == []


async def test_when_dependents_cannot_be_read_the_parsed_reference_is_used_and_the_failure_is_listed(tmp_path):
    plan, _ = await plan_for(
        tmp_path, world=interface_world(USES_REV),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(PT_REV, "PT_rev", "CONSTANT", "1")),
        deps={PT_REV: McpToolError("API error (HTTP 500)", server="s", tool="getObjectDependents")}, eligible={IFACE: "x"})
    assert [f["name"] for f in plan.lookup_failures] == ["PT_rev"]
    assert names(plan.required) == ["PT_rev"] and plan.disagreements == []


async def test_a_plain_text_dependents_answer_is_a_lookup_failure_not_an_empty_list(tmp_path):
    plan, _ = await plan_for(
        tmp_path, world=interface_world(USES_REV),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(PT_REV, "PT_rev", "CONSTANT", "1")),
        deps={}, eligible={IFACE: "x"}, getObjectDependents="Error: object not found")
    assert {f["name"] for f in plan.lookup_failures} >= {"PT_rev"}


async def test_everything_in_a_plan_exists_in_the_inventory(tmp_path):
    ghost = "ffffffff-0000-4000-8000-000000000000"
    plan, _ = await plan_for(
        tmp_path, world=interface_world(USES_REV),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(PT_REV, "PT_rev", "CONSTANT", "1")),
        deps={PT_REV: [row(IFACE, "INTERFACE", "PT_interface1"), row(ghost, "INTERFACE", "Ghost")],
              IFACE: [row(ghost, "INTERFACE", "Ghost"), row(TASK, "FOLDER", "A folder"), APP_ROW]},
        eligible={IFACE: "x"})
    inv = pt_inventory()
    assert all(r["uuid"] in inv for r in plan.final)
    assert ghost not in {r["uuid"] for r in plan.final} | {r["uuid"] for r in plan.excluded_dependents}


# --------------------------------------------------------------------------- #
# Calls: sequential, one per pending object, cached
# --------------------------------------------------------------------------- #
async def test_dependents_are_read_once_per_pending_object_one_at_a_time(tmp_path):
    plan, hub = await plan_for(
        tmp_path, world=interface_world(USES_REV),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3"), pend(PT_REV, "PT_rev", "CONSTANT", "1"),
                           pend(PT_REVC, "PT_revc", "EXPRESSION_RULE", "6")),
        deps={PT_REV: [row(IFACE, "INTERFACE", "PT_interface1")]}, seeds={PROJECT: "seed"}, eligible={IFACE: "x"})
    asked = [a["object"] for a in hub.args_for("getObjectDependents")]
    assert sorted(asked) == sorted([IFACE, PT_REV, PT_REVC, PROJECT]) and len(asked) == len(set(asked))
    assert hub.max_in_flight == 1
    assert all(c["cached"] is False for c in plan.calls)


async def test_only_read_tools_are_called(tmp_path):
    _, hub = await plan_for(
        tmp_path, world=interface_world(USES_REV),
        pending=pending_of(pend(IFACE, "PT_interface1", "INTERFACE", "3")), deps={}, eligible={IFACE: "x"})
    assert {t for _, t, _ in hub.calls} <= {"getObjectDependents", "getInterface"}
