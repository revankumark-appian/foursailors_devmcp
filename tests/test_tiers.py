"""Phase 5a: decide_tiers (plan 3.8) on scripted histories in both attribution modes."""

from __future__ import annotations

import pytest

from evidence_support import ADMIN, APP, DEV, OTHER, World, dt, ledger_in, ver
from picker_tiers import AUTO, EXCLUDED, REVIEW, TierConfig
from tier_support import (
    ALICE, T0, T1, UNMAPPED, attribute, by_name, cand, inv_of, ok_summary, plan_of, proposal, seed_today, uaw_world,
    wo_world,
)


@pytest.fixture
def ledger(tmp_path):
    return ledger_in(tmp_path)


async def uaw(ledger, **kw):
    attribution, pending, hub = await attribute(uaw_world(), ledger, **kw)
    return attribution, pending, inv_of(uaw_world())


async def wo(ledger, **kw):
    attribution, pending, hub = await attribute(wo_world(), ledger, developers=(), **kw)
    return attribution, pending, inv_of(wo_world())


def ids(inv, *names):
    by = {m["name"]: u for u, m in inv.items()}
    return [by[n] for n in names]


# --------------------------------------------------------------------------- #
# auto
# --------------------------------------------------------------------------- #
async def test_the_modes_of_the_two_fixtures(ledger, tmp_path):
    a, _, _ = await uaw(ledger)
    assert a.mode == "user_and_window"
    b, _, _ = await wo(ledger_in(tmp_path / "other"))
    assert b.mode == "window_only"


async def test_auto_a_named_seed_that_is_pending_and_all_mine(ledger):
    a, p, inv = await uaw(ledger)
    (seed,) = ids(inv, "S_Seed")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(seed,)), today=seed_today(seed))
    e = by_name(out)["S_Seed"]
    assert e["tier"] == AUTO and e["confidence"] == "exact" and e["origin"] == "seed"
    assert "named in the ticket and pending" in e["reason"] and "no conflict" in e["reason"]
    assert {s["source"] for s in e["signals"]} >= {"seed", "pending", "attribution", "change"}
    assert e["change_summary"]["summary_text"] == "added text"


async def test_auto_user_and_window_accepts_a_text_match_at_the_threshold(ledger):
    a, p, inv = await uaw(ledger)
    (u,) = ids(inv, "S_Text")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(u,)), cands=[cand(u, "S_Text", strong=False, eligible=True)],
                   today=seed_today(u, origin="inferred"))
    e = by_name(out)["S_Text"]
    assert e["tier"] == AUTO and e["confidence"] == "high" and e["origin"] == "inferred"
    assert "matches the change made in this work" in e["reason"]


async def test_window_only_needs_a_strong_match_not_just_one_at_the_threshold(ledger):
    a, p, inv = await wo(ledger)
    weak, strong, seed = ids(inv, "S_WWeak", "S_WStrong", "S_WSeed")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(weak, strong, seed)),
                   cands=[cand(weak, "S_WWeak", strong=False, score=0.6), cand(strong, "S_WStrong", strong=True)],
                   today=seed_today(seed))
    e = by_name(out)
    assert e["S_WWeak"]["tier"] == REVIEW and e["S_WWeak"]["reason"].startswith("weak: the ticket matches (score 0.6)")
    assert e["S_WStrong"]["tier"] == AUTO and "strong text match" in e["S_WStrong"]["reason"]
    assert e["S_WSeed"]["tier"] == AUTO and e["S_WSeed"]["confidence"] == "exact"


# --------------------------------------------------------------------------- #
# review
# --------------------------------------------------------------------------- #
async def test_review_a_change_nothing_in_the_ticket_explains(ledger):
    a, p, inv = await uaw(ledger)
    out = proposal(a, p, inv)                                  # scenario 5: pending and mine, but no seed or text
    e = by_name(out)["S_Unexpl"]
    assert e["tier"] == REVIEW and e["reason"].startswith("unexplained: changed in this work") and e["confidence"] == "low"


