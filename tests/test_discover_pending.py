"""discover_pending: which objects have versions that have not shipped yet.

Run against the fake Appian in evidence_support, which follows the live shapes:
date-only `lastModifiedFrom`, 50-per-page `listObjects`, newest-first versions,
process model drafts with `version: ""`, and custom data types with no history.
"""

from __future__ import annotations

import logging
import re

import pytest

from evidence_support import (
    ADMIN, APP, ENV, FakeCdt, World, config, ctx_for, dt, evidence_hub, inventory, ledger_in, pt_world, ver,
)
from picker_evidence import (
    EvidenceConfig, Version, discover_pending, evaluate_versions, parse_ts, token_key,
)
from picking_support import (
    CUSTOMER, PROJECT, PT_ARTIFACTS_FOLDER, PT_INTERFACE1, PT_REV, PT_REVAN_TEST, PT_REVC, PT_TESTTT, TASK,
)

BASELINE = dt("2026-11-20T00:00:00Z")
CDT = "{urn:com:appian:types:PT}PT_Order"
CDT2 = "{urn:com:appian:types:PT}PT_OrderLine"


async def discover(world, ledger, cfg=None, *, inv=None, baseline=BASELINE, name="Project Tracker"):
    if baseline is not None:
        ledger.set_baseline(APP, ENV, baseline)
    hub = evidence_hub(world)
    ctx = ctx_for(hub)
    result = await discover_pending(
        ctx, ledger, cfg or config(), app_uuid=APP, app_name=name, env=ENV,
        inventory=inv if inv is not None else inventory(),
    )
    return result, hub, ctx


@pytest.fixture
def ledger(tmp_path):
    return ledger_in(tmp_path)


def names(result):
    return {o.name for o in result.objects}


# --------------------------------------------------------------------------- #
# The Project Tracker picture
# --------------------------------------------------------------------------- #
async def test_pending_since_baseline_on_project_tracker(ledger):
    result, hub, _ = await discover(pt_world(), ledger)
    assert names(result) == {"PT_interface1", "PT_revc", "PT_rev", "PT_revan_test", "PT_testtt"}
    # Objects last saved before the baseline are scanned out, not pending.
    assert not {PROJECT, CUSTOMER, TASK} & {o.uuid for o in result.objects}
    by = result.by_uuid()
    assert [v.token for v in by[PT_INTERFACE1].pending] == ["3", "2", "1"]    # newest first
    assert by[PT_INTERFACE1].basis == "baseline" and by[PT_INTERFACE1].ledger_token == "3"
    assert result.baseline == BASELINE and result.baseline_source == "ledger"
    assert result.warnings == []


async def test_only_read_tools_are_called(ledger):
    _, hub, ctx = await discover(pt_world(), ledger)
    assert set(hub.tools()) <= {"listObjects", "listObjectVersions", "getCustomDataType"}
    assert ctx.calls["listObjects"] >= 1 and ctx.calls["listObjectVersions"] >= 1


async def test_calls_are_sequential_never_gathered(ledger):
    _, hub, _ = await discover(pt_world(), ledger)
    assert len(hub.calls) > 5
    assert hub.max_in_flight == 1


async def test_items_outside_the_inventory_are_counted_and_ignored(ledger):
    result, _, _ = await discover(pt_world(), ledger, baseline=dt("2026-10-01T00:00:00Z"))
    assert result.outside_inventory == 1   # the PT Users group
    assert "PT Users" not in names(result)


# --------------------------------------------------------------------------- #
# Date-only filter, boundaries and the 1 second tolerance
# --------------------------------------------------------------------------- #
async def test_scan_sends_a_date_only_filter_one_day_before_the_baseline(ledger):
    world = pt_world()
    _, _, _ = await discover(world, ledger, baseline=dt("2026-11-20T17:45:30Z"))
    sent = {args["lastModifiedFrom"] for args in world.scan_args}
    assert sent == {"2026-11-19"}
    assert all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) for s in sent)


async def test_scan_starts_before_the_earliest_shipped_time_when_that_is_older(ledger):
    world = pt_world()
    ledger.record_shipped(APP, ENV, PROJECT, "5", shipped_at=dt("2026-11-12T20:00:00Z"))
    result, _, _ = await discover(world, ledger, baseline=dt("2026-11-20T00:00:00Z"))
    assert {a["lastModifiedFrom"] for a in world.scan_args} == {"2026-11-11"}
    assert result.scan_from_date.isoformat() == "2026-11-11"


