"""The diff engine (Phase 3): what changed between two versions of an object.

Fixtures are real responses from the live Dev MCP (see diff_fixtures.py and
docs/object-picking/spike-findings.md): PT_Dashboard v1/v2, Project v5/v6, the
PT_testtt process model, and PT_interface1's empty first version.
"""

from __future__ import annotations

import pytest

from diff_fixtures import (
    CUSTOMER_REL, INTEGRATION, NAME_FIELD, PLUGIN_NODE, REGION_FIELD, constant_body, diff_hub, diff_world,
    integration_body, inventory, project_fields, project_record_type,
)
from evidence_support import ctx_for, dt
from picker_diff import (
    NON_FIELD_RECORD_CHANGE, ChangeSummary, Definition, DefinitionFetcher, DiffError, SummaryRun, extract_inputs,
    extract_references, multiset_diff, read_expression_response, resolve_references, scan_sail,
    summarize_changes, summarize_definitions, summarize_versions,
)
from picker_evidence import PendingObject, PendingResult, Version
from picking_support import CUSTOMER, PROJECT, PT_ARTIFACTS_FOLDER, PT_DASHBOARD, PT_INTERFACE1, PT_PROJECTLIST, PT_REV, PT_TESTTT


@pytest.fixture
def world():
    return diff_world()


@pytest.fixture
def hub(world):
    return diff_hub(world)


@pytest.fixture
def fetcher(hub, tmp_path):
    return DefinitionFetcher(ctx_for(hub), tmp_path / "run")


async def summary(fetcher, obj_type, uuid, name, old, new, inv=None):
    return await summarize_versions(
        fetcher, obj_type=obj_type, uuid=uuid, name=name, old_token=old, new_token=new,
        inventory=inv if inv is not None else inventory(),
    )


# --------------------------------------------------------------------------- #
# Reading SAIL: string literals are text, not references
# --------------------------------------------------------------------------- #
def test_scan_sail_blanks_literals_and_keeps_their_text():
    code, lits = scan_sail('a!f(text: "cons!X says ""hi""", b: rule!Y())')
    assert 'cons!X' not in code and "rule!Y" in code
    assert lits == ['cons!X says "hi"']


def test_scan_sail_drops_comments():
    code, lits = scan_sail('a!f(/* cons!Hidden */ cons!Shown) /* "not a literal" */')
    assert "cons!Hidden" not in code and "cons!Shown" in code and lits == []


def test_scan_sail_keeps_single_quoted_record_references_as_code():
    code, _ = scan_sail("a!queryRecordType(recordType: 'recordType!{bb89681e-bbb8-4ca2-bb16-0b621363761b}Project')")
    assert "recordType!{bb89681e-bbb8-4ca2-bb16-0b621363761b}Project" in code


def test_extract_references_finds_records_fields_constants_and_rules_by_their_identifier():
    code, _ = scan_sail(
        "a!f(\n"
        " 'recordType!{bb89681e-bbb8-4ca2-bb16-0b621363761b}Project.fields.{5d5679e7-ddc3-43ec-bb10-256e2a65166e}name1',\n"
        " 'recordType!{bb89681e-bbb8-4ca2-bb16-0b621363761b}Project.relationships."
        "{1c4f72b8-b444-43df-af42-64e62fc3cc82}customer',\n"
        " cons!PT_REV, rule!PT_ProjectList(), type!{urn:com:appian:types:PT}PT_Row()\n)")
    refs = {(r["kind"], r["uuid"] or r["name"]) for r in extract_references(code)}
    assert ("recordType", "bb89681e-bbb8-4ca2-bb16-0b621363761b") in refs
    assert ("recordTypeField", "5d5679e7-ddc3-43ec-bb10-256e2a65166e") in refs
    assert ("recordTypeRelationship", CUSTOMER_REL) in refs
    assert ("constant", "PT_REV") in refs and ("rule", "PT_ProjectList") in refs and ("type", "PT_Row") in refs


def test_extract_inputs_in_order_of_first_use():
    assert extract_inputs("a!f(ri!title, ri!subtitle, ri!title)") == ["title", "subtitle"]


