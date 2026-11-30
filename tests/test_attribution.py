"""attribute_changes: mode selection, the work window, the In Progress snapshot,
and the per-version classification (mine, foreign, claimed_by_other, system).

Everything here is fixture-driven: the live test environment has a single
account, so multi-user behavior can only be exercised against scripted histories.
"""

from __future__ import annotations

import pytest

from evidence_support import (
    ADMIN, APP, DEV, ENV, OTHER, FakeCdt, World, config, ctx_for, dt, evidence_hub, ledger_in, ver,
)
from picker_evidence import (
    CLAIMED, FOREIGN, MINE, MODE_USER_AND_WINDOW, MODE_WINDOW_ONLY, SYSTEM, UNKNOWN,
    attribute_changes, discover_pending, take_snapshot,
)

SVC = "svc.account"
BASELINE = dt("2026-11-01T00:00:00Z")
T0 = dt("2026-11-24T10:00:00Z")          # In Progress
T1 = dt("2026-11-24T12:00:00Z")          # Ready for Test
ALICE = "alice@jira"
UNMAPPED = "carol@jira"


@pytest.fixture
def ledger(tmp_path):
    return ledger_in(tmp_path)


def inv_of(world):
    return {o.uuid: {"name": o.name, "type": o.type} for o in world.objects.values()}


def multi_user_world():
    """Objects saved by different people. Alice is this ticket's developer."""
    w = World()
    w.add("iface-a", "S_A", "INTERFACE", [
        ver("1", OTHER, "2026-11-10T09:00:00+00:00"),       # earlier work by Bob
        ver("2", DEV, "2026-11-24T10:30:00+00:00"),         # Alice, in the window
    ])
    w.add("iface-b", "S_B", "INTERFACE", [ver("1", OTHER, "2026-11-24T10:45:00+00:00")])   # Bob, in the window
    w.add("iface-c", "S_C", "INTERFACE", [ver("1", DEV, "2026-11-24T10:50:00+00:00")])     # Alice, claimed elsewhere
    w.add("iface-d", "S_D", "INTERFACE", [ver("1", SVC, "2026-11-24T11:00:00+00:00")])     # a service account
    w.add("rule-e", "S_E", "EXPRESSION_RULE", [ver("1", DEV, "2026-11-20T08:00:00+00:00")])  # Alice, before the work
    return w


async def attribute(
    world, ledger, *, cfg=None, developers=(ALICE,), ticket="APP-100", started=T0, ended=T1,
    work_started_at=None, claims=None, baseline=BASELINE, inv=None, hub=None,
):
    if baseline is not None:
        ledger.set_baseline(APP, ENV, baseline)
    if started is not None:
        ledger.record_in_progress(ticket, APP, assignee=ALICE, appian_user=DEV, developers=[], started_at=started)
    hub = hub or evidence_hub(world)
    ctx = ctx_for(hub)
    cfg = cfg or config(system_accounts=frozenset({SVC}))
    pending = await discover_pending(
        ctx, ledger, cfg, app_uuid=APP, app_name=None, env=ENV, inventory=inv if inv is not None else inv_of(world),
    )
    result = await attribute_changes(
        ctx, ledger, cfg, pending, ticket_id=ticket, app_uuid=APP, jira_developers=list(developers),
        work_started_at=work_started_at, ended_at=ended, claims=claims,
    )
    return result, pending, hub


def klass(result, uuid):
    return [v.klass for v in result.by_uuid()[uuid].versions]


# --------------------------------------------------------------------------- #
# Mode selection
# --------------------------------------------------------------------------- #
async def test_mapped_developer_and_several_users_selects_user_and_window(ledger):
    result, _, _ = await attribute(multi_user_world(), ledger)
    assert result.mode == MODE_USER_AND_WINDOW
    assert result.observed_users == [DEV, OTHER]          # the service account is not counted
    assert "2 distinct non-system users" in result.mode_reason