async def test_version_exactly_at_the_baseline_is_already_on_target(ledger):
    # Project v6 was saved 2026-11-18T11:49:04.483. "At or before" counts as shipped.
    result, _, _ = await discover(pt_world(), ledger, baseline=dt("2026-11-18T11:49:04.483Z"))
    assert PROJECT not in result.by_uuid()
    # One millisecond earlier and it is pending.
    ledger.set_baseline(APP, ENV, dt("2026-11-18T11:49:04.482Z"))
    result, _, _ = await discover(pt_world(), ledger, baseline=None)
    assert [v.token for v in result.by_uuid()[PROJECT].pending] == ["6"]


async def test_candidate_just_before_the_baseline_is_kept_within_one_second(ledger):
    # lastModifiedOn is 0.2 s before the baseline, but the rounded savedOn is 0.8 s after it.
    world = World()
    world.add("iface-edge", "S_Edge", "INTERFACE", [ver("1", ADMIN, "2026-11-20T10:00:01+00:00")],
              lmo="2026-11-20 10:00:00.600")
    inv = {"iface-edge": {"name": "S_Edge", "type": "INTERFACE"}}
    result, _, _ = await discover(world, ledger, inv=inv, baseline=dt("2026-11-20T10:00:00.800Z"))
    assert result.candidates == 1
    assert names(result) == {"S_Edge"}


async def test_candidate_more_than_one_second_before_the_baseline_is_dropped_in_code(ledger):
    # Same day, so the date-only filter lets it through; the exact time does not.
    world = World()
    world.add("iface-old", "S_Old", "INTERFACE", [ver("1", ADMIN, "2026-11-20T10:00:00+00:00")],
              lmo="2026-11-20 09:59:57.000")
    inv = {"iface-old": {"name": "S_Old", "type": "INTERFACE"}}
    result, hub, _ = await discover(world, ledger, inv=inv, baseline=dt("2026-11-20T10:00:00Z"))
    assert result.scanned == 1 and result.candidates == 0 and result.objects == []
    assert "listObjectVersions" not in hub.tools()


# --------------------------------------------------------------------------- #
# Paging
# --------------------------------------------------------------------------- #
def _many_interfaces(n):
    world = World()
    inv = {}
    for i in range(n):
        uuid = f"iface-{i:03d}"
        world.add(uuid, f"S_Iface{i:03d}", "INTERFACE", [ver("1", ADMIN, f"2026-11-21T10:{i % 60:02d}:{i // 60:02d}+00:00")])
        inv[uuid] = {"name": f"S_Iface{i:03d}", "type": "INTERFACE"}
    return world, inv


async def test_listobjects_is_paged_to_exhaustion_at_fifty(ledger):
    world, inv = _many_interfaces(120)
    result, hub, _ = await discover(world, ledger, inv=inv)
    assert [a["offset"] for a in hub.args_for("listObjects")] == [0, 50, 100]
    assert all(a["limit"] == 50 for a in hub.args_for("listObjects"))
    assert result.scanned == 120 and len(result.objects) == 120


def _minute(n: int) -> str:
    """Version n of the big object was saved n minutes after midnight on 2026-11-26."""
    return f"2026-11-26T{n // 60:02d}:{n % 60:02d}:00+00:00"


async def test_version_history_stops_paging_once_the_baseline_is_passed(ledger):
    world = World()
    world.add("big", "S_Big", "INTERFACE", [ver(str(n), ADMIN, _minute(n)) for n in range(1, 131)])
    inv = {"big": {"name": "S_Big", "type": "INTERFACE"}}
    # Versions 121..130 are newer than the baseline. Page 1 holds 130..81, which
    # already reaches versions at or before it, so page 2 is never requested.
    result, hub, _ = await discover(world, ledger, inv=inv, baseline=dt("2026-11-26T02:00:30Z"))
    assert [a["offset"] for a in hub.args_for("listObjectVersions")] == [0]
    assert [v.token for v in result.by_uuid()["big"].pending] == [str(n) for n in range(130, 120, -1)]


async def test_version_history_pages_through_when_everything_is_pending(ledger):
    world = World()
    world.add("big", "S_Big", "INTERFACE", [ver(str(n), ADMIN, _minute(n)) for n in range(1, 131)])
    inv = {"big": {"name": "S_Big", "type": "INTERFACE"}}
    result, hub, _ = await discover(world, ledger, inv=inv)
    assert [a["offset"] for a in hub.args_for("listObjectVersions")] == [0, 50, 100]
    assert len(result.by_uuid()["big"].pending) == 130