def test_references_resolve_against_the_inventory_by_uuid_or_name():
    refs = extract_references("cons!PT_rev rule!PT_ProjectList() cons!Nope "
                              "recordType!{bb89681e-bbb8-4ca2-bb16-0b621363761b}Project")
    resolved = {r["name"]: r for r in resolve_references(refs, inventory())}
    assert resolved["PT_rev"]["resolved_uuid"] == PT_REV
    assert resolved["PT_ProjectList"]["resolved_uuid"] == PT_PROJECTLIST
    assert resolved["Project"]["resolved_uuid"] == PROJECT
    assert resolved["Nope"]["resolved"] is False


def test_multiset_diff_counts_repeats():
    assert multiset_diff(["a", "a", "b"], ["a", "c"]) == (["c"], ["a", "b"])


# --------------------------------------------------------------------------- #
# Interface: PT_Dashboard v1 -> v2
# --------------------------------------------------------------------------- #
async def test_dashboard_v1_to_v2_shows_the_text_that_changed(fetcher):
    s = await summary(fetcher, "INTERFACE", PT_DASHBOARD, "PT_Dashboard", "1", "2")
    assert s.status == "ok" and not s.is_new and not s.is_breaking
    assert s.added_terms == ["Project Tracker"] and s.removed_terms == ["Project Tracker Dashboard"]
    assert s.version_range == {"from": "1", "to": "2"}
    assert 'added text "Project Tracker"' in s.summary_text and 'removed text "Project Tracker Dashboard"' in s.summary_text
    # the rule it calls is recorded (extraction only), and it did not change
    assert [(r["name"], r["resolved_uuid"]) for r in s.referenced_identifiers] == [("PT_ProjectList", PT_PROJECTLIST)]
    assert s.details["added_references"] == [] and s.details["removed_references"] == []


async def test_expression_files_are_written_in_the_run_directory_and_removed(fetcher, world, tmp_path):
    await summary(fetcher, "INTERFACE", PT_DASHBOARD, "PT_Dashboard", "1", "2")
    paths = [args["expressionFilePath"] for tool, args in world.getter_calls if tool == "getInterface"]
    assert len(paths) == len(set(paths)) == 2                                   # a fresh file per call
    assert all(str(tmp_path / "run") in p for p in paths)
    assert list((tmp_path / "run").iterdir()) == []                             # nothing left behind


async def test_interface_gaining_inputs_is_not_breaking(fetcher):
    s = await summary(fetcher, "INTERFACE", PT_INTERFACE1, "PT_interface1", "2", "3")
    assert s.details["inputs"]["added"] == ["title", "subtitle"] and not s.is_breaking
    assert "title" in s.added_terms and "PT interface 1" in s.removed_terms
    assert "added input" in s.summary_text


async def test_interface_losing_an_input_is_breaking(fetcher):
    s = await summary(fetcher, "INTERFACE", PT_INTERFACE1, "PT_interface1", "3", "2")
    assert s.is_breaking and any('"title"' in r for r in s.breaking_reasons)
    assert s.details["inputs"]["removed"] == ["title", "subtitle"]


async def test_input_type_change_is_breaking(world, tmp_path):
    changed = [{"name": "title", "type": "Integer", "multiple": False}, {"name": "subtitle", "type": "Text", "multiple": False}]
    world.define(PT_INTERFACE1, "4", {"uuid": PT_INTERFACE1, "name": "PT_interface1", "inputs": changed}, "a!f(ri!title)")
    s = await summary(DefinitionFetcher(ctx_for(diff_hub(world)), tmp_path), "INTERFACE", PT_INTERFACE1, "PT_interface1", "3", "4")
    assert s.is_breaking and any("changed type" in r for r in s.breaking_reasons)


# --------------------------------------------------------------------------- #
# Empty bodies (spike 2): no file, no expressionFilePath
# --------------------------------------------------------------------------- #
async def test_an_empty_body_version_has_no_file_and_reads_as_empty(fetcher, world):
    s = await summary(fetcher, "INTERFACE", PT_INTERFACE1, "PT_interface1", "1", "2")
    assert s.added_terms == ["PT interface 1"] and s.removed_terms == []
    first = next(args for _, args in world.getter_calls if args.get("version") == "1")
    assert "expressionFilePath" in first                                       # we asked for a file; none was written