async def test_single_account_environment_falls_back_to_window_only(ledger):
    w = World()
    w.add("i1", "S_One", "INTERFACE", [ver("1", ADMIN, "2026-11-24T10:30:00+00:00")])
    result, _, _ = await attribute(w, ledger)
    assert result.mode == MODE_WINDOW_ONLY
    assert "1 distinct non-system user" in result.mode_reason and ADMIN in result.mode_reason


async def test_unmapped_developer_selects_window_only_even_with_many_users(ledger):
    result, _, _ = await attribute(multi_user_world(), ledger, developers=(UNMAPPED,))
    assert result.mode == MODE_WINDOW_ONLY
    assert "unmapped developer(s): carol@jira" in result.mode_reason
    assert [w["code"] for w in result.warnings][:1] == ["unmapped_developer"]


async def test_one_unmapped_developer_among_several_selects_window_only(ledger):
    result, _, _ = await attribute(multi_user_world(), ledger, developers=(ALICE, UNMAPPED))
    assert result.mode == MODE_WINDOW_ONLY
    assert [d.appian for d in result.developers] == [DEV, None]


async def test_no_developer_on_the_ticket_selects_window_only(ledger):
    result, _, _ = await attribute(multi_user_world(), ledger, developers=())
    assert result.mode == MODE_WINDOW_ONLY and "no developer" in result.mode_reason


async def test_system_accounts_are_not_counted_as_distinct_users(ledger):
    w = World()
    w.add("i1", "S_One", "INTERFACE", [ver("1", DEV, "2026-11-24T10:30:00+00:00")])
    w.add("i2", "S_Two", "INTERFACE", [ver("1", SVC, "2026-11-24T10:40:00+00:00")])
    result, _, _ = await attribute(w, ledger)                      # SVC is a system account
    assert result.mode == MODE_WINDOW_ONLY and result.observed_users == [DEV]


async def test_same_two_users_count_when_neither_is_a_system_account(ledger):
    w = World()
    w.add("i1", "S_One", "INTERFACE", [ver("1", DEV, "2026-11-24T10:30:00+00:00")])
    w.add("i2", "S_Two", "INTERFACE", [ver("1", SVC, "2026-11-24T10:40:00+00:00")])
    result, _, _ = await attribute(w, ledger, cfg=config())         # nothing configured as a system account
    assert result.mode == MODE_USER_AND_WINDOW and result.observed_users == [DEV, SVC]


# --------------------------------------------------------------------------- #
# user_and_window classification
# --------------------------------------------------------------------------- #
async def test_user_mode_classifies_each_version(ledger):
    result, _, _ = await attribute(multi_user_world(), ledger)
    assert result.mode == MODE_USER_AND_WINDOW
    assert klass(result, "iface-a") == [MINE, FOREIGN]             # v2 (Alice, in window), v1 (Bob, earlier)
    assert klass(result, "iface-b") == [FOREIGN]                   # Bob, even though in the window
    assert klass(result, "iface-c") == [MINE]
    assert klass(result, "iface-d") == [SYSTEM]
    assert klass(result, "rule-e") == [FOREIGN]                    # Alice, but before the work began
    e = result.by_uuid()["rule-e"].versions[0]
    assert e.signals == ["outside_window"] and "not during this ticket's work" in e.reason
    b = result.by_uuid()["iface-b"].versions[0]
    assert "not a developer on this ticket" in b.reason


async def test_user_mode_all_mine_means_every_pending_version_is_this_tickets(ledger):
    result, _, _ = await attribute(multi_user_world(), ledger)
    by = result.by_uuid()
    assert by["iface-c"].all_mine and not by["iface-a"].all_mine and not by["iface-b"].all_mine
    assert by["iface-a"].counts == {MINE: 1, FOREIGN: 1}


async def test_user_mode_claimed_by_another_ticket(ledger):
    claims = {"iface-c": [{"token": "1", "ticket_id": "APP-77"}]}
    result, _, _ = await attribute(multi_user_world(), ledger, claims=claims)
    v = result.by_uuid()["iface-c"].versions[0]
    assert v.klass == CLAIMED and v.signals == ["claimed_by_other"] and "APP-77" in v.reason