# --------------------------------------------------------------------------- #
# Shipped tokens and the savedOn fallback
# --------------------------------------------------------------------------- #
async def test_shipped_token_makes_only_newer_versions_pending(ledger):
    ledger.record_shipped(APP, ENV, PT_INTERFACE1, "2", shipped_at=dt("2026-11-24T13:00:00Z"))
    result, _, _ = await discover(pt_world(), ledger)
    obj = result.by_uuid()[PT_INTERFACE1]
    assert [v.token for v in obj.pending] == ["3"] and obj.basis == "token" and obj.shipped_token == "2"
    assert result.token_fallbacks == []


async def test_object_fully_shipped_is_not_pending(ledger):
    ledger.record_shipped(APP, ENV, PT_INTERFACE1, "3", shipped_at=dt("2026-11-24T13:00:00Z"))
    result, _, _ = await discover(pt_world(), ledger)
    assert PT_INTERFACE1 not in result.by_uuid()


async def test_token_missing_from_history_falls_back_to_saved_on_and_logs_it(ledger, caplog):
    # Someone deleted old versions: token "9" is not in the history. The shipped
    # row remembers when that version was saved, so the cutoff is exact.
    ledger.record_shipped(APP, ENV, PT_INTERFACE1, "9", shipped_at=dt("2026-11-24T13:00:00Z"),
                          version_saved_on=dt("2026-11-24T12:29:09Z"))
    with caplog.at_level(logging.WARNING, logger="appian.evidence"):
        result, _, _ = await discover(pt_world(), ledger)
    obj = result.by_uuid()[PT_INTERFACE1]
    assert obj.basis == "saved_on_fallback" and [v.token for v in obj.pending] == ["3"]
    assert result.token_fallbacks == [{
        "uuid": PT_INTERFACE1, "name": "PT_interface1", "shipped_token": "9",
        "cutoff": "2026-11-24T12:29:09+00:00", "cutoff_source": "version_saved_on",
    }]
    assert any("fell back to savedOn" in r.getMessage() and PT_INTERFACE1 in r.getMessage() for r in caplog.records)


async def test_fallback_without_a_recorded_saved_on_uses_the_shipped_time(ledger):
    ledger.record_shipped(APP, ENV, PT_INTERFACE1, "9", shipped_at=dt("2026-11-24T12:30:00Z"))
    result, _, _ = await discover(pt_world(), ledger)
    assert result.token_fallbacks[0]["cutoff_source"] == "shipped_at"
    assert [v.token for v in result.by_uuid()[PT_INTERFACE1].pending] == ["3"]


async def test_unparsable_shipped_token_also_falls_back(ledger):
    ledger.record_shipped(APP, ENV, PT_INTERFACE1, "abc", shipped_at=dt("2026-11-24T12:30:00Z"))
    result, _, _ = await discover(pt_world(), ledger)
    assert result.token_fallbacks and result.by_uuid()[PT_INTERFACE1].basis == "saved_on_fallback"


# --------------------------------------------------------------------------- #
# Process model drafts
# --------------------------------------------------------------------------- #
async def test_pm_draft_is_ignored_and_the_ledger_token_is_the_newest_published(ledger):
    result, _, _ = await discover(pt_world(), ledger)
    obj = result.by_uuid()[PT_TESTTT]
    assert [v.token for v in obj.pending] == ["4.0", "3.0", "2.0", "1.0"]
    assert all(not v.is_draft for v in obj.pending)
    assert obj.ledger_token == "4.0" and obj.never_published is False and obj.draft_newer_than_published is True
    assert [w["uuid"] for w in result.draft_warnings] == [PT_TESTTT]
    assert result.draft_warnings[0]["code"] == "draft_not_shipped"
    assert result.draft_warnings[0]["draft_saved_on"] == "2026-11-24T12:32:22.930000+00:00"


async def test_draft_newer_than_the_shipped_version_does_not_make_the_model_pending(ledger):
    ledger.record_shipped(APP, ENV, PT_TESTTT, "4.0", shipped_at=dt("2026-11-24T12:25:00Z"))
    result, _, _ = await discover(pt_world(), ledger)
    assert PT_TESTTT not in result.by_uuid()
    assert [w["uuid"] for w in result.draft_warnings] == [PT_TESTTT]   # still told it will not ship


async def test_draft_only_change_does_not_make_a_candidate(ledger):
    # Drafts do not move lastModifiedOn, so a model whose only news is a draft is
    # never even listed past the baseline.
    result, _, _ = await discover(pt_world(), ledger, baseline=dt("2026-11-24T12:25:00Z"))
    assert PT_TESTTT not in result.by_uuid()