async def test_a_new_object_with_an_empty_body_is_summarised_as_new_and_empty(fetcher):
    s = await summary(fetcher, "INTERFACE", PT_INTERFACE1, "PT_interface1", None, "1")
    assert s.is_new and s.details["empty_body"] is True and "0 line(s)" in s.summary_text


def test_a_response_without_expression_file_path_means_an_empty_body():
    assert read_expression_response({"uuid": "x", "inputs": []}) == ""


def test_a_named_file_that_was_not_written_is_an_error_not_an_empty_body(tmp_path):
    with pytest.raises(DiffError):
        read_expression_response({"expressionFilePath": str(tmp_path / "missing.sail")})


async def test_a_stale_file_is_never_read_for_an_empty_version(hub, tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "expr-1.sail").write_text("STALE BODY FROM AN EARLIER RUN", encoding="utf-8")   # the name the next call will use
    definition = await DefinitionFetcher(ctx_for(hub), run_dir).fetch("INTERFACE", PT_INTERFACE1, "1")
    assert definition.expression == ""
    assert not (run_dir / "expr-1.sail").exists()                               # deleted before the call


async def test_a_stale_file_at_the_path_is_replaced_by_the_real_body(hub, tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "expr-1.sail").write_text("STALE", encoding="utf-8")
    definition = await DefinitionFetcher(ctx_for(hub), run_dir).fetch("INTERFACE", PT_DASHBOARD, "2")
    assert "STALE" not in definition.expression and "Project Tracker" in definition.expression


async def test_fetched_definitions_are_cached_per_version(fetcher, world):
    await fetcher.fetch("INTERFACE", PT_DASHBOARD, "1")
    await fetcher.fetch("INTERFACE", PT_DASHBOARD, "1")
    assert len(world.getter_calls) == 1


# --------------------------------------------------------------------------- #
# Record type: Project v5 -> v6
# --------------------------------------------------------------------------- #
async def test_project_v5_to_v6_is_a_field_rename_plus_a_new_relationship_and_not_breaking(fetcher):
    s = await summary(fetcher, "RECORD_TYPE", PROJECT, "Project", "5", "6")
    assert not s.is_breaking and s.breaking_reasons == []
    fields = s.details["fields"]
    assert fields["renamed"] == [{"uuid": NAME_FIELD, "from": "name", "to": "name1"}]
    assert fields["added"] == fields["removed"] == fields["type_changed"] == []
    assert [r["name"] for r in s.details["relationships"]["added"]] == ["customer"]
    assert "name1" in s.added_terms and "name" in s.removed_terms and "customer" in s.added_terms
    assert 'renamed field "name" to "name1"' in s.summary_text and 'added relationship "customer"' in s.summary_text
    assert "not breaking" in s.summary_text
    assert s.details["non_field_change"] is False


async def test_record_type_vocabulary_lists_every_field_name_and_label(fetcher):
    s = await summary(fetcher, "RECORD_TYPE", PROJECT, "Project", "5", "6")
    vocab = s.details["vocabulary"]
    assert {"status", "Status", "budget", "Budget", "Start Date", "Project Name"} <= set(vocab)


def _rt(version, **changes):
    data = project_record_type("6")
    data.update(changes)
    return Definition(data=data, token=version)


def _rt_summary(old, new):
    return summarize_definitions("RECORD_TYPE", PROJECT, "Project", old, new, inventory())


def test_an_added_field_is_additive_and_carries_its_name_and_label():
    fields = project_fields() + [{"uuid": REGION_FIELD, "fieldName": "region", "fieldType": "TEXT", "displayName": "Sales Region"}]
    s = _rt_summary(_rt("6"), _rt("7", fields=fields))
    assert not s.is_breaking and s.added_terms == ["region", "Sales Region"]
    assert s.summary_text == 'added field "region" ("Sales Region")'