async def test_a_claim_by_this_ticket_or_for_another_token_is_not_a_conflict(ledger):
    claims = {"iface-c": [{"token": "1", "ticket_id": "APP-100"}, {"token": "9", "ticket_id": "APP-77"}]}
    result, _, _ = await attribute(multi_user_world(), ledger, claims=claims)
    assert klass(result, "iface-c") == [MINE]


async def test_claimed_beats_system_and_mine(ledger):
    claims = {"iface-d": [{"token": "1", "ticket_id": "APP-77"}]}
    result, _, _ = await attribute(multi_user_world(), ledger, claims=claims)
    assert klass(result, "iface-d") == [CLAIMED]


async def test_user_mode_does_not_compute_overlap_signals(ledger):
    ledger.record_in_progress("APP-200", APP, assignee=None, appian_user=OTHER, developers=[],
                              started_at=dt("2026-11-24T09:00:00Z"))
    result, _, _ = await attribute(multi_user_world(), ledger)
    assert result.mode == MODE_USER_AND_WINDOW
    assert all(o.overlap_tickets == [] and "overlap" not in o.signals for o in result.objects)


async def test_cdt_has_no_author_so_it_cannot_be_called_mine_in_user_mode(ledger):
    cdt = "{urn:com:appian:types:S}S_Order"
    w = multi_user_world()
    w.cdts[cdt] = FakeCdt(cdt, "v-1", "2026-11-24T10:40:00+00:00")
    inv = {**inv_of(w), cdt: {"name": "S_Order", "type": "DATA_TYPE", "typeReference": cdt}}
    result, _, _ = await attribute(w, ledger, inv=inv)
    assert result.mode == MODE_USER_AND_WINDOW
    assert klass(result, cdt) == [UNKNOWN]


# --------------------------------------------------------------------------- #
# Work window
# --------------------------------------------------------------------------- #
async def test_window_start_prefers_the_payload_then_in_progress_then_previous_ready_then_baseline(ledger):
    w = multi_user_world()
    ledger.mark_ready("APP-50", APP, ready_at=dt("2026-11-23T17:00:00Z"), appian_user=DEV)

    explicit = dt("2026-11-24T09:30:00Z")
    r, _, _ = await attribute(w, ledger, work_started_at=explicit)
    assert (r.window_start, r.window_start_source) == (explicit, "payload.work_started_at")

    r, _, _ = await attribute(w, ledger)
    assert (r.window_start, r.window_start_source) == (T0, "in_progress_event")

    r, _, _ = await attribute(w, ledger, ticket="APP-101", started=None)      # no In Progress row for this ticket
    assert (r.window_start, r.window_start_source) == (dt("2026-11-23T17:00:00Z"), "previous_ready_for_test")

    r, _, _ = await attribute(w, ledger, ticket="APP-102", started=None, developers=(UNMAPPED,))
    assert (r.window_start, r.window_start_source) == (BASELINE, "baseline")


async def test_with_no_window_start_at_all_nothing_is_placed_in_this_tickets_work(ledger):
    w = multi_user_world()
    result, _, _ = await attribute(w, ledger, started=None, baseline=None, developers=(UNMAPPED,))
    assert result.window_start is None and result.changed_set_source == "none"
    assert "no_window_start" in [x["code"] for x in result.warnings]
    assert all(v.klass != MINE for o in result.objects for v in o.versions)


async def test_several_developers_use_the_earliest_previous_ready_event(ledger):
    w = multi_user_world()
    ledger.mark_ready("APP-50", APP, ready_at=dt("2026-11-23T17:00:00Z"), appian_user=DEV)
    ledger.mark_ready("APP-51", APP, ready_at=dt("2026-11-22T17:00:00Z"), appian_user=OTHER)
    r, _, _ = await attribute(w, ledger, started=None, developers=(ALICE, "bob@jira"))
    assert r.window_start == dt("2026-11-22T17:00:00Z")