async def test_text_only_evidence_is_auto_with_user_identity_but_review_without(ledger, tmp_path):
    # With user identity, a ticket that mentions the object by name ("project record type modified") is enough:
    # every pending version is already proven this developer's, in this ticket's window, with no conflict.
    a, p, inv = await uaw(ledger)
    (u,) = ids(inv, "S_Weak")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(u,)),
                   cands=[cand(u, "S_Weak", matched=True, eligible=False, strong=False, score=0.74)])
    e = by_name(out)["S_Weak"]
    assert e["tier"] == AUTO and e["reason"].startswith("the ticket mentions this object by name or description")

    # Without user identity the same name-only match still needs a person.
    b, q, inv_b = await wo(ledger_in(tmp_path / "wo"))
    (w,) = ids(inv_b, "S_WWeak")
    out_b = proposal(b, q, inv_b, plan=plan_of(inv_b, base=(w,)),
                     cands=[cand(w, "S_WWeak", matched=True, eligible=False, strong=False, score=0.74)])
    e_b = by_name(out_b)["S_WWeak"]
    assert e_b["tier"] == REVIEW and e_b["reason"].startswith("text-only evidence")


async def test_review_any_conflict(ledger):
    a, p, inv = await uaw(ledger)
    (u,) = ids(inv, "S_Foreign")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(u,)), today=seed_today(u))        # even a named seed
    e = by_name(out)["S_Foreign"]
    assert e["tier"] == REVIEW and e["reason"].startswith("conflict:") and e["conflicts"]


async def test_review_system_account_saves(ledger):
    a, p, inv = await uaw(ledger)
    (u,) = ids(inv, "S_System")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(u,)), today=seed_today(u))
    e = by_name(out)["S_System"]
    assert e["tier"] == REVIEW and "shared or system account" in e["reason"]


async def test_review_an_unmapped_developer_when_several_people_saved(ledger):
    a, p, inv = await uaw(ledger, developers=(UNMAPPED,))              # scenario 10
    assert a.mode == "window_only" and any(w["code"] == "unmapped_developer" for w in a.warnings)
    (u,) = ids(inv, "S_Seed")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(u,)), today=seed_today(u))
    e = by_name(out)["S_Seed"]
    assert e["tier"] == REVIEW and "not mapped to an Appian user while several people saved changes" in e["reason"]


async def test_an_unmapped_developer_on_a_single_account_site_is_not_itself_a_review(ledger):
    a, p, inv = await wo(ledger)
    assert a.observed_users == [DEV]
    a2, p2, _ = await attribute(wo_world(), ledger_in(ledger.path.parent / "x"), developers=(UNMAPPED,))
    (u,) = ids(inv, "S_WSeed")
    out = proposal(a2, p2, inv, plan=plan_of(inv, base=(u,)), today=seed_today(u))
    assert by_name(out)["S_WSeed"]["tier"] == AUTO


async def test_review_no_summary_beyond_the_object_cap_or_unreadable(ledger):
    a, p, inv = await uaw(ledger)
    (u, v) = ids(inv, "S_Seed", "S_Text")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(u, v)), today=seed_today(u, v), auto_summaries=False,
                   skipped={u: "over the 25 object limit"},
                   summaries={v: ok_summary(v, "S_Text", status="unavailable", summary_text="changed, details unavailable: boom")})
    e = by_name(out)
    assert e["S_Seed"]["tier"] == REVIEW and "no change summary (over the 25 object limit)" in e["S_Seed"]["reason"]
    assert e["S_Text"]["tier"] == REVIEW and "could not be read" in e["S_Text"]["reason"]


@pytest.mark.parametrize("type_,reason", [
    ("RECORD_TYPE", "non-field record type change (views, actions, filters or security)"),
    ("INTERFACE", "changes a plug-in smart service node; the target needs the plug-in"),
    ("INTEGRATION", "output handling changed (properties.x); callers may receive a different shape"),
])
async def test_review_what_the_summary_says_needs_a_person(ledger, type_, reason):
    a, p, inv = await uaw(ledger)
    (u,) = ids(inv, "S_Seed")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(u,)), today=seed_today(u),
                   summaries={u: ok_summary(u, "S_Seed", type_, review_reasons=[reason])})
    e = by_name(out)["S_Seed"]
    assert e["tier"] == REVIEW and reason in e["reasons"]