async def test_never_published_model_counts_as_pending_through_its_draft(ledger):
    world = World()
    world.add("pm-new", "S_NewModel", "PROCESS_MODEL",
              [ver("", ADMIN, "2026-11-24T10:00:00+00:00", draft=True)], lmo="2026-11-24 10:00:00.000")
    inv = {"pm-new": {"name": "S_NewModel", "type": "PROCESS_MODEL"}}
    result, _, _ = await discover(world, ledger, inv=inv)
    obj = result.by_uuid()["pm-new"]
    assert obj.never_published is True and obj.ledger_token is None
    assert [v.is_draft for v in obj.pending] == [True]
    assert result.draft_warnings == []   # the draft IS what ships here


# --------------------------------------------------------------------------- #
# Custom data types
# --------------------------------------------------------------------------- #
def _cdt_world(modified="2026-11-24T10:00:00+00:00", version_id="v-2"):
    world = World(list_twins=True)
    world.cdts[CDT] = FakeCdt(CDT, version_id, modified)
    # listObjects reports a CDT under its qualified name, plus a `?list` twin.
    world.add(CDT, "PT_Order", "DATA_TYPE", [], lmo=modified[:10] + " " + modified[11:19] + ".000", no_history=True)
    inv = {CDT: {"name": "PT_Order", "type": "DATA_TYPE", "typeReference": CDT}}
    return world, inv


async def test_cdt_modified_after_the_baseline_is_pending_with_its_version_id(ledger):
    world, inv = _cdt_world()
    result, hub, _ = await discover(world, ledger, inv=inv)
    obj = result.by_uuid()[CDT]
    assert obj.source == "cdt" and obj.ledger_token == "v-2" and obj.basis == "baseline"
    assert obj.pending[0].saved_on == dt("2026-11-24T10:00:00Z") and obj.pending[0].saved_by is None
    assert hub.args_for("getCustomDataType") == [{"typeReference": CDT}]
    assert "listObjectVersions" not in hub.tools()      # CDTs have no history
    assert result.outside_inventory == 0                # the ?list twin was skipped, not counted


async def test_cdt_older_than_the_baseline_is_not_pending(ledger):
    world, inv = _cdt_world(modified="2026-11-10T10:00:00+00:00")
    result, _, _ = await discover(world, ledger, inv=inv)
    assert CDT not in result.by_uuid()


async def test_cdt_compares_version_id_with_the_shipped_row(ledger):
    world, inv = _cdt_world()
    ledger.record_shipped(APP, ENV, CDT, "v-2", shipped_at=dt("2026-11-24T11:00:00Z"))
    result, _, _ = await discover(world, ledger, inv=inv)
    assert CDT not in result.by_uuid()

    ledger2 = ledger_in(ledger.path.parent.parent / "other")
    ledger2.record_shipped(APP, ENV, CDT, "v-1", shipped_at=dt("2026-11-23T11:00:00Z"))
    result, _, _ = await discover(world, ledger2, inv=inv)
    obj = result.by_uuid()[CDT]
    assert obj.basis == "cdt_version_id" and obj.shipped_token == "v-1"


async def test_unreadable_cdt_is_a_warning_not_a_crash(ledger):
    world, inv = _cdt_world()
    inv[CDT2] = {"name": "PT_OrderLine", "type": "DATA_TYPE", "typeReference": CDT2}   # not in the world
    result, _, _ = await discover(world, ledger, inv=inv)
    assert CDT in result.by_uuid() and CDT2 not in result.by_uuid()
    assert [w["code"] for w in result.warnings] == ["cdt_unreadable"]


# --------------------------------------------------------------------------- #
# Baselines and objects without history
# --------------------------------------------------------------------------- #
async def test_no_baseline_treats_everything_as_pending_and_says_so(ledger):
    world = pt_world()
    result, _, _ = await discover(world, ledger, baseline=None)
    assert [w["code"] for w in result.warnings] == ["no_baseline"]
    assert result.baseline is None and result.scan_from_date is None
    assert all("lastModifiedFrom" not in args for args in world.scan_args)
    assert {PROJECT, CUSTOMER, TASK, PT_ARTIFACTS_FOLDER} <= set(result.by_uuid())


async def test_config_baseline_is_used_when_the_ledger_has_none(ledger):
    cfg = config(baseline_default=dt("2026-11-23T00:00:00Z"))
    result, _, _ = await discover(pt_world(), ledger, cfg, baseline=None)
    assert result.baseline_source == "config" and result.baseline == dt("2026-11-23T00:00:00Z")
    assert names(result) == {"PT_interface1", "PT_revc", "PT_rev", "PT_testtt", "PT_revan_test"}