def test_a_removed_field_is_breaking():
    s = _rt_summary(_rt("6"), _rt("7", fields=project_fields()[:-1]))
    assert s.is_breaking and any("customerId" in r for r in s.breaking_reasons)
    assert "customerId" in s.removed_terms


def test_a_field_type_change_is_breaking():
    fields = project_fields()
    fields[3] = {**fields[3], "fieldType": "TEXT"}
    s = _rt_summary(_rt("6"), _rt("7", fields=fields))
    assert s.is_breaking and any("changed type (DECIMAL to TEXT)" in r for r in s.breaking_reasons)


def test_a_label_change_is_not_breaking():
    fields = project_fields()
    fields[2] = {**fields[2], "displayName": "Project Status"}
    s = _rt_summary(_rt("6"), _rt("7", fields=fields))
    assert not s.is_breaking and "Project Status" in s.added_terms and "Status" in s.removed_terms


def test_a_removed_relationship_is_breaking():
    s = _rt_summary(_rt("6"), _rt("7", relationships=[]))
    assert s.is_breaking and any("customer" in r for r in s.breaking_reasons)


def test_list_column_changes_are_reported():
    s = _rt_summary(_rt("6"), _rt("7", listColumns=project_record_type("6")["listColumns"][:-1]))
    assert s.details["list_columns"]["removed"] and "list columns changed" in s.summary_text


def test_a_source_change_goes_to_review():
    s = _rt_summary(_rt("6"), _rt("7", tableName="PROJECT_V2"))
    assert any("source changed" in r for r in s.review_reasons) and "source changed" in s.summary_text


def test_a_version_change_with_no_field_level_difference_is_a_non_field_change_for_review():
    s = _rt_summary(_rt("6"), _rt("7"))
    assert s.summary_text == NON_FIELD_RECORD_CHANGE
    assert NON_FIELD_RECORD_CHANGE in s.review_reasons and s.details["non_field_change"] is True
    assert not s.is_breaking


def test_a_metadata_only_change_is_explained_not_non_field():
    s = _rt_summary(_rt("6"), _rt("7", description="New text"))
    assert s.details["non_field_change"] is False and "description changed" in s.summary_text
    assert NON_FIELD_RECORD_CHANGE not in s.review_reasons


def test_a_new_record_type_is_previewed_by_name_description_and_fields():
    s = _rt_summary(None, _rt("1"))
    assert s.is_new and "Project" in s.added_terms and "A project delivered for a customer." in s.added_terms
    assert "status" in s.added_terms and s.details["preview"]["fields"][0] == "id1"
    assert s.summary_text.startswith("new record type with 7 field(s)")


# --------------------------------------------------------------------------- #
# Process model: PT_testtt
# --------------------------------------------------------------------------- #
async def test_testtt_published_4_vs_draft_does_not_find_a_reference_inside_a_string(fetcher):
    s = await summary(fetcher, "PROCESS_MODEL", PT_TESTTT, "PT_testtt", "4.0", None)
    names = {r["name"] for r in s.referenced_identifiers}
    assert names == {"PT_ARTIFACTS_FOLDER"}                                    # `cons!PT_rev` is only text
    assert all(r["resolved_uuid"] == PT_ARTIFACTS_FOLDER for r in s.referenced_identifiers)
    assert s.version_range == {"from": "4.0", "to": "current"}


async def test_testtt_node_change_is_found_and_the_plugin_node_goes_to_review(fetcher):
    s = await summary(fetcher, "PROCESS_MODEL", PT_TESTTT, "PT_testtt", "4.0", None)
    assert [n["name"] for n in s.details["nodes_changed"]] == ["Save Rule"]
    assert any('a!save(cons!PT_rev, "draft")' in t for t in s.added_terms)
    assert any("plug-in" in r for r in s.review_reasons)
    assert s.details["plugin_nodes"] == [{"uuid": "11111111-aaaa-4aaa-8aaa-000000000002", "name": "Save Rule", "type": PLUGIN_NODE}]
    assert not s.is_breaking


