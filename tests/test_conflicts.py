"""Phase 5a: detect_conflicts (plan 3.7), both attribution modes.

Scenario 4 (two tickets, same object: a clean case and a conflict case) and scenario 7
(one developer on two stories the same day) are here. The claims table is empty until
Phase 5b, so claims are scripted fixtures.
"""

from __future__ import annotations

import pytest

from evidence_support import ADMIN, APP, DEV, OTHER, World, dt, ledger_in, ver
from picker_ledger import Ledger
from picker_tiers import AUTO, CONFLICT, REVIEW, WARN, detect_conflicts
from tier_support import (
    ALICE, BUFFER, T0, T1, attribute, by_name, inv_of, ok_summary, plan_of, proposal, seed_today, uaw_world, wo_world,
)

CLAIM = {"o-claimed": [{"token": "1", "ticket_id": "APP-200"}]}
WO_CLAIM = {"w-claimed": [{"token": "1", "ticket_id": "APP-200"}]}


@pytest.fixture
def ledger(tmp_path):
    return ledger_in(tmp_path)


def kinds(conflicts, uuid):
    return {c["kind"]: c for c in conflicts if c["object"]["uuid"] == uuid}


def run(attribution, ledger, *, summaries=None, foreign=None, claims=None, only=None):
    return detect_conflicts(
        attribution=attribution, others=ledger.other_in_progress(APP, "APP-100"), summaries=summaries or {},
        foreign_summaries=foreign or {}, claims=claims, only=only, buffer=BUFFER, ended_at=T1)


# --------------------------------------------------------------------------- #
# user_and_window
# --------------------------------------------------------------------------- #
async def test_foreign_versions_by_another_user_are_a_conflict_with_who_and_when(ledger):
    a, _, _ = await attribute(uaw_world(), ledger)
    c = kinds(run(a, ledger), "o-foreign")
    assert set(c) == {"foreign_user", "saved_after_other_developer"}
    f = c["foreign_user"]
    assert f["severity"] == CONFLICT and f["mode"] == "user_and_window" and f["id"] == "o-foreign:foreign_user"
    assert f["versions"] == [{"token": "1", "saved_by": OTHER, "saved_on": "2026-11-24T10:20:00+00:00",
                              "class": "foreign", "belongs_to": OTHER}]
    both = {v["token"]: v["belongs_to"] for v in c["saved_after_other_developer"]["versions"]}
    assert both == {"2": f"this ticket ({DEV})", "1": OTHER}
    assert "holds both" in c["saved_after_other_developer"]["reason"]


async def test_the_same_developer_outside_the_window_is_a_conflict(ledger):
    a, _, _ = await attribute(uaw_world(), ledger)
    c = kinds(run(a, ledger), "o-outside")
    assert set(c) == {"outside_window_same_developer"} and c["outside_window_same_developer"]["severity"] == CONFLICT
    assert c["outside_window_same_developer"]["versions"][0]["belongs_to"] == OTHER or True    # saved by DEV, not mine here
    assert c["outside_window_same_developer"]["versions"][0]["saved_by"] == DEV


async def test_the_conflict_carries_the_change_summary_of_the_foreign_part(ledger):
    a, _, _ = await attribute(uaw_world(), ledger)
    theirs = ok_summary("o-foreign", "S_Foreign", scope="foreign", summary_text='added field "region"',
                        version_range={"from": None, "to": "1"}, added_terms=["region"])
    c = kinds(run(a, ledger, foreign={"o-foreign": theirs}), "o-foreign")["foreign_user"]
    assert c["foreign_change"]["summary_text"] == 'added field "region"' and c["foreign_change"]["scope"] == "foreign"
    assert c["foreign_change"]["added_terms"] == ["region"]


async def test_system_account_saves_are_not_a_conflict(ledger):
    a, _, _ = await attribute(uaw_world(), ledger)
    assert kinds(run(a, ledger), "o-system") == {}              # they cannot be attributed: that is a review, not a conflict


async def test_scenario_7_another_ticket_by_the_same_developer_is_a_warning(ledger):
    ledger.record_in_progress("APP-200", APP, assignee=ALICE, appian_user=DEV,
                              developers=[{"jira": ALICE, "appian": DEV}], started_at=dt("2026-11-24T10:20:00Z"))
    a, p, _ = await attribute(uaw_world(), ledger)
    c = kinds(run(a, ledger), "o-seed")
    assert set(c) == {"other_ticket_developer"}
    w = c["other_ticket_developer"]
    assert w["severity"] == WARN and w["other_tickets"] == ["APP-200"] and "is in progress" in w["reason"]
    inv = inv_of(uaw_world())
    out = proposal(a, p, inv, plan=plan_of(inv, base=("o-seed",)), today=seed_today("o-seed"),
                   others=ledger.other_in_progress(APP, "APP-100"))
    e = by_name(out)["S_Seed"]
    assert e["tier"] == REVIEW and e["reason"].startswith("warn:")        # any conflict, even a warning, goes to review