@pytest.mark.parametrize("type_,note", [
    ("DATA_TYPE", "DB scripts"), ("DATA_STORE", "DB scripts"), ("SITE", "site changed"),
])
async def test_review_cdt_data_store_and_site_changes(ledger, type_, note):
    a, p, inv = await uaw(ledger)
    (u,) = ids(inv, "S_Seed")
    inv = {**inv, u: {"name": "S_Seed", "type": type_}}
    out = proposal(a, p, inv, plan=plan_of(inv, base=(u,)), today=seed_today(u))
    e = by_name(out)["S_Seed"]
    assert e["tier"] == REVIEW and any(note in r for r in e["reasons"])


async def test_review_a_changed_constant_but_not_a_new_one(ledger):
    a, p, inv = await uaw(ledger)
    changed, new = ids(inv, "S_Seed", "S_Text")
    inv = {**inv, changed: {"name": "S_Seed", "type": "CONSTANT"}, new: {"name": "S_Text", "type": "CONSTANT"}}
    out = proposal(a, p, inv, plan=plan_of(inv, base=(changed, new)), today=seed_today(changed, new),
                   summaries={changed: ok_summary(changed, "S_Seed", "CONSTANT", is_new=False),
                              new: ok_summary(new, "S_Text", "CONSTANT", is_new=True)})
    e = by_name(out)
    assert e["S_Seed"]["tier"] == REVIEW and "may need an import customization file" in e["S_Seed"]["reason"]
    assert e["S_Text"]["tier"] == AUTO


async def test_review_a_draft_only_process_model_and_warn_it_will_not_ship(ledger):
    a, p, inv = await uaw(ledger)
    (u,) = ids(inv, "S_Seed")
    p.by_uuid()[u].never_published = True
    out = proposal(a, p, inv, plan=plan_of(inv, base=(u,)), today=seed_today(u))
    e = by_name(out)["S_Seed"]
    assert e["tier"] == REVIEW and any("never published" in r for r in e["reasons"])
    assert "draft-only process model: the draft will NOT ship as a published version" in e["warnings"]
    assert out.warnings[0]["object"] == "S_Seed"


async def test_a_draft_newer_than_the_published_version_is_a_warning(ledger):
    a, p, inv = await uaw(ledger)
    (u,) = ids(inv, "S_Seed")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(u,)), today=seed_today(u), drafts=[{"uuid": u}])
    e = by_name(out)["S_Seed"]
    assert e["tier"] == AUTO and any("will NOT ship" in w for w in e["warnings"])


async def test_review_required_but_not_packageable(ledger):
    a, p, inv = await uaw(ledger)
    (u,) = ids(inv, "S_Seed")
    item = {"uuid": "g-1", "name": "PT Users", "type": "GROUP", "kind": "group", "required_by": "S_Seed",
            "required_by_uuid": u, "reason": "S_Seed needs this group, which a package does not carry"}
    out = proposal(a, p, inv, plan=plan_of(inv, base=(u,), required_but_not_packageable=[item]), today=seed_today(u))
    e = by_name(out)
    assert e["S_Seed"]["tier"] == REVIEW and "needs this group" in e["S_Seed"]["reason"]
    assert e["PT Users"]["tier"] == REVIEW and e["PT Users"]["signals"][0]["source"] == "required_but_not_packageable"


async def test_review_an_object_deleted_since_it_shipped(ledger):
    a, p, inv = await uaw(ledger)
    gone = [{"uuid": "gone-1", "name": None, "type": None, "shipped_token": "3"}]
    out = proposal(a, p, inv, deleted=gone)
    e = by_name(out)[None]
    assert e["tier"] == REVIEW and "no longer in the application (deleted?)" in e["reason"]


