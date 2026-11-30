"""Phase 5b: the claims and shipped tables of the ledger (no Appian, no server)."""

from __future__ import annotations

import sqlite3

import pytest

from evidence_support import dt
from picker_ledger import ClaimConflictError, Ledger, LedgerReadOnlyError

APP = "app-1"
U1, U2 = "uuid-1", "uuid-2"
T0 = dt("2026-11-24T10:00:00Z")
T1 = dt("2026-11-24T12:00:00Z")


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "picker.db")


def row(uuid, token, name="Obj", type_="CONSTANT", **kw):
    return {"object_uuid": uuid, "token": token, "name": name, "type": type_, **kw}


def states(ledger, ticket):
    return sorted((c.object_uuid, c.token, c.state) for c in ledger.claims_of_ticket(APP, ticket, ("claimed", "shipped", "released")))


def test_a_version_1_ledger_is_upgraded_and_keeps_its_data(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE shipped (id INTEGER PRIMARY KEY AUTOINCREMENT, app_uuid TEXT NOT NULL, env TEXT NOT NULL,
                object_uuid TEXT NOT NULL, version_token TEXT, version_saved_on TEXT, shipped_at TEXT NOT NULL,
                ticket_id TEXT, run_id TEXT, evidence TEXT NOT NULL DEFAULT 'export', marked_by TEXT, note TEXT);
            CREATE TABLE claims (id INTEGER PRIMARY KEY AUTOINCREMENT, app_uuid TEXT NOT NULL, object_uuid TEXT NOT NULL,
                version_token TEXT, ticket_id TEXT NOT NULL, run_id TEXT, state TEXT NOT NULL DEFAULT 'claimed');
            INSERT INTO shipped (app_uuid, env, object_uuid, version_token, shipped_at, ticket_id)
                VALUES ('app-1', 'target', 'uuid-1', '3', '2026-11-01T00:00:00+00:00', 'APP-0');
            INSERT INTO claims (app_uuid, object_uuid, version_token, ticket_id, run_id) VALUES ('app-1', 'uuid-2', '4', 'APP-0', 'r0');
            PRAGMA user_version = 1;
        """)
    old = Ledger(path, readonly=True)                           # a dry run reads an old file without upgrading it
    assert old.shipped_for(APP, "target")["uuid-1"].name is None
    assert old.claims_of_ticket(APP, "APP-0")[0].token == "4"
    up = Ledger(path)
    assert up.shipped_for(APP, "target")["uuid-1"].version_token == "3"
    assert up.claims_of_ticket(APP, "APP-0")[0].name is None
    up.write_claims(APP, "APP-1", "r1", [row(U1, "1")], claimed_at=T1)
    assert up.claims_of_ticket(APP, "APP-1")[0].name == "Obj"
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3


def test_write_claims_is_one_transaction(ledger):
    with pytest.raises(KeyError):
        ledger.write_claims(APP, "APP-1", "r1", [row(U1, "1"), {"token": "2"}, row(U2, "1")], claimed_at=T1)
    assert ledger.all_claims(APP, ("claimed", "shipped", "released")) == []        # the first row was rolled back


def test_a_claim_held_by_another_ticket_is_a_conflict_and_nothing_is_written(ledger):
    ledger.write_claims(APP, "APP-1", "r1", [row(U1, "1")], claimed_at=T0)
    with pytest.raises(ClaimConflictError) as err:
        ledger.write_claims(APP, "APP-2", "r2", [row(U2, "1"), row(U1, "1", name="One")], claimed_at=T1)
    assert err.value.conflicts[0]["ticket_id"] == "APP-1" and "APP-1" in str(err.value)
    assert ledger.claims_of_ticket(APP, "APP-2") == []
    assert ledger.claim_conflicts(APP, "APP-2", [(U1, "1"), (U1, "2"), (U2, "1")])[0]["ticket_id"] == "APP-1"
    assert len(ledger.claim_conflicts(APP, "APP-2", [(U1, "1"), (U1, "2")])) == 1       # another version is free


def test_a_shared_object_is_claimed_even_when_another_ticket_holds_a_version(ledger):
    ledger.write_claims(APP, "APP-1", "r1", [row(U1, "1")], claimed_at=T0)
    ledger.write_claims(APP, "APP-2", "r2", [row(U1, "1", carries=["APP-1"])], claimed_at=T1, shared=frozenset({U1}))
    assert ledger.claims_of_ticket(APP, "APP-2")[0].carries == ["APP-1"]


def test_a_ticket_renews_its_own_claim_and_never_duplicates_it(ledger):
    ledger.write_claims(APP, "APP-1", "r1", [row(U1, "1"), row(U1, None)], claimed_at=T0)
    ledger.write_claims(APP, "APP-1", "r2", [row(U1, "1"), row(U1, None)], claimed_at=T1)
    claims = ledger.claims_of_ticket(APP, "APP-1")
    assert len(claims) == 2 and {c.run_id for c in claims} == {"r2"}


def test_shipping_flips_the_claims_it_covers_whoever_holds_them(ledger):
    ledger.write_claims(APP, "APP-1", "r1", [row(U1, "1"), row(U1, "2"), row(U1, "5"), row(U2, "1")], claimed_at=T0)
    ledger.write_claims(APP, "APP-2", "r2", [row(U1, "3")], claimed_at=T0)          # held by another ticket
    n = ledger.ship(APP, "target", [{"object_uuid": U1, "token": "3", "saved_on": T0, "name": "Obj", "type": "CONSTANT"}],
                    ticket_id="APP-1", run_id="r1", shipped_at=T1)
    assert n == 1
    assert states(ledger, "APP-1") == [(U1, "1", "shipped"), (U1, "2", "shipped"), (U1, "5", "claimed"), (U2, "1", "claimed")]
    assert states(ledger, "APP-2") == [(U1, "3", "shipped")]
    got = ledger.shipped_for(APP, "target")[U1]
    assert (got.version_token, got.name, got.type, got.ticket_id, got.evidence) == ("3", "Obj", "CONSTANT", "APP-1", "export")


def test_release_frees_only_unshipped_claims_of_that_ticket(ledger):
    ledger.write_claims(APP, "APP-1", "r1", [row(U1, "1"), row(U2, "1")], claimed_at=T0)
    ledger.ship(APP, "target", [{"object_uuid": U1, "token": "1", "saved_on": T0, "name": "Obj", "type": "CONSTANT"}],
                ticket_id="APP-1", run_id="r1", shipped_at=T1)
    released = ledger.release_ticket(APP, "APP-1")
    assert [c.object_uuid for c in released] == [U2]
    assert states(ledger, "APP-1") == [(U1, "1", "shipped"), (U2, "1", "released")]
    assert ledger.claims_for(APP) == {}                                                # released and shipped do not hold
    ledger.write_claims(APP, "APP-2", "r2", [row(U2, "1")], claimed_at=T1)             # now free for another ticket
    assert ledger.release_ticket(None, "APP-9") == []


def test_release_without_an_application_covers_every_application(ledger):
    ledger.write_claims(APP, "APP-1", "r1", [row(U1, "1")], claimed_at=T0)
    ledger.write_claims("app-2", "APP-1", "r1", [row(U1, "1")], claimed_at=T0)
    assert len(ledger.release_ticket(None, "APP-1")) == 2


def test_claims_for_lists_only_claims_in_force(ledger):
    ledger.write_claims(APP, "APP-1", "r1", [row(U1, "1"), row(U2, "1")], claimed_at=T0)
    ledger.release_ticket(APP, "APP-1")
    ledger.write_claims(APP, "APP-3", "r3", [row(U1, "2")], claimed_at=T0)
    assert ledger.claims_for(APP) == {U1: [{"token": "2", "ticket_id": "APP-3", "state": "claimed"}]}


def test_a_read_only_ledger_refuses_every_write(ledger, tmp_path):
    ledger.write_claims(APP, "APP-1", "r1", [row(U1, "1")], claimed_at=T0)
    ro = Ledger(tmp_path / "picker.db", readonly=True)
    with pytest.raises(LedgerReadOnlyError):
        ro.write_claims(APP, "APP-2", "r2", [row(U2, "1")], claimed_at=T1)
    with pytest.raises(LedgerReadOnlyError):
        ro.ship(APP, "target", [], ticket_id=None, run_id=None, shipped_at=T1)
    with pytest.raises(LedgerReadOnlyError):
        ro.release_ticket(APP, "APP-1")
    assert [c.object_uuid for c in ro.all_claims(APP)] == [U1]                          # reading is fine


def test_a_missing_read_only_ledger_reads_as_empty(tmp_path):
    ro = Ledger(tmp_path / "none.db", readonly=True)
    assert ro.all_claims(APP) == [] and ro.claims_of_ticket(APP, "APP-1") == [] and ro.claims_for(APP) == {}
    assert ro.claim_conflicts(APP, "APP-1", [(U1, "1")]) == [] and not (tmp_path / "none.db").exists()