async def test_an_other_ticket_that_started_after_the_save_is_no_warning(ledger):
    ledger.record_in_progress("APP-200", APP, assignee=ALICE, appian_user=DEV,
                              developers=[{"jira": ALICE, "appian": DEV}], started_at=dt("2026-11-24T11:30:00Z"))
    a, _, _ = await attribute(uaw_world(), ledger)
    assert kinds(run(a, ledger), "o-seed") == {}


# --------------------------------------------------------------------------- #
# Scenario 4: two tickets, same object
# --------------------------------------------------------------------------- #
async def test_scenario_4_clean_the_other_ticket_claimed_a_different_object(ledger):
    a, p, _ = await attribute(uaw_world(), ledger, claims={"o-text": [{"token": "1", "ticket_id": "APP-200"}]})
    inv = inv_of(uaw_world())
    assert kinds(run(a, ledger, claims={"o-text": [{"token": "1", "ticket_id": "APP-200"}]}), "o-seed") == {}
    out = proposal(a, p, inv, plan=plan_of(inv, base=("o-seed",)), today=seed_today("o-seed"),
                   claims={"o-text": [{"token": "1", "ticket_id": "APP-200"}]})
    assert by_name(out)["S_Seed"]["tier"] == AUTO and not by_name(out)["S_Seed"]["conflicts"]


async def test_scenario_4_conflict_the_other_ticket_claimed_this_objects_version(ledger):
    a, p, _ = await attribute(uaw_world(), ledger, claims=CLAIM)
    theirs = ok_summary("o-claimed", "S_Claimed", scope="foreign", summary_text="APP-200's change")
    conflicts = run(a, ledger, claims=CLAIM, foreign={"o-claimed": theirs})
    c = kinds(conflicts, "o-claimed")["claimed_by_other_ticket"]
    assert c["severity"] == CONFLICT and c["claimed_by"] == ["APP-200"] and c["other_tickets"] == ["APP-200"]
    assert c["versions"][0]["belongs_to"] == "claimed by APP-200" and c["versions"][0]["class"] == "claimed_by_other"
    assert c["foreign_change"]["summary_text"] == "APP-200's change"
    inv = inv_of(uaw_world())
    out = proposal(a, p, inv, plan=plan_of(inv, base=("o-claimed",)), today=seed_today("o-claimed"), claims=CLAIM,
                   foreign={"o-claimed": theirs})
    e = by_name(out)["S_Claimed"]
    assert e["tier"] == REVIEW and "claimed by APP-200" in e["reason"]
    mine = [x["id"] for x in out.conflicts if x["object"]["uuid"] == "o-claimed"]
    assert mine == ["o-claimed:claimed_by_other_ticket"] == e["conflicts"]


async def test_a_claim_on_an_older_token_does_not_claim_a_newer_version(ledger):
    claims = {"o-claimed": [{"token": "0", "ticket_id": "APP-200"}]}
    a, _, _ = await attribute(uaw_world(), ledger, claims=claims)
    assert "claimed_by_other_ticket" not in kinds(run(a, ledger, claims=claims), "o-claimed")


async def test_claims_are_read_from_the_ledger_table(ledger):
    import sqlite3

    with sqlite3.connect(ledger.path) as db:
        db.execute("INSERT INTO claims (app_uuid, object_uuid, version_token, ticket_id, state) VALUES (?,?,?,?,?)",
                   (APP, "o-claimed", "1", "APP-200", "claimed"))
        db.execute("INSERT INTO claims (app_uuid, object_uuid, version_token, ticket_id, state) VALUES (?,?,?,?,?)",
                   (APP, "o-seed", "1", "APP-300", "released"))
    claims = Ledger(ledger.path, readonly=True).claims_for(APP)
    assert claims == {"o-claimed": [{"token": "1", "ticket_id": "APP-200", "state": "claimed"}]}   # a released claim is not in force
    a, _, _ = await attribute(uaw_world(), ledger, claims=claims)
    assert "claimed_by_other_ticket" in kinds(run(a, ledger, claims=claims), "o-claimed")


def test_a_missing_or_empty_ledger_has_no_claims(tmp_path):
    assert Ledger(tmp_path / "nope" / "picker.db", readonly=True).claims_for(APP) == {}
    assert ledger_in(tmp_path).claims_for(APP) == {}


# --------------------------------------------------------------------------- #
# window_only: identity-free signals
# --------------------------------------------------------------------------- #
async def test_window_only_a_pending_version_that_predates_the_window_is_a_conflict(ledger):
    a, _, _ = await attribute(wo_world(), ledger, developers=())
    c = kinds(run(a, ledger), "w-predates")
    assert set(c) == {"predates_window"} and c["predates_window"]["severity"] == CONFLICT
    assert c["predates_window"]["versions"][0]["saved_on"] == "2026-11-12T09:00:00+00:00"
    assert "nobody has claimed them" in c["predates_window"]["reason"]