@pytest.mark.parametrize("saved_at, in_window", [
    ("2026-11-24T09:46:00+00:00", True),     # 14 min before In Progress: inside the 15 minute buffer
    ("2026-11-24T09:44:00+00:00", False),    # 16 min before
    ("2026-11-24T12:14:00+00:00", True),     # 14 min after Ready for Test
    ("2026-11-24T12:16:00+00:00", False),    # 16 min after
])
async def test_buffer_applies_on_both_sides_of_the_window(ledger, saved_at, in_window):
    w = multi_user_world()
    w.add("edge", "S_Edge", "INTERFACE", [ver("1", DEV, saved_at)])
    result, _, _ = await attribute(w, ledger)
    assert klass(result, "edge") == [MINE if in_window else FOREIGN]
    assert result.buffer_minutes == 15 and result.changed_set_source == "window"
    assert "no_snapshot" in [x["code"] for x in result.warnings]


# --------------------------------------------------------------------------- #
# In Progress snapshot
# --------------------------------------------------------------------------- #
async def snapshot(world, ledger, ticket="APP-100", taken_at=T0):
    hub = evidence_hub(world)
    objects = await take_snapshot(ctx_for(hub), APP)
    ledger.save_snapshot(ticket, APP, taken_at, objects)
    return objects


def snapshot_world():
    """State at In Progress: A was last saved by Alice yesterday, X is Bob's old work."""
    w = World()
    w.add("iface-a", "S_A", "INTERFACE", [ver("1", DEV, "2026-11-23T09:00:00+00:00")])
    w.add("iface-x", "S_X", "INTERFACE", [ver("1", OTHER, "2026-11-10T09:00:00+00:00")])
    return w


async def test_snapshot_marks_changed_objects_and_places_only_later_versions_in_the_ticket(ledger):
    w = snapshot_world()
    ledger.set_baseline(APP, ENV, BASELINE)
    ledger.record_in_progress("APP-100", APP, assignee=ALICE, appian_user=DEV, developers=[], started_at=T0)
    taken = await snapshot(w, ledger)
    assert set(taken) == {"iface-a", "iface-x"}

    w.save("iface-a", "2", DEV, "2026-11-24T10:30:00+00:00")                       # work after In Progress
    w.add("iface-n", "S_N", "INTERFACE", [ver("1", DEV, "2026-11-24T11:00:00+00:00")])   # created after it
    result, _, hub = await attribute(w, ledger, baseline=None, started=None)

    assert result.changed_set_source == "snapshot" and result.snapshot_taken_at == T0
    assert result.changed_count == 2                                               # A and N; X did not move
    assert klass(result, "iface-a") == [MINE, FOREIGN]    # v2 after the snapshot; v1 is yesterday's work
    assert result.by_uuid()["iface-a"].versions[1].signals == ["outside_window"]
    assert klass(result, "iface-n") == [MINE]             # not in the snapshot: every version is new
    assert klass(result, "iface-x") == [FOREIGN]          # unchanged since In Progress
    assert "no_snapshot" not in [x["code"] for x in result.warnings]


async def test_snapshot_is_primary_even_when_the_clock_window_disagrees(ledger):
    w = snapshot_world()
    ledger.set_baseline(APP, ENV, BASELINE)
    ledger.record_in_progress("APP-100", APP, assignee=ALICE, appian_user=DEV, developers=[], started_at=T0)
    await snapshot(w, ledger)
    # Saved at 07:00, hours before the clock window opens at 10:00 (minus the buffer), but after the snapshot's A.
    w.save("iface-a", "2", DEV, "2026-11-24T07:00:00+00:00")
    result, _, _ = await attribute(w, ledger, baseline=None, started=None)
    assert result.changed_set_source == "snapshot"
    assert result.by_uuid()["iface-a"].versions[0].klass == MINE