async def test_ledger_baseline_wins_over_config(ledger):
    cfg = config(baseline_default=dt("2026-11-01T00:00:00Z"))
    result, _, _ = await discover(pt_world(), ledger, cfg, baseline=dt("2026-11-24T00:00:00Z"))
    assert result.baseline_source == "ledger"
    assert PT_REVAN_TEST not in result.by_uuid()      # saved 11-23, before the ledger baseline


async def test_object_without_version_history_falls_back_to_last_modified(ledger):
    world = World()
    world.add("cs-1", "S_System", "CONNECTED_SYSTEM", [], lmo="2026-11-24 09:00:00.000", lmb="dev.alice",
              no_history=True)
    # Half a second before the baseline: kept as a candidate by the tolerance, but not pending.
    world.add("cs-0", "S_OldSystem", "CONNECTED_SYSTEM", [], lmo="2026-11-19 23:59:59.500", lmb="dev.alice",
              no_history=True)
    inv = {"cs-1": {"name": "S_System", "type": "CONNECTED_SYSTEM"},
           "cs-0": {"name": "S_OldSystem", "type": "CONNECTED_SYSTEM"}}
    result, _, _ = await discover(world, ledger, inv=inv)
    obj = result.by_uuid()["cs-1"]
    assert obj.source == "no_history" and obj.pending[0].saved_by == "dev.alice"
    assert obj.pending[0].saved_on == dt("2026-11-24T09:00:00Z")
    assert "cs-0" not in result.by_uuid()


def test_result_serializes_for_step_data():
    from picker_evidence import PendingResult
    out = PendingResult(app_uuid=APP, env=ENV, baseline=BASELINE, baseline_source="config",
                        scan_from_date=BASELINE.date()).to_dict()
    assert out["baseline"] == "2026-11-20T00:00:00+00:00" and out["pending"] == []


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("value, expected", [
    ("2026-11-24 12:32:25.472", dt("2026-11-24T12:32:25.472Z")),
    ("2026-11-24T12:32:26+00:00", dt("2026-11-24T12:32:26Z")),
    ("2026-11-24T14:32:26+02:00", dt("2026-11-24T12:32:26Z")),
    ("2026-11-24T12:32:22.930000+00:00", dt("2026-11-24T12:32:22.930Z")),
    ("2026-11-24T12:32:26Z", dt("2026-11-24T12:32:26Z")),
])
def test_parse_ts(value, expected):
    assert parse_ts(value) == expected


@pytest.mark.parametrize("value", [None, "", "not a time"])
def test_parse_ts_rejects_garbage(value):
    assert parse_ts(value) is None


def test_token_key_orders_numerically_and_ignores_trailing_zero():
    assert token_key("4.0") == token_key("4") == (4,)
    assert token_key("10") > token_key("9")
    assert token_key("4.1") > token_key("4.0")
    assert token_key("") is None and token_key(None) is None and token_key("abc") is None


def test_evaluate_versions_unit():
    vs = [Version("2", False, ADMIN, dt("2026-11-22T00:00:00Z")), Version("1", False, ADMIN, dt("2026-11-10T00:00:00Z"))]
    assert [v.token for v in evaluate_versions(vs, None, dt("2026-11-15T00:00:00Z")).pending] == ["2"]
    assert evaluate_versions(vs, None, None).basis == "baseline"
    assert len(evaluate_versions(vs, None, None).pending) == 2


def test_evidence_config_from_env():
    cfg = EvidenceConfig.from_env({
        "PICKER_BASELINE_ISO": '{"app-1": "2026-11-12T00:00:00Z", "Project Tracker": "2026-11-13"}',
        "WORK_WINDOW_BUFFER_MINUTES": "30",
    })
    assert cfg.baseline_for("app-1") == dt("2026-11-12T00:00:00Z")
    assert cfg.baseline_for("other", "project tracker") == dt("2026-11-13T00:00:00Z")
    assert cfg.baseline_for("other", "x") is None and cfg.window_buffer_minutes == 30
    assert EvidenceConfig.from_env({"PICKER_BASELINE_ISO": "2026-11-12T00:00:00Z"}).baseline_for("any") \
        == dt("2026-11-12T00:00:00Z")
    for bad in ({"PICKER_BASELINE_ISO": "yesterday"}, {"PICKER_BASELINE_ISO": '{"a": "no"}'},
                {"WORK_WINDOW_BUFFER_MINUTES": "-1"}, {"WORK_WINDOW_BUFFER_MINUTES": "x"}):
        with pytest.raises(ValueError):
            EvidenceConfig.from_env(bad)