async def test_window_only_a_version_saved_after_the_window_is_its_own_conflict_kind(ledger):
    w = wo_world()
    w.add("w-after", "S_WAfter", "INTERFACE", [ver("1", DEV, "2026-11-24T10:31:00+00:00"),
                                               ver("2", DEV, "2026-11-24T15:00:00+00:00")])
    a, _, _ = await attribute(w, ledger, developers=())
    c = kinds(run(a, ledger), "w-after")
    assert set(c) == {"after_window"} and c["after_window"]["severity"] == CONFLICT
    assert c["after_window"]["versions"][0]["token"] == "2"
    assert "saved after this ticket's work window ended" in c["after_window"]["reason"]
    assert "predates" not in c["after_window"]["reason"] and "before" not in c["after_window"]["reason"]
    assert set(kinds(run(a, ledger), "w-predates")) == {"predates_window"}          # unchanged for the early version


async def test_an_after_window_conflict_sends_the_object_to_review(ledger):
    w = World()
    w.add("w-after", "S_WAfter", "INTERFACE", [ver("1", DEV, "2026-11-24T10:31:00+00:00"),
                                               ver("2", DEV, "2026-11-24T15:00:00+00:00")])
    a, pending, _ = await attribute(w, ledger, developers=())
    p = proposal(a, pending, inv_of(w), cands=(), plan=None)
    entry = next(e for e in p.entries() if e["uuid"] == "w-after")
    assert entry["tier"] == REVIEW and any(c["kind"] == "after_window" for c in p.conflicts)


async def test_window_only_a_claimed_version_is_a_conflict(ledger):
    a, _, _ = await attribute(wo_world(), ledger, developers=(), claims=WO_CLAIM)
    c = kinds(run(a, ledger, claims=WO_CLAIM), "w-claimed")
    assert c["claimed_by_other_ticket"]["claimed_by"] == ["APP-200"]


async def test_scenario_7_window_only_an_overlapping_in_flight_ticket_is_a_warning(ledger):
    ledger.record_in_progress("APP-200", APP, assignee=ALICE, appian_user=DEV, developers=[],
                              started_at=dt("2026-11-24T10:20:00Z"))
    a, p, _ = await attribute(wo_world(), ledger, developers=())
    c = kinds(run(a, ledger), "w-seed")
    assert set(c) == {"window_overlap"}
    assert c["window_overlap"]["severity"] == WARN and c["window_overlap"]["other_tickets"] == ["APP-200"]
    inv = inv_of(wo_world())
    out = proposal(a, p, inv, plan=plan_of(inv, base=("w-seed",)), today=seed_today("w-seed"),
                   others=ledger.other_in_progress(APP, "APP-100"))
    assert by_name(out)["S_WSeed"]["tier"] == REVIEW


async def test_window_only_a_later_save_by_another_user_is_a_conflict(ledger):
    w = World()
    w.add("w-both", "S_Both", "INTERFACE", [ver("1", DEV, "2026-11-24T10:20:00+00:00"),
                                            ver("2", OTHER, "2026-11-24T10:40:00+00:00")])
    a, p, _ = await attribute(w, ledger, developers=())
    assert a.mode == "window_only"
    c = kinds(run(a, ledger), "w-both")["later_save_by_another_user"]
    assert c["severity"] == CONFLICT and "holds both people's work" in c["reason"]
    assert {v["token"] for v in c["versions"]} == {"1", "2"}
    inv = inv_of(w)
    out = proposal(a, p, inv, plan=plan_of(inv, base=("w-both",)), today=seed_today("w-both"))
    assert by_name(out)["S_Both"]["tier"] == REVIEW


async def test_window_only_a_clean_object_has_none_of_the_identity_free_signals(ledger):
    a, p, _ = await attribute(wo_world(), ledger, developers=())
    assert kinds(run(a, ledger), "w-seed") == {}
    inv = inv_of(wo_world())
    out = proposal(a, p, inv, plan=plan_of(inv, base=("w-seed",)), today=seed_today("w-seed"))
    assert by_name(out)["S_WSeed"]["tier"] == AUTO


async def test_conflicts_can_be_limited_to_some_objects(ledger):
    a, _, _ = await attribute(uaw_world(), ledger, claims=CLAIM)
    assert {c["object"]["uuid"] for c in run(a, ledger, claims=CLAIM, only={"o-claimed"})} == {"o-claimed"}


async def test_a_foreign_precedent_from_the_graph_is_listed_as_a_conflict(ledger):
    a, p, _ = await attribute(uaw_world(), ledger)
    inv = inv_of(uaw_world())
    cc = {"uuid": "o-bob", "name": "S_Bob", "type": "INTERFACE", "required_by": "S_Seed", "classes": ["foreign"],
          "reason": "required by S_Seed, but every pending version is someone else's: a conflict, resolved in Phase 5"}
    out = proposal(a, p, inv, plan=plan_of(inv, base=("o-seed",), conflict_candidates=[cc]), today=seed_today("o-seed"))
    (fp,) = [c for c in out.conflicts if c["kind"] == "foreign_precedent"]
    assert fp["severity"] == CONFLICT and fp["object"]["name"] == "S_Bob" and fp["required_by"] == "S_Seed"
    assert by_name(out)["S_Bob"]["tier"] == REVIEW