async def test_snapshot_listing_starts_a_day_before_the_snapshot_and_sends_a_date_only(ledger):
    w = snapshot_world()
    ledger.set_baseline(APP, ENV, BASELINE)
    ledger.record_in_progress("APP-100", APP, assignee=ALICE, appian_user=DEV, developers=[], started_at=T0)
    await snapshot(w, ledger)
    w.scan_args.clear()
    w.save("iface-a", "2", DEV, "2026-11-24T10:30:00+00:00")
    await attribute(w, ledger, baseline=None, started=None)
    sent = {a["lastModifiedFrom"] for a in w.scan_args if "lastModifiedFrom" in a}
    assert "2026-11-23" in sent                    # taken_at 2026-11-24 minus one day
    assert all(len(s) == 10 for s in sent)


async def test_version_within_a_second_of_the_snapshot_value_predates_the_ticket(ledger):
    # The rounded savedOn of the version the snapshot already saw is up to ~1s after its lastModifiedOn.
    w = World()
    w.add("iface-a", "S_A", "INTERFACE", [ver("1", DEV, "2026-11-23T09:00:01+00:00")], lmo="2026-11-23 09:00:00.400")
    w.add("iface-x", "S_X", "INTERFACE", [ver("1", OTHER, "2026-11-10T09:00:00+00:00")])
    ledger.set_baseline(APP, ENV, BASELINE)
    ledger.record_in_progress("APP-100", APP, assignee=ALICE, appian_user=DEV, developers=[], started_at=T0)
    await snapshot(w, ledger)
    w.save("iface-a", "2", DEV, "2026-11-24T10:30:00+00:00")
    w.objects["iface-a"].lmo = None                                  # lastModifiedOn follows the newest save again
    result, _, _ = await attribute(w, ledger, baseline=None, started=None)
    assert klass(result, "iface-a") == [MINE, FOREIGN]


async def test_cdt_saved_after_the_snapshot_is_in_scope_and_before_it_is_not(ledger):
    cdt_new, cdt_old = "{urn:com:appian:types:S}S_New", "{urn:com:appian:types:S}S_Old"
    w = snapshot_world()
    ledger.set_baseline(APP, ENV, BASELINE)
    ledger.record_in_progress("APP-100", APP, assignee=ALICE, appian_user=DEV, developers=[], started_at=T0)
    await snapshot(w, ledger)
    w.cdts[cdt_new] = FakeCdt(cdt_new, "v-9", "2026-11-24T10:30:00+00:00")
    w.cdts[cdt_old] = FakeCdt(cdt_old, "v-1", "2026-11-23T08:00:00+00:00")
    inv = {**inv_of(w), cdt_new: {"name": "S_New", "type": "DATA_TYPE", "typeReference": cdt_new},
           cdt_old: {"name": "S_Old", "type": "DATA_TYPE", "typeReference": cdt_old}}
    result, _, _ = await attribute(w, ledger, baseline=None, started=None, inv=inv, developers=(UNMAPPED,))
    # In window_only the author is not used, so a CDT's missing author does not matter.
    assert result.mode == MODE_WINDOW_ONLY
    assert klass(result, cdt_new) == [MINE]
    assert klass(result, cdt_old) == [FOREIGN]
    assert result.by_uuid()[cdt_old].versions[0].signals == ["predates_window"]


# --------------------------------------------------------------------------- #
# window_only signals
# --------------------------------------------------------------------------- #
def window_only_world():
    w = World()
    w.add("iface-a", "S_A", "INTERFACE", [ver("1", ADMIN, "2026-11-24T10:30:00+00:00")])      # in the window
    w.add("iface-old", "S_Old", "INTERFACE", [ver("1", ADMIN, "2026-11-10T09:00:00+00:00")])  # before the window
    w.add("iface-svc", "S_Svc", "INTERFACE", [ver("1", SVC, "2026-11-24T10:40:00+00:00")])    # shared account
    w.add("iface-c", "S_C", "INTERFACE", [ver("1", ADMIN, "2026-11-24T10:50:00+00:00")])      # claimed elsewhere
    return w


