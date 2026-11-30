"""Phase 6: the replay harness (scripted stubs only; nothing is live).

Covers as_of filtering, the metric definitions (one fixture story per outcome), the holdout, the sweep,
the read-only guard, the caches, story files and a report generated from fixtures.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

import picker_replay as rp
from diff_fixtures import diff_hub, diff_world
from evidence_support import APP, dt
from picking_support import PT_INTERFACE1, PT_REV, PT_REVC, PT_TESTTT

SRV = "appian-devmcp"
STORY = {
    "ticket_id": "PT-1", "application": "Project Tracker", "text": "Fixed a bug in the PT_revc rule",
    "developers": [], "work_start": "2026-11-24T11:00:00Z", "work_end": "2026-11-24T12:30:00Z",
    "baseline": "2026-11-20T00:00:00Z", "manual_package": "PT-1 hand built",
}


def story(**kw) -> rp.Story:
    return rp.parse_story({**STORY, **kw})


def gold_hub(world, gold, **kw):
    pkg = {"uuid": "pkg-gold", "name": "PT-1 hand built"}
    return diff_hub(
        world, listPackages=lambda args: {"items": [{"uuid": "pkg-auto", "name": "PT-1 Auto Package"}, pkg], "total": 2},
        getPackage=lambda args: {"uuid": args["uuid"], "name": "PT-1 hand built", "objects": gold}, **kw)


def obj(uuid, name, type_):
    return {"uuid": uuid, "name": name, "type": type_}


GOLD_REVC_REV = [obj(PT_REVC, "PT_revc", "EXPRESSION_RULE"), obj(PT_REV, "PT_rev", "CONSTANT")]


# --------------------------------------------------------------------------- #
# as_of filtering
# --------------------------------------------------------------------------- #
async def versions(hub, uuid, **args):
    return await hub.call(SRV, "listObjectVersions", {"uuid": uuid, **args})


async def test_versions_saved_after_work_end_are_ignored():
    inner = diff_hub(diff_world())
    hub = rp.AsOfHub(inner, dt("2026-11-24T12:00:00Z"))
    page = await versions(hub, PT_REVC, limit=50, offset=0)
    assert [v["version"] for v in page["versions"]] == ["5", "4", "3", "2", "1"]          # v6 was saved at 12:19
    assert page["total"] == 5 and page["versions"][0]["isCurrent"] is True
    assert [v["isCurrent"] for v in page["versions"]].count(True) == 1
    assert any("PT_revc" in n or PT_REVC in n for n in hub.notes) and "ignored" in hub.notes[0]


async def test_a_version_exactly_at_work_end_counts_and_pages_are_cut_from_the_filtered_list():
    hub = rp.AsOfHub(diff_hub(diff_world()), dt("2026-11-24T11:54:18Z"))
    full = await versions(hub, PT_REVC, limit=50, offset=0)
    assert [v["version"] for v in full["versions"]] == ["4", "3", "2", "1"]
    page = await versions(hub, PT_REVC, limit=2, offset=1)
    assert [v["version"] for v in page["versions"]] == ["3", "2"] and page["total"] == 4


async def test_a_draft_saved_after_work_end_is_hidden():
    early = rp.AsOfHub(diff_hub(diff_world()), dt("2026-11-24T12:20:00Z"))
    assert all(not v["isDraft"] for v in (await versions(early, PT_TESTTT))["versions"])
    late = rp.AsOfHub(diff_hub(diff_world()), dt("2026-11-24T13:00:00Z"))
    assert any(v["isDraft"] for v in (await versions(late, PT_TESTTT))["versions"])


async def test_an_object_with_no_version_yet_has_no_history():
    hub = rp.AsOfHub(diff_hub(diff_world()), dt("2026-11-24T12:00:00Z"))
    page = await versions(hub, PT_INTERFACE1)                  # first saved at 12:28
    assert page["versions"] == [] and page["total"] == 0


async def test_listobjects_shows_each_objects_state_as_of_work_end():
    hub = rp.AsOfHub(diff_hub(diff_world()), dt("2026-11-24T12:00:00Z"))
    page = await hub.call(SRV, "listObjects", {"appUuid": APP, "limit": 50, "offset": 0, "lastModifiedFrom": "2026-11-20"})
    by_name = {i["name"]: i for i in page["items"]}
    assert "PT_interface1" not in by_name                       # it did not exist yet
    assert by_name["PT_revc"]["lastModifiedOn"] == "2026-11-24T11:59:31+00:00"      # v5, not v6 (12:19:20)
    assert by_name["PT_revc"]["lastModifiedBy"]
    stamps = [rp.parse_ts(i["lastModifiedOn"]) for i in page["items"]]
    assert stamps == sorted(stamps, reverse=True) and page["total"] == len(page["items"])


async def test_a_custom_data_type_changed_after_work_end_is_read_as_it_is_and_noted():
    world = diff_world()
    from evidence_support import FakeCdt

    ref = "{urn:com:appian:types:PT}PT_Row"
    world.cdts[ref] = FakeCdt(ref, "7", "2026-11-25T08:00:00Z")
    hub = rp.AsOfHub(diff_hub(world), dt("2026-11-24T12:00:00Z"))
    data = await hub.call(SRV, "getCustomDataType", {"typeReference": ref})
    assert data["versionId"] == "7" and any("custom data type" in n and "current state" in n for n in hub.notes)


# --------------------------------------------------------------------------- #
# Read-only guard and caches
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tool", ["createPackage", "addPackageObjects", "deleteApplication", "export_package",
                                  "deploy_package", "inspect_package", "updateConstant"])
async def test_only_get_list_and_validate_tools_can_be_called(tool):
    inner = diff_hub(diff_world())
    hub = rp.AsOfHub(inner, dt("2026-11-24T12:00:00Z"))
    with pytest.raises(rp.ReplayReadOnlyError):
        await hub.call(SRV, tool, {})
    assert inner.calls == []                                     # refused before it reached the MCP


async def test_reads_are_allowed():
    hub = rp.AsOfHub(diff_hub(diff_world()), dt("2026-11-24T12:00:00Z"))
    assert await hub.call(SRV, "listApplications", {"query": "Project Tracker", "limit": 50})
    assert hub.calls == ["listApplications"]


async def test_dependents_are_asked_once_per_object_in_memory():
    inner = diff_hub(diff_world())
    hub = rp.AsOfHub(inner, dt("2026-11-24T12:00:00Z"))
    one = await hub.call(SRV, "getObjectDependents", {"object": PT_REVC})
    two = await hub.call(SRV, "getObjectDependents", {"object": PT_REVC})
    assert one == two and inner.tools().count("getObjectDependents") == 1
    two["mutated"] = True
    assert "mutated" not in await hub.call(SRV, "getObjectDependents", {"object": PT_REVC})     # callers get copies


async def test_the_replay_cache_file_is_json_derived_data_and_never_a_database(tmp_path):
    path = tmp_path / "out" / "dependents.json"
    first = rp.AsOfHub(diff_hub(diff_world()), dt("2026-11-24T12:00:00Z"), cache_path=path)
    await first.call(SRV, "getObjectDependents", {"object": PT_REVC})
    first.save_cache()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "TODAY" in saved["note"] and PT_REVC in saved["getObjectDependents"]
    inner = diff_hub(diff_world())
    second = rp.AsOfHub(inner, dt("2026-11-24T12:00:00Z"), cache_path=path)
    await second.call(SRV, "getObjectDependents", {"object": PT_REVC})
    assert "getObjectDependents" not in inner.tools()            # served from the file
    for bad in ("picker.db", "x.sqlite"):
        with pytest.raises(rp.StoryError):
            rp.save_replay_cache(tmp_path / bad, {})


# --------------------------------------------------------------------------- #
# Metrics: one fixture story per outcome
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("auto, review, gold, outcome, fully, correct", [
    ({"a", "b"}, set(), {"a", "b"}, "fully automatic", True, True),
    ({"a"}, {"b"}, {"a", "b"}, "correct with review", False, True),
    ({"a", "x"}, set(), {"a"}, "silent over-pick", False, False),
    ({"a"}, set(), {"a", "b"}, "silent miss", False, False),
    ({"a", "x"}, {"c"}, {"a", "b"}, "silent over-pick and silent miss", False, False),
])
def test_each_story_lands_in_exactly_one_outcome(auto, review, gold, outcome, fully, correct):
    m = rp.compute_metrics(auto, review, gold)
    assert (m["outcome"], m["fully_automatic"], m["correct_with_review"]) == (outcome, fully, correct)


def test_the_definitions_in_detail():
    m = rp.compute_metrics({"a", "x"}, {"b", "y"}, {"a", "b", "c"})
    assert m["silent_over_picks"] == ["x"]                       # auto, not in gold
    assert m["silent_misses"] == ["c"]                           # gold, in neither auto nor review
    assert m["false_reviews"] == ["y"]                           # review, not in gold
    assert m["gold_in_review"] == 1 and m["true_auto"] == 1
    assert rp.compute_metrics(set(), {"a"}, {"a"})["correct_with_review"] is True          # empty auto is a subset
    assert rp.compute_metrics({"a"}, {"a"}, {"a"})["fully_automatic"] is True


def result(ticket, auto, review, gold, excluded=()):
    """A story result built the way run_story builds it, from a hand-made proposal."""
    def entry(u, tier):
        return {"uuid": u, "name": u.upper(), "type": "INTERFACE", "tier": tier, "confidence": "high", "origin": "seed",
                "reason": f"{u} reason", "reasons": [f"{u} reason", f"{u} also"], "signals": [
                    {"source": "text", "value": f"{u}-text", "weight": 0.9}], "conflicts": []}
    proposal = {"attribution_mode": "window_only", "attribution_mode_reason": "r",
                "auto": [entry(u, "auto") for u in auto], "review": [entry(u, "review") for u in review],
                "excluded": [entry(u, "excluded") for u in excluded], "conflicts": [], "warnings": []}
    s = story(ticket_id=ticket)
    return {"ticket_id": ticket, "application": "x", **rp.score_story(s, proposal, [], [obj(u, u.upper(), "INTERFACE") for u in gold])}


def test_a_gold_object_excluded_by_the_picker_is_a_silent_miss_with_its_reason():
    r = result("S1", auto=["a"], review=[], gold=["a", "b"], excluded=["b"])
    (miss,) = r["misses"]
    assert miss["uuid"] == "b" and miss["excluded_by_picker"] is True
    assert any("EXCLUDED: b reason" in w for w in miss["why"])


def test_a_miss_the_picker_never_saw_says_so():
    r = result("S1", auto=["a"], review=[], gold=["a", "z"])
    assert any("not pending as of work_end" in w for w in r["misses"][0]["why"])


def test_gold_overrides_add_and_remove_with_their_reasons():
    s = story(gold_overrides={"add": [{"uuid": "c", "reason": "forgotten"}], "remove": [{"uuid": "b", "reason": "wrong ticket"}]})
    proposal = {"auto": [{"uuid": "a", "name": "A"}, {"uuid": "c", "name": "C"}], "review": [], "excluded": []}
    scored = rp.score_story(s, proposal, [], [obj("a", "A", "X"), obj("b", "B", "X")])
    assert sorted(g["uuid"] for g in scored["gold"]) == ["a", "c"]
    assert scored["metrics"]["fully_automatic"] is True
    assert [(o["action"], o["uuid"], o["reason"]) for o in scored["gold_overrides"]] == [
        ("add", "c", "forgotten"), ("remove", "b", "wrong ticket")]


def test_an_empty_gold_set_is_an_error_not_a_perfect_score():
    with pytest.raises(rp.StoryError):
        rp.score_story(story(), {"auto": [], "review": [], "excluded": []}, [], [])


def test_the_aggregate_numbers():
    rs = [
        result("S1", auto=["a", "b"], review=[], gold=["a", "b"]),                       # fully automatic
        result("S2", auto=["a"], review=["b"], gold=["a", "b"]),                          # correct with review
        result("S3", auto=["a", "x"], review=["r"], gold=["a"]),                          # over-pick, false review
        result("S4", auto=["a"], review=[], gold=["a", "m"]),                             # miss
        {"ticket_id": "S5", "status": "error", "error": "boom"},
    ]
    agg = rp.aggregate(rs)
    assert (agg["stories"], agg["scored"], agg["failed"]) == (5, 4, 1)
    assert agg["precision_auto"] == round(5 / 6, 4) and agg["recall_auto"] == round(5 / 7, 4)
    assert agg["recall_auto_or_review"] == round(6 / 7, 4)
    assert agg["fully_automatic_rate"] == 0.25 and agg["correct_with_review_rate"] == 0.5
    assert (agg["silent_over_picks"], agg["silent_misses"], agg["false_reviews"]) == (1, 1, 1)
    assert agg["stories_without_silent_over_pick_rate"] == 0.75
    assert agg["review_rate"] == 0.25                                  # 2 review of 8 proposed (6 auto + 2 review)


def test_an_aggregate_with_nothing_scored_has_no_rates():
    agg = rp.aggregate([{"ticket_id": "S", "status": "error"}])
    assert agg["scored"] == 0 and agg["precision_auto"] is None and agg["fully_automatic_rate"] is None


# --------------------------------------------------------------------------- #
# Story files
# --------------------------------------------------------------------------- #
def test_a_valid_story_parses_with_times_and_overrides():
    s = story(developers=["alice.dev"], notes="n", gold_overrides={"add": [{"uuid": "u1", "reason": "r"}]})
    assert s.work_end == datetime(2026, 11, 24, 12, 30, tzinfo=timezone.utc) and s.developers == ("alice.dev",)
    assert s.gold_add[0].uuid == "u1" and s.notes == "n"


@pytest.mark.parametrize("change, fragment", [
    ({"ticket_id": ""}, "ticket_id: required"),
    ({"work_end": "2026-11-24T10:00:00Z"}, "work_end: must be after work_start"),
    ({"baseline": "2026-11-25T00:00:00Z"}, "baseline: must not be later"),
    ({"work_start": "yesterday"}, "work_start: not a time"),
    ({"manual_package": "PT-1 Auto Package"}, "not ground truth"),
    ({"surprise": 1}, "surprise: unknown field"),
    ({"gold_overrides": {"add": [{"uuid": "u"}]}}, "needs a reason"),
    ({"gold_overrides": {"add": [{"uuid": "u", "reason": "r"}], "remove": [{"uuid": "u", "reason": "r"}]}}, "both added and removed"),
    ({"developers": "alice"}, "developers: a list"),
])
def test_a_bad_story_says_what_is_wrong(change, fragment):
    with pytest.raises(rp.StoryError) as err:
        rp.parse_story({**STORY, **change})
    assert fragment in str(err.value)


def test_every_problem_is_reported_at_once():
    with pytest.raises(rp.StoryError) as err:
        rp.parse_story({"ticket_id": "X"})
    assert all(k in str(err.value) for k in ("application", "text", "work_start", "work_end", "baseline", "manual_package"))


def test_the_example_story_is_valid_but_skipped_by_default(tmp_path):
    root = Path(__file__).resolve().parent.parent / "stories"
    assert rp.load_stories([root]) == []
    (example,) = rp.load_stories([root], include_examples=True)
    assert example.ticket_id == "EXAMPLE-1" and len(example.gold_add) == 1 and len(example.gold_remove) == 1
    assert (root / "README.md").read_text(encoding="utf-8").count("gold_overrides") >= 2


def test_stories_load_from_a_directory_and_duplicates_are_refused(tmp_path):
    import yaml

    for name, ticket in (("a.yaml", "T-1"), ("b.yaml", "T-2")):
        (tmp_path / name).write_text(yaml.safe_dump({**STORY, "ticket_id": ticket}), encoding="utf-8")
    assert [s.ticket_id for s in rp.load_stories([tmp_path])] == ["T-1", "T-2"]
    (tmp_path / "c.yaml").write_text(yaml.safe_dump({**STORY, "ticket_id": "T-1"}), encoding="utf-8")
    with pytest.raises(rp.StoryError, match="already used"):
        rp.load_stories([tmp_path])


# --------------------------------------------------------------------------- #
# Holdout, the few-stories warning and the sweep
# --------------------------------------------------------------------------- #
def stories_of(*ids):
    return [story(ticket_id=i) for i in ids]


def test_holdout_stories_are_set_aside():
    tuning, held = rp.split_holdout(stories_of("A", "B", "C", "D"), ["B", "D"])
    assert [s.ticket_id for s in tuning] == ["A", "C"] and [s.ticket_id for s in held] == ["B", "D"]
    assert rp.split_holdout(stories_of("A"), []) == (stories_of("A"), [])


def test_a_holdout_id_that_matches_nothing_is_an_error():
    with pytest.raises(rp.StoryError, match="no such story"):
        rp.split_holdout(stories_of("A", "B"), ["A", "Z"])


def test_fewer_than_ten_stories_is_warned_about():
    assert "fewer than 10" in rp.few_stories_warning(9) and rp.few_stories_warning(10) is None
    report = rp.build_report([result("S1", ["a"], [], ["a"])], [], settings=(None, None), sweep=None, n_stories=1)
    assert any("fewer than 10" in w for w in report["warnings"])


def test_the_sweep_grid_never_puts_strong_below_the_threshold():
    assert rp.sweep_grid([0.4, 0.6], [0.5, 0.7]) == [(0.4, 0.5), (0.4, 0.7), (0.6, 0.7)]


async def test_a_sweep_runs_only_the_tuning_stories_once_per_setting(monkeypatch, tmp_path):
    ran: list[tuple[str, float | None, float | None]] = []

    async def fake_run_story(s, hub, ledger_dir, *, text_threshold=None, strong_threshold=None):
        ran.append((s.ticket_id, text_threshold, strong_threshold))
        good = text_threshold == 0.5                                # pretend 0.5 is the setting that works
        return {"ticket_id": s.ticket_id, "status": "ok", **rp.score_story(
            s, {"auto": [{"uuid": "a"}] + ([] if good else [{"uuid": "x"}]), "review": [], "excluded": []}, [],
            [obj("a", "A", "X")])}

    monkeypatch.setattr(rp, "run_story", fake_run_story)
    tuning, held = rp.split_holdout(stories_of("A", "B", "H1"), ["H1"])
    grid = rp.sweep_grid([0.4, 0.5], [0.7])
    rows = await rp.run_sweep(tuning, lambda s: None, tmp_path, grid)
    assert {t for t, _, _ in ran} == {"A", "B"}                      # the holdout never ran in the sweep
    assert len(ran) == 4                                             # 2 settings x 2 tuning stories
    assert [(r["text_threshold"], r["strong_threshold"]) for r in rows] == [(0.4, 0.7), (0.5, 0.7)]
    assert [r["silent_over_picks"] for r in rows] == [2, 0] and [r["precision_auto"] for r in rows] == [0.5, 1.0]
    out = await rp.run_all(held, lambda s: None, tmp_path)           # the holdout is run on its own, at the chosen setting
    assert [r["ticket_id"] for r in out] == ["H1"]


# --------------------------------------------------------------------------- #
# A story replayed end to end through the orchestrator (stubs)
# --------------------------------------------------------------------------- #
async def test_a_story_is_replayed_as_a_read_only_v2_dry_run(tmp_path, monkeypatch):
    import appian_webhook_server as a

    before = (a.PICKER_MODE, a.EVIDENCE_CONFIG, a.PICKER_DB_PATH)
    monkeypatch.setenv("TEXT_MATCH_THRESHOLD", "0.55")
    inner = gold_hub(diff_world(), GOLD_REVC_REV)
    hub = rp.AsOfHub(inner, story().work_end)
    r = await rp.run_story(story(), hub, tmp_path, text_threshold=0.45, strong_threshold=0.65)
    assert r["status"] == "ok", r.get("error")
    assert r["mode"] == "window_only" and r["settings"] == {"text_threshold": 0.45, "strong_threshold": 0.65}
    assert {g["name"] for g in r["gold"]} == {"PT_revc", "PT_rev"}
    assert r["metrics"]["outcome"] in rp_outcomes()
    assert all(t.startswith(rp.ALLOWED_PREFIXES) for t in inner.tools())          # only reads reached the MCP
    assert not list(tmp_path.rglob("*.db")) and not (tmp_path / "never-created").exists()    # no ledger was created
    assert (a.PICKER_MODE, a.EVIDENCE_CONFIG, a.PICKER_DB_PATH) == before          # the orchestrator's settings came back
    assert os.environ["TEXT_MATCH_THRESHOLD"] == "0.55" and "TEXT_MATCH_STRONG_THRESHOLD" not in os.environ


def rp_outcomes():
    return {"fully automatic", "correct with review", "silent over-pick", "silent miss", "silent over-pick and silent miss"}


async def test_as_of_changes_what_the_picker_sees(tmp_path):
    """PT_revc's newest save (12:19) is after a 12:00 work_end: it is ignored, so it cannot be a conflict."""
    early = story(work_end="2026-11-24T12:00:00Z")
    hub = rp.AsOfHub(gold_hub(diff_world(), GOLD_REVC_REV), early.work_end)
    r = await rp.run_story(early, hub, tmp_path)
    assert r["status"] == "ok", r.get("error")
    every = r["auto"] + r["review"] + r["excluded"]
    revc = next(e for e in every if e["name"] == "PT_revc")
    assert not any("after_window" in c or "predates" in c for c in revc["conflicts"])
    assert any("ignored" in n for n in r["asof_notes"])
    assert PT_INTERFACE1 not in {e["uuid"] for e in every}                          # saved first at 12:28: not there yet