def test_removing_a_process_parameter_or_node_is_breaking(world):
    old = Definition(world.bodies[(PT_TESTTT, "4.0")], token="4.0")
    data = world.bodies[(PT_TESTTT, "4.0")]
    trimmed = {**data, "processVariables": [v for v in data["processVariables"] if v["name"] != "ruleUuid"],
               "nodes": data["nodes"][:2]}
    s = summarize_definitions("PROCESS_MODEL", PT_TESTTT, "PT_testtt", old, Definition(trimmed, token="5.0"), inventory())
    assert s.is_breaking
    assert any('parameter "ruleUuid" was removed' in r for r in s.breaking_reasons)
    assert any('node "Script Task" was removed' in r for r in s.breaking_reasons)


def test_a_new_required_parameter_is_breaking_and_an_added_node_is_not(world):
    data = world.bodies[(PT_TESTTT, "4.0")]
    old = Definition(data, token="4.0")
    new_data = {**data,
                "processVariables": data["processVariables"] + [{"name": "owner", "type": "Text", "isParameter": True, "isRequired": True}],
                "nodes": data["nodes"] + [{"uuid": "22222222-aaaa-4aaa-8aaa-000000000009", "type": "core.16",
                                           "name": {"en_US": "Notify Owner"}, "data": {}}]}
    s = summarize_definitions("PROCESS_MODEL", PT_TESTTT, "PT_testtt", old, Definition(new_data, token="5.0"), inventory())
    assert s.is_breaking and s.breaking_reasons == ['new required parameter "owner"']
    assert "owner" in s.added_terms and "Notify Owner" in s.added_terms


def test_a_new_process_model_is_previewed(world):
    s = summarize_definitions("PROCESS_MODEL", PT_TESTTT, "PT_testtt", None, Definition(world.bodies[(PT_TESTTT, "4.0")], token="1.0"), inventory())
    assert s.is_new and "Save Rule" in s.added_terms and "ruleUuid" in s.added_terms
    assert s.summary_text == "new process model with 3 node(s) and 2 variable(s)"
    assert any("plug-in" in r for r in s.review_reasons)


# --------------------------------------------------------------------------- #
# Constant, integration, web API
# --------------------------------------------------------------------------- #
async def test_constant_value_change_goes_to_review_and_is_not_breaking(world, tmp_path):
    world.define(PT_REV, "2", constant_body("two"))
    s = await summary(DefinitionFetcher(ctx_for(diff_hub(world)), tmp_path), "CONSTANT", PT_REV, "PT_rev", "1", "2")
    assert s.added_terms == ["two"] and s.removed_terms == ["one"] and not s.is_breaking
    assert any("customization file" in r for r in s.review_reasons) and s.summary_text == "changed value"


async def test_constant_type_change_is_breaking(world, tmp_path):
    world.define(PT_REV, "2", constant_body("1", type_="Integer"))
    s = await summary(DefinitionFetcher(ctx_for(diff_hub(world)), tmp_path), "CONSTANT", PT_REV, "PT_rev", "1", "2")
    assert s.is_breaking and "constant type changed" in s.breaking_reasons


async def test_integration_v1_to_v2_reports_the_property_and_ignores_the_static_schema(world, tmp_path):
    world.define(INTEGRATION, "1", integration_body(None))
    world.define(INTEGRATION, "2", integration_body("/applications/x/interfaces"))
    s = await summary(DefinitionFetcher(ctx_for(diff_hub(world)), tmp_path), "INTEGRATION", INTEGRATION, "S_Get_Interfaces", "1", "2", {})
    assert s.details["config"]["added"] == {"properties.relativePath": "/applications/x/interfaces"}
    assert "set properties.relativePath" in s.summary_text and "/applications/x/interfaces" in s.added_terms
    assert not s.is_breaking and not any("schema" in p for p in s.details["config"]["added"])


async def test_integration_output_handling_change_goes_to_review(world, tmp_path):
    world.define(INTEGRATION, "1", {**integration_body("/a"), "responseParsing": "json"})
    world.define(INTEGRATION, "2", {**integration_body("/a"), "responseParsing": "xml"})
    s = await summary(DefinitionFetcher(ctx_for(diff_hub(world)), tmp_path), "INTEGRATION", INTEGRATION, "S_Get_Interfaces", "1", "2", {})
    assert any("output handling changed" in r for r in s.review_reasons)