async def test_window_only_clean_object_is_all_mine_without_signals(ledger):
    result, _, _ = await attribute(window_only_world(), ledger, developers=(UNMAPPED,))
    assert result.mode == MODE_WINDOW_ONLY
    a = result.by_uuid()["iface-a"]
    assert a.all_mine and a.signals == [] and a.versions[0].klass == MINE
    assert "identity not used" in a.versions[0].reason


async def test_window_only_ignores_who_saved_it(ledger):
    w = World()
    w.add("i-bob", "S_Bob", "INTERFACE", [ver("1", OTHER, "2026-11-24T10:30:00+00:00")])
    result, _, _ = await attribute(w, ledger, developers=(UNMAPPED,))
    assert klass(result, "i-bob") == [MINE]


async def test_window_only_predates_window_signal_c(ledger):
    result, _, _ = await attribute(window_only_world(), ledger, developers=(UNMAPPED,))
    old = result.by_uuid()["iface-old"]
    assert old.versions[0].klass == FOREIGN and old.signals == ["predates_window"]


async def test_window_only_a_version_saved_after_the_window_is_after_window_not_predates(ledger):
    w = World()
    w.add("iface-late", "S_Late", "INTERFACE", [ver("1", ADMIN, "2026-11-24T10:30:00+00:00"),
                                                ver("2", ADMIN, "2026-11-24T14:00:00+00:00")])
    w.add("iface-old", "S_Old", "INTERFACE", [ver("1", ADMIN, "2026-11-10T09:00:00+00:00")])
    result, _, _ = await attribute(w, ledger, developers=(UNMAPPED,))
    late = result.by_uuid()["iface-late"]
    newest, older = late.versions[0], late.versions[1]
    assert newest.klass == FOREIGN and newest.signals == ["after_window"]
    assert newest.reason == "saved after this ticket's work window ended"
    assert older.klass == MINE
    old = result.by_uuid()["iface-old"].versions[0]
    assert old.signals == ["predates_window"] and old.reason == "saved before this ticket's work began"


async def test_window_only_claimed_by_other_signal_b(ledger):
    claims = {"iface-c": [{"token": "1", "ticket_id": "APP-77"}]}
    result, _, _ = await attribute(window_only_world(), ledger, developers=(UNMAPPED,), claims=claims)
    c = result.by_uuid()["iface-c"]
    assert c.versions[0].klass == CLAIMED and c.signals == ["claimed_by_other"]


async def test_window_only_system_account_cannot_be_attributed(ledger):
    result, _, _ = await attribute(window_only_world(), ledger, developers=(UNMAPPED,))
    s = result.by_uuid()["iface-svc"]
    assert s.versions[0].klass == SYSTEM and s.signals == ["system_account"]


async def test_window_only_overlap_with_another_in_progress_ticket_signal_a(ledger):
    ledger.record_in_progress("APP-200", APP, assignee=None, appian_user=None, developers=[],
                              started_at=dt("2026-11-24T09:00:00Z"))
    result, _, _ = await attribute(window_only_world(), ledger, developers=(UNMAPPED,))
    a = result.by_uuid()["iface-a"]
    assert a.signals == ["overlap"] and a.overlap_tickets == ["APP-200"]
    assert a.versions[0].klass == MINE and "APP-200" in a.versions[0].reason
    # Versions outside this ticket's work carry no overlap signal.
    assert result.by_uuid()["iface-old"].signals == ["predates_window"]