async def test_a_story_whose_package_is_missing_is_an_error_result_not_a_crash(tmp_path):
    hub = rp.AsOfHub(diff_hub(diff_world(), listPackages=lambda args: {"items": [], "total": 0}), story().work_end)
    r = await rp.run_story(story(), hub, tmp_path)
    assert r["status"] == "error" and "was not found" in r["error"]


async def test_two_packages_with_the_gold_name_is_an_error(tmp_path):
    pk = {"uuid": "p", "name": "PT-1 hand built"}
    hub = rp.AsOfHub(diff_hub(diff_world(), listPackages=lambda args: {"items": [pk, {**pk, "uuid": "q"}], "total": 2}),
                     story().work_end)
    r = await rp.run_story(story(), hub, tmp_path)
    assert r["status"] == "error" and "matches 2 packages" in r["error"]


async def test_a_replay_that_tries_a_write_is_refused(tmp_path, monkeypatch):
    """Even if the orchestrator were changed to write, the as-of hub refuses anything that is not a read."""
    import appian_webhook_server as a

    async def sneaky(self, *args, **kw):
        await self.hub.call(a.DEV_MCP, "createPackage", {"name": "x", "appUuid": APP})

    monkeypatch.setattr(a.PackagingWorkflow, "run", sneaky)
    inner = gold_hub(diff_world(), GOLD_REVC_REV)
    r = await rp.run_story(story(), rp.AsOfHub(inner, story().work_end), tmp_path)
    assert r["status"] == "error" and "ReplayReadOnlyError" in r["error"] and "createPackage" not in inner.tools()


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #
def test_a_report_is_written_as_json_and_readable_markdown(tmp_path):
    tuning = [result("S1", ["a", "b"], [], ["a", "b"]), result("S2", ["a", "x"], ["r"], ["a", "m"]),
              {"ticket_id": "S3", "status": "error", "error": "KeyError: 'boom'"}]
    holdout = [result("H1", ["a"], ["b"], ["a", "b"])]
    sweep = [{"text_threshold": 0.5, "strong_threshold": 0.7, "scored": 2, "failed": 0, "precision_auto": 0.75,
              "recall_auto": 0.75, "fully_automatic_rate": 0.5, "correct_with_review_rate": 0.5, "silent_over_picks": 1,
              "silent_misses": 1, "review_rate": 0.2}]
    report = rp.build_report(tuning, holdout, settings=(0.5, 0.7), sweep=sweep, n_stories=4,
                             now=datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc))
    js, md = rp.write_reports(report, tmp_path / "out")
    data = json.loads(js.read_text(encoding="utf-8"))
    assert data["tuning"]["aggregate"]["scored"] == 2 and data["holdout"]["aggregate"]["fully_automatic_rate"] == 0.0
    assert data["generated_at"] == "2026-11-30T09:00:00+00:00" and data["limitations"]
    text = md.read_text(encoding="utf-8")
    for expected in ("# Replay report", "## Known limitations", "getObjectDependents reflects TODAY",
                     "## Tuning set", "## Holdout (reported separately)", "## Threshold sweep (tuning set only)",
                     "Silent over-picks (1)", "Silent misses (1)", "only 4 stories (fewer than 10)", "S3 could not be replayed"):
        assert expected in text, expected
    assert "x reason" in text and "x-text (w 0.9)" in text                      # the reasons and signals behind an over-pick
    assert "not pending as of work_end" in text                                 # why a miss was missed
    assert "| H1 |" in text and "| S1 | 2 | 0 | 0 | 2 | fully automatic |" in text
    assert "R" in text and "False reviews in S2: R" in text


def test_a_report_without_a_holdout_or_sweep_has_neither_section():
    report = rp.build_report([result("S1", ["a"], [], ["a"])], [], settings=(None, None), sweep=None, n_stories=12)
    text = rp.render_markdown(report)
    assert "## All stories" in text and "Holdout" not in text and "sweep" not in text.casefold().replace("swept", "")
    assert not any("fewer than 10" in w for w in report["warnings"])