async def test_web_api_expression_change_goes_to_review(world, tmp_path):
    uuid = "0aaaaaaa-0000-4000-8000-0000000000aa"
    world.define(uuid, "1", {"uuid": uuid, "name": "S_api", "inputs": []}, 'a!httpResponse(body: "one")')
    world.define(uuid, "2", {"uuid": uuid, "name": "S_api", "inputs": []}, 'a!httpResponse(body: "two")')
    s = await summary(DefinitionFetcher(ctx_for(diff_hub(world)), tmp_path), "WEB_API", uuid, "S_api", "1", "2", {})
    assert any("web API definition changed" in r for r in s.review_reasons)
    assert "two" in s.added_terms and "one" in s.removed_terms


# --------------------------------------------------------------------------- #
# Failures and unknowns
# --------------------------------------------------------------------------- #
async def test_a_plain_text_getter_answer_gives_an_unavailable_summary_not_an_exception(world, tmp_path):
    hub = diff_hub(world, getRecordType="Error: record type is being edited")
    s = await summary(DefinitionFetcher(ctx_for(hub), tmp_path), "RECORD_TYPE", PROJECT, "Project", "5", "6")
    assert s.status == "unavailable" and s.is_breaking and s.review_reasons
    assert s.summary_text.startswith("changed, details unavailable")
    assert s.version_range == {"from": "5", "to": "6"}


async def test_a_getter_error_gives_an_unavailable_summary(fetcher):
    s = await summary(fetcher, "RECORD_TYPE", PROJECT, "Project", "5", "99")           # no such version
    assert s.status == "unavailable" and s.is_breaking


def test_an_unsupported_type_has_no_diff():
    with pytest.raises(DiffError):
        summarize_definitions("SITE", "u", "S", None, Definition({}), {})


# --------------------------------------------------------------------------- #
# summarize_changes: choosing versions, CDTs, limits, ordering
# --------------------------------------------------------------------------- #
def _pending(uuid, name, type_, tokens, *, previous=None, never_published=False, source="versions", ledger=None):
    versions = [Version(t, t == "", "admin.user", dt("2026-11-24T12:00:00Z")) for t in tokens]
    return PendingObject(
        uuid=uuid, name=name, type=type_, source=source, basis="baseline", pending=versions,
        ledger_token=ledger if ledger is not None else next((t for t in reversed(tokens) if t), None),
        never_published=never_published, previous_token=previous,
    )


def _pending_result(*objects):
    r = PendingResult(app_uuid="app", env="target", baseline=None, baseline_source=None, scan_from_date=None)
    r.objects = list(objects)
    return r


async def test_summarize_changes_reads_previous_version_and_newest_pending_version(hub, tmp_path):
    pending = _pending_result(_pending(PT_DASHBOARD, "PT_Dashboard", "INTERFACE", ["2"], previous="1"))
    run = await summarize_changes(ctx_for(hub), pending, None, inventory(), tmpdir=tmp_path / "t")
    (s,) = run.summaries
    assert s.version_range == {"from": "1", "to": "2"} and s.added_terms == ["Project Tracker"]


async def test_the_first_published_version_is_a_new_object(hub, tmp_path):
    pending = _pending_result(_pending(PT_DASHBOARD, "PT_Dashboard", "INTERFACE", ["1"], previous=None))
    (s,) = (await summarize_changes(ctx_for(hub), pending, None, inventory(), tmpdir=tmp_path / "t")).summaries
    assert s.is_new and "Project Tracker Dashboard" in s.added_terms


async def test_a_never_published_process_model_reads_its_current_definition_and_warns(hub, tmp_path):
    pending = _pending_result(_pending(PT_TESTTT, "PT_testtt", "PROCESS_MODEL", [""], never_published=True, ledger=None))
    (s,) = (await summarize_changes(ctx_for(hub), pending, None, inventory(), tmpdir=tmp_path / "t")).summaries
    assert s.is_new and any("never published" in r for r in s.review_reasons)
    assert s.version_range["from"] is None and s.version_range["to"] == "current"