async def test_overlap_only_counts_versions_saved_after_both_tickets_started(ledger):
    # The other ticket started at 11:45; this version was saved at 10:30, before it.
    ledger.record_in_progress("APP-200", APP, assignee=None, appian_user=None, developers=[],
                              started_at=dt("2026-11-24T11:45:00Z"))
    result, _, _ = await attribute(window_only_world(), ledger, developers=(UNMAPPED,))
    assert result.by_uuid()["iface-a"].signals == []
    # ...but one saved at 11:50 is inside the overlap.
    w = window_only_world()
    w.save("iface-a", "2", ADMIN, "2026-11-24T11:50:00+00:00")
    result, _, _ = await attribute(w, ledger, developers=(UNMAPPED,))
    flagged = {v.token: v.signals for v in result.by_uuid()["iface-a"].versions}
    assert flagged == {"2": ["overlap"], "1": []}


async def test_a_ticket_that_already_reached_ready_for_test_is_not_an_overlap(ledger):
    ledger.record_in_progress("APP-200", APP, assignee=None, appian_user=None, developers=[],
                              started_at=dt("2026-11-24T09:00:00Z"))
    ledger.mark_ready("APP-200", APP, ready_at=dt("2026-11-24T09:50:00Z"))
    result, _, _ = await attribute(window_only_world(), ledger, developers=(UNMAPPED,))
    assert result.by_uuid()["iface-a"].signals == []


async def test_overlap_through_both_changed_sets(ledger):
    w = World()
    w.add("iface-a", "S_A", "INTERFACE", [ver("1", ADMIN, "2026-11-23T09:00:00+00:00")])
    w.add("iface-x", "S_X", "INTERFACE", [ver("1", ADMIN, "2026-11-10T09:00:00+00:00")])
    ledger.set_baseline(APP, ENV, BASELINE)
    for ticket, at in (("APP-200", dt("2026-11-24T09:00:00Z")), ("APP-100", T0)):
        ledger.record_in_progress(ticket, APP, assignee=None, appian_user=None, developers=[], started_at=at)
        await snapshot(w, ledger, ticket=ticket, taken_at=at)
    w.save("iface-a", "2", ADMIN, "2026-11-24T10:30:00+00:00")
    result, _, _ = await attribute(w, ledger, baseline=None, started=None, developers=(UNMAPPED,))
    a = result.by_uuid()["iface-a"]
    assert a.overlap_tickets == ["APP-200"] and a.versions[0].signals == ["overlap"]


async def test_window_only_does_not_force_every_object_to_review(ledger):
    claims = {"iface-c": [{"token": "1", "ticket_id": "APP-77"}]}
    result, _, _ = await attribute(window_only_world(), ledger, developers=(UNMAPPED,), claims=claims)
    clean = [o.name for o in result.objects if o.all_mine and not o.signals]
    flagged = [o.name for o in result.objects if o.signals]
    assert clean == ["S_A"] and set(flagged) == {"S_Old", "S_Svc", "S_C"}


# --------------------------------------------------------------------------- #
# Calls and output
# --------------------------------------------------------------------------- #
async def test_attribution_is_sequential_and_read_only(ledger):
    w = snapshot_world()
    ledger.set_baseline(APP, ENV, BASELINE)
    ledger.record_in_progress("APP-100", APP, assignee=ALICE, appian_user=DEV, developers=[], started_at=T0)
    await snapshot(w, ledger)
    w.save("iface-a", "2", DEV, "2026-11-24T10:30:00+00:00")
    hub = evidence_hub(w)
    await attribute(w, ledger, baseline=None, started=None, hub=hub)
    assert hub.max_in_flight == 1
    assert set(hub.tools()) <= {"listObjects", "listObjectVersions", "getCustomDataType"}


async def test_result_serializes_for_step_data(ledger):
    result, _, _ = await attribute(multi_user_world(), ledger)
    out = result.to_dict()
    assert out["mode"] == MODE_USER_AND_WINDOW
    assert out["window"] == {"start": "2026-11-24T10:00:00+00:00", "start_source": "in_progress_event",
                             "end": "2026-11-24T12:00:00+00:00", "buffer_minutes": 15}
    assert out["developers"] == [{"jira": ALICE, "appian": DEV}]
    assert {o["uuid"] for o in out["objects"]} == {"iface-a", "iface-b", "iface-c", "iface-d", "rule-e"}