async def test_review_a_named_seed_that_is_not_pending(ledger):
    a, p, inv = await uaw(ledger)
    inv = {**inv, "o-quiet": {"name": "S_Quiet", "type": "INTERFACE"}}
    out = proposal(a, p, inv, plan=plan_of(inv, base=("o-quiet",)), today=seed_today("o-quiet"))
    e = by_name(out)["S_Quiet"]
    assert e["tier"] == REVIEW and e["reason"] == "you named S_Quiet but it has no unshipped changes"


async def test_review_a_cdt_precedent_and_other_graph_items(ledger):
    a, p, inv = await uaw(ledger)
    (u,) = ids(inv, "S_Seed")
    item = {"kind": "cdt_precedent", "object": {"uuid": "cdt-1", "name": "PT_Row", "type": "DATA_TYPE"},
            "related_to": {"uuid": u}, "reason": "a custom data type is required, but adding one to a package is unverified"}
    out = proposal(a, p, inv, plan=plan_of(inv, base=(u,), review_items=[item]), today=seed_today(u))
    assert by_name(out)["PT_Row"]["tier"] == REVIEW


# --------------------------------------------------------------------------- #
# excluded
# --------------------------------------------------------------------------- #
async def test_excluded_named_in_the_text_but_not_pending(ledger):
    a, p, inv = await uaw(ledger)
    inv = {**inv, "o-quiet": {"name": "S_Quiet", "type": "INTERFACE"}}
    out = proposal(a, p, inv, plan=plan_of(inv, base=("o-quiet",)), today=seed_today("o-quiet", origin="inferred"),
                   cands=[cand("o-quiet", "S_Quiet", pending=False, eligible=False, strong=False, named=True)])
    e = by_name(out)["S_Quiet"]
    assert e["tier"] == EXCLUDED and e["reason"] == "S_Quiet is named in the ticket text but has no unshipped changes"
    assert [x for x in out.excluded if x["name"] == "S_Quiet"].__len__() == 1       # listed once


async def test_excluded_a_text_match_on_an_object_that_is_not_a_seed(ledger):
    a, p, inv = await uaw(ledger)
    inv = {**inv, "o-quiet": {"name": "S_Quiet", "type": "INTERFACE"}}
    out = proposal(a, p, inv, cands=[cand("o-quiet", "S_Quiet", pending=False, eligible=False, strong=False)])
    assert by_name(out)["S_Quiet"]["tier"] == EXCLUDED


async def test_excluded_a_dependent_unchanged_on_an_additive_change(ledger):
    a, p, inv = await uaw(ledger)
    row = {"uuid": "d-1", "name": "S_Dep", "type": "INTERFACE", "dependent_of": "S_Seed",
           "reason": "dependent unchanged, additive change"}
    out = proposal(a, p, inv, plan=plan_of(inv, excluded_dependents=[row]))
    e = by_name(out)["S_Dep"]
    assert e["tier"] == EXCLUDED and e["reason"] == "dependent unchanged, additive change"


async def test_scenario_11_a_test_object_is_excluded_by_the_denylist(ledger):
    a, p, inv = await uaw(ledger)
    test, scratch = ids(inv, "S_Thing_test", "Scratch Pad")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(test,)), today=seed_today(test),
                   cands=[cand(scratch, "Scratch Pad")])
    e = by_name(out)
    assert e["S_Thing_test"]["tier"] == EXCLUDED and 'pattern "*_test*"' in e["S_Thing_test"]["reason"]
    assert e["Scratch Pad"]["tier"] == EXCLUDED and 'pattern "*scratch*"' in e["Scratch Pad"]["reason"]
    assert any(s["source"] == "denylist" for s in e["S_Thing_test"]["signals"])