async def test_the_version_attributed_to_the_ticket_is_the_new_side(hub, tmp_path):
    class V:
        def __init__(self, token, klass):
            self.token, self.klass = token, klass

    class Obj:
        versions = [V("3", "foreign"), V("2", "mine")]

    class Attr:
        def by_uuid(self):
            return {PT_INTERFACE1: Obj()}

    pending = _pending_result(_pending(PT_INTERFACE1, "PT_interface1", "INTERFACE", ["2", "3"], previous="1"))
    (s,) = (await summarize_changes(ctx_for(hub), pending, Attr(), inventory(), tmpdir=tmp_path / "t")).summaries
    assert s.version_range == {"from": "1", "to": "2"}


async def test_a_custom_data_type_is_changed_with_details_unavailable_and_breaking(hub, tmp_path):
    cdt = _pending("{urn:com:appian:types:PT}PT_Row", "PT_Row", "DATA_TYPE", ["v7"], source="cdt")
    (s,) = (await summarize_changes(ctx_for(hub), _pending_result(cdt), None, inventory(), tmpdir=tmp_path / "t")).summaries
    assert s.is_breaking and "details unavailable" in s.summary_text and "lastModifiedAt 2026-11-24" in s.summary_text
    assert s.details["unavailable"] and any("DB scripts" in r for r in s.review_reasons)
    assert hub.calls == []                                                      # no call is made for a CDT


async def test_an_object_with_no_history_or_unsupported_type_is_unavailable(hub, tmp_path):
    no_hist = _pending("g1", "Group", "GROUP", ["1"], source="no_history")
    site = _pending("s1", "S_site", "SITE", ["1"])
    run = await summarize_changes(ctx_for(hub), _pending_result(no_hist, site), None, inventory(), tmpdir=tmp_path / "t")
    assert [s.status for s in run.summaries] == ["unavailable", "unavailable"] and all(s.is_breaking for s in run.summaries)
    assert hub.calls == []


async def test_the_object_limit_skips_the_rest_and_says_so(hub, tmp_path):
    objs = [_pending(PT_DASHBOARD, "PT_Dashboard", "INTERFACE", ["2"], previous="1"),
            _pending(PROJECT, "Project", "RECORD_TYPE", ["6"], previous="5")]
    run = await summarize_changes(ctx_for(hub), _pending_result(*objs), None, inventory(), tmpdir=tmp_path / "t", max_objects=1)
    assert len(run.summaries) == 1 and run.skipped == [
        {"uuid": PROJECT, "name": "Project", "reason": "over the 1 object limit"}]
    assert run.to_dict()["count"] == 1


async def test_summaries_are_read_sequentially(hub, tmp_path):
    objs = [_pending(PT_DASHBOARD, "PT_Dashboard", "INTERFACE", ["2"], previous="1"),
            _pending(PROJECT, "Project", "RECORD_TYPE", ["6"], previous="5"),
            _pending(PT_TESTTT, "PT_testtt", "PROCESS_MODEL", ["4.0"], previous=None)]
    run = await summarize_changes(ctx_for(hub), _pending_result(*objs), None, inventory(), tmpdir=tmp_path / "t")
    assert len(run.summaries) == 3 and hub.max_in_flight == 1


async def test_summaries_make_only_read_calls(hub, tmp_path):
    objs = [_pending(PT_DASHBOARD, "PT_Dashboard", "INTERFACE", ["2"], previous="1")]
    await summarize_changes(ctx_for(hub), _pending_result(*objs), None, inventory(), tmpdir=tmp_path / "t")
    assert {tool for _, tool, _ in hub.calls} == {"getInterface"}


def test_a_change_summary_serialises_every_field():
    s = ChangeSummary(uuid="u", name="n", type="INTERFACE")
    assert set(s.to_dict()) >= {"added_terms", "removed_terms", "referenced_identifiers", "is_new", "is_breaking",
                                "version_range", "summary_text", "status", "breaking_reasons", "review_reasons"}
    assert SummaryRun().to_dict() == {"count": 0, "summaries": [], "foreign": [], "basis": {}, "skipped": []}