@pytest.mark.parametrize("name,pattern,hit", [
    ("PT_testtt", "*testtt*", True), ("PT_REVAN_TEST", "*_test*", True), ("My SCRATCH file", "*scratch*", True),
    ("PT_Dashboard", "*_test*", False), ("Latest", "*_test*", False),
])
def test_the_denylist_is_case_insensitive_on_the_name(name, pattern, hit):
    assert (TierConfig(denylist=(pattern,)).match(name) is not None) is hit


def test_the_denylist_setting(monkeypatch):
    assert TierConfig.from_env({}).denylist == ("*_test*", "*testtt*", "*scratch*")
    assert TierConfig.from_env({"TEST_OBJECT_DENYLIST": " *_tmp* , Draft* "}).denylist == ("*_tmp*", "Draft*")
    assert TierConfig.from_env({"TEST_OBJECT_DENYLIST": ""}).denylist == ()
    assert TierConfig(denylist=("Draft*",)).match("DRAFT report") == "Draft*"


# --------------------------------------------------------------------------- #
# A precedent is as weak as the weakest object that needs it
# --------------------------------------------------------------------------- #
async def test_a_precedent_of_an_auto_object_is_auto(ledger):
    a, p, inv = await uaw(ledger)
    seed, prec = ids(inv, "S_Seed", "S_Prec")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(seed,), required=((prec, (seed,)),)), today=seed_today(seed))
    e = by_name(out)["S_Prec"]
    assert e["tier"] == AUTO and e["reason"] == "required by S_Seed, which is auto" and e["origin"] == "dependent"
    assert any(s["source"] == "precedent_of_auto" for s in e["signals"]) and e["required_by"] == ["S_Seed"]


async def test_a_precedent_never_auto_includes_when_what_needs_it_is_review(ledger):
    a, p, inv = await uaw(ledger)
    unexpl, prec = ids(inv, "S_Unexpl", "S_Prec")                       # S_Unexpl is review: nothing explains it
    out = proposal(a, p, inv, plan=plan_of(inv, base=(unexpl,), required=((prec, (unexpl,)),)),
                   today=seed_today(unexpl, origin="inferred"))
    e = by_name(out)
    assert e["S_Unexpl"]["tier"] == REVIEW
    assert e["S_Prec"]["tier"] == REVIEW and e["S_Prec"]["reason"].startswith("required by S_Unexpl, which is review")
    assert any(s["source"] == "weakest_requirer" for s in e["S_Prec"]["signals"])


async def test_a_precedent_needed_only_by_an_excluded_object_is_excluded(ledger):
    a, p, inv = await uaw(ledger)
    test, prec = ids(inv, "S_Thing_test", "S_Prec")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(test,), required=((prec, (test,)),)), today=seed_today(test))
    e = by_name(out)
    assert e["S_Thing_test"]["tier"] == EXCLUDED and e["S_Prec"]["tier"] == EXCLUDED


async def test_the_weakest_of_several_requirers_wins(ledger):
    a, p, inv = await uaw(ledger)
    seed, unexpl, prec = ids(inv, "S_Seed", "S_Unexpl", "S_Prec")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(seed, unexpl), required=((prec, (seed, unexpl)),)),
                   today=seed_today(seed))
    e = by_name(out)
    assert e["S_Seed"]["tier"] == AUTO and e["S_Prec"]["tier"] == REVIEW and e["S_Prec"]["required_by"] == ["S_Seed", "S_Unexpl"]


async def test_inheritance_runs_down_a_chain_of_precedents(ledger):
    a, p, inv = await uaw(ledger)
    unexpl, p1, p2 = ids(inv, "S_Unexpl", "S_Prec", "S_Prec2")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(unexpl,), required=((p1, (unexpl,)), (p2, (p1,)))),
                   today=seed_today(unexpl, origin="inferred"))
    e = by_name(out)
    assert e["S_Prec"]["tier"] == REVIEW and e["S_Prec2"]["tier"] == REVIEW


async def test_a_precedent_with_its_own_problem_stays_review_under_an_auto_requirer(ledger):
    a, p, inv = await uaw(ledger)
    seed, sys_ = ids(inv, "S_Seed", "S_System")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(seed,), required=((sys_, (seed,)),)), today=seed_today(seed))
    e = by_name(out)
    assert e["S_Seed"]["tier"] == AUTO and e["S_System"]["tier"] == REVIEW and "system account" in e["S_System"]["reason"]


async def test_a_denylisted_precedent_goes_to_a_person_not_out_of_the_package(ledger):
    a, p, inv = await uaw(ledger)
    seed, test = ids(inv, "S_Seed", "S_Thing_test")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(seed,), required=((test, (seed,)),)), today=seed_today(seed))
    e = by_name(out)["S_Thing_test"]
    assert e["tier"] == REVIEW and "another object needs it" in e["reason"]


async def test_an_object_picked_in_its_own_right_is_corroborated_when_an_auto_object_requires_it(ledger):
    a, p, inv = await uaw(ledger)
    seed, prec = ids(inv, "S_Seed", "S_Prec")
    plan = plan_of(inv, base=(seed, prec))                         # both picked; nothing in the ticket explains S_Prec
    plan.base[1]["required_by_uuids"] = [seed]
    out = proposal(a, p, inv, plan=plan, today=seed_today(seed))
    e = by_name(out)["S_Prec"]
    assert e["tier"] == AUTO and e["reason"].startswith("required by S_Seed, which is auto") and e["origin"] == "dependent"
    assert any(s["source"] == "precedent_of_auto" for s in e["signals"]) and e["confidence"] == "high"


async def test_being_required_by_a_review_object_does_not_corroborate(ledger):
    a, p, inv = await uaw(ledger)
    unexpl, prec = ids(inv, "S_Unexpl", "S_Prec")
    plan = plan_of(inv, base=(unexpl, prec))
    plan.base[1]["required_by_uuids"] = [unexpl]
    out = proposal(a, p, inv, plan=plan)
    assert by_name(out)["S_Prec"]["tier"] == REVIEW and by_name(out)["S_Prec"]["reason"].startswith("unexplained")


async def test_a_precedent_cannot_rescue_an_object_that_has_a_conflict(ledger):
    a, p, inv = await uaw(ledger)
    seed, foreign = ids(inv, "S_Seed", "S_Foreign")
    plan = plan_of(inv, base=(seed, foreign))
    plan.base[1]["required_by_uuids"] = [seed]
    out = proposal(a, p, inv, plan=plan, today=seed_today(seed))
    assert by_name(out)["S_Foreign"]["tier"] == REVIEW and by_name(out)["S_Foreign"]["reason"].startswith("conflict:")


# --------------------------------------------------------------------------- #
# Output shape
# --------------------------------------------------------------------------- #
async def test_every_entry_has_a_reason_signals_and_a_confidence_label(ledger):
    a, p, inv = await uaw(ledger)
    (seed,) = ids(inv, "S_Seed")
    out = proposal(a, p, inv, plan=plan_of(inv, base=(seed,)), today=seed_today(seed),
                   deleted=[{"uuid": "gone", "name": None, "type": None, "shipped_token": "1"}])
    d = out.to_dict()
    assert set(d) >= {"auto", "review", "excluded", "conflicts", "warnings", "counts", "attribution_mode"}
    assert d["counts"] == {"auto": len(out.auto), "review": len(out.review), "excluded": len(out.excluded),
                           "conflicts": len(out.conflicts)}
    for e in out.entries():
        assert e["reason"] and e["reasons"] and isinstance(e["signals"], list) and e["tier"] in (AUTO, REVIEW, EXCLUDED)
        assert e["confidence"] in ("exact", "high", "medium", "low") and e["origin"] in ("seed", "inferred", "dependent")
        assert all(set(s) == {"source", "value", "weight"} for s in e["signals"])


async def test_the_unexplained_changes_listed_are_only_this_tickets(ledger):
    a, p, inv = await uaw(ledger)
    names = {e["name"] for e in proposal(a, p, inv).entries()}
    assert "S_Unexpl" in names and "S_Bob" not in names and "S_System" not in names     # not this ticket's work
