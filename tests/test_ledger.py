"""The SQLite ledger: schema, baseline, shipped, In Progress rows and snapshots,
and the guarantee that a read-only ledger (a dry run) cannot write."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from evidence_support import APP, ENV, dt
from picker_ledger import TABLES, Ledger, LedgerReadOnlyError

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "state" / "picker.db")


def test_all_tables_from_the_plan_are_created(ledger):
    with sqlite3.connect(ledger.path) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert set(TABLES) <= names
    # The five from the plan's table, plus the three v2.1 added.
    assert {"app_baseline", "shipped", "claims", "inflight", "ref_graph",
            "inflight_snapshot", "deploy_reads", "cdt_snapshot"} <= names


def test_state_folder_is_git_ignored():
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "state/" in [line.strip() for line in lines]


def test_default_path_is_state_picker_db_next_to_the_server():
    # A fresh interpreter, so this reads the real default rather than a test override.
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "PICKER_DB_PATH"}
    env["MCP_AUTOSTART"] = "false"
    out = subprocess.run(
        [sys.executable, "-c", "import appian_webhook_server as a; print(a.PICKER_DB_PATH)"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert Path(out.stdout.strip().splitlines()[-1]) == ROOT / "state" / "picker.db", out.stderr[-500:]


# -- baseline ---------------------------------------------------------------- #
def test_baseline_roundtrip_and_override(ledger):
    assert ledger.get_baseline(APP, ENV) is None
    ledger.set_baseline(APP, ENV, dt("2026-11-12T00:00:00Z"), set_by="test")
    assert ledger.get_baseline(APP, ENV) == dt("2026-11-12T00:00:00Z")
    ledger.set_baseline(APP, ENV, dt("2026-11-20T08:30:00+00:00"))
    assert ledger.get_baseline(APP, ENV) == dt("2026-11-20T08:30:00Z")
    assert ledger.get_baseline(APP, "other-env") is None


def test_seed_baseline_never_overrides_an_existing_one(ledger):
    assert ledger.seed_baseline_if_absent(APP, ENV, dt("2026-11-12T00:00:00Z")) is True
    assert ledger.seed_baseline_if_absent(APP, ENV, dt("2026-11-30T00:00:00Z")) is False
    assert ledger.get_baseline(APP, ENV) == dt("2026-11-12T00:00:00Z")


# -- shipped ------------------------------------------------------------------ #
def test_shipped_returns_the_newest_row_per_object(ledger):
    ledger.record_shipped(APP, ENV, "obj-1", "3", shipped_at=dt("2026-11-10T00:00:00Z"))
    ledger.record_shipped(APP, ENV, "obj-1", "5", shipped_at=dt("2026-11-15T00:00:00Z"),
                          version_saved_on=dt("2026-11-14T09:00:00Z"), ticket_id="APP-1")
    ledger.record_shipped(APP, ENV, "obj-2", "1", shipped_at=dt("2026-11-12T00:00:00Z"), evidence="manual",
                          marked_by="niranjan", note="deployed by hand")
    rows = ledger.shipped_for(APP, ENV)
    assert rows["obj-1"].version_token == "5" and rows["obj-1"].version_saved_on == dt("2026-11-14T09:00:00Z")
    assert rows["obj-2"].evidence == "manual"
    assert ledger.earliest_shipped_at(APP, ENV) == dt("2026-11-10T00:00:00Z")
    assert ledger.shipped_for(APP, "other-env") == {}


# -- inflight ----------------------------------------------------------------- #
def test_in_progress_supersedes_an_open_row_for_rework(ledger):
    first = ledger.record_in_progress("APP-1", APP, assignee="alice@jira", appian_user="dev.alice",
                                      developers=[], started_at=dt("2026-11-24T09:00:00Z"))
    second = ledger.record_in_progress("APP-1", APP, assignee="alice@jira", appian_user="dev.alice",
                                       developers=[], started_at=dt("2026-11-25T09:00:00Z"))
    assert second > first
    current = ledger.current_inflight("APP-1", APP)
    assert current.id == second and current.started_at == dt("2026-11-25T09:00:00Z")
    with sqlite3.connect(ledger.path) as conn:
        statuses = [r[0] for r in conn.execute("SELECT status FROM inflight ORDER BY id")]
    assert statuses == ["superseded", "in_progress"]


def test_other_in_progress_excludes_this_ticket_and_finished_ones(ledger):
    for ticket in ("APP-1", "APP-2", "APP-3"):
        ledger.record_in_progress(ticket, APP, assignee=None, appian_user=None, developers=[],
                                  started_at=dt("2026-11-24T09:00:00Z"))
    ledger.mark_ready("APP-3", APP, ready_at=dt("2026-11-24T15:00:00Z"))
    assert [r.ticket_id for r in ledger.other_in_progress(APP, "APP-1")] == ["APP-2"]


def test_mark_ready_updates_the_open_row_or_inserts_one(ledger):
    ledger.record_in_progress("APP-1", APP, assignee=None, appian_user="dev.alice", developers=[],
                              started_at=dt("2026-11-24T09:00:00Z"))
    ledger.mark_ready("APP-1", APP, ready_at=dt("2026-11-24T16:00:00Z"))
    row = ledger.current_inflight("APP-1", APP)
    assert row.status == "ready" and row.ready_at == dt("2026-11-24T16:00:00Z")

    # Straight to Ready for Test, no In Progress event: a row without a start time.
    ledger.mark_ready("APP-9", APP, ready_at=dt("2026-11-24T17:00:00Z"), appian_user="dev.bob",
                      developers=[{"jira": "bob@jira", "appian": "dev.bob"}])
    row = ledger.current_inflight("APP-9", APP)
    assert row.status == "ready" and row.started_at is None and row.appian_user == "dev.bob"


def test_last_ready_at_is_the_developers_previous_event_on_another_ticket(ledger):
    for ticket, user, at in (("APP-1", "dev.alice", "2026-11-20T12:00:00Z"),
                             ("APP-2", "dev.alice", "2026-11-22T12:00:00Z"),
                             ("APP-3", "dev.bob", "2026-11-23T12:00:00Z"),
                             ("APP-4", "dev.alice", "2026-11-26T12:00:00Z")):
        ledger.mark_ready(ticket, APP, ready_at=dt(at), appian_user=user)
    got = ledger.last_ready_at(APP, "dev.alice", exclude_ticket="APP-5", before=dt("2026-11-25T00:00:00Z"))
    assert got == dt("2026-11-22T12:00:00Z")
    # The ticket's own earlier event does not count as "previous".
    assert ledger.last_ready_at(APP, "dev.alice", exclude_ticket="APP-2", before=dt("2026-11-25T00:00:00Z")) \
        == dt("2026-11-20T12:00:00Z")
    assert ledger.last_ready_at(APP, "dev.nobody", exclude_ticket="APP-5", before=dt("2026-11-25T00:00:00Z")) is None


# -- snapshots ---------------------------------------------------------------- #
def test_latest_snapshot_is_the_newest_and_older_ones_are_kept(ledger):
    ledger.save_snapshot("APP-1", APP, dt("2026-11-24T09:00:00Z"), {"a": dt("2026-11-01T00:00:00Z")})
    ledger.save_snapshot("APP-1", APP, dt("2026-11-25T09:00:00Z"),
                         {"a": dt("2026-11-02T00:00:00Z"), "b": dt("2026-11-03T00:00:00.500Z")})
    snap = ledger.latest_snapshot("APP-1", APP)
    assert snap.taken_at == dt("2026-11-25T09:00:00Z")
    assert snap.objects == {"a": dt("2026-11-02T00:00:00Z"), "b": dt("2026-11-03T00:00:00.500Z")}
    assert ledger.table_counts()["inflight_snapshot"] == 3
    assert ledger.latest_snapshot("APP-2", APP) is None


def test_phase_two_never_touches_the_other_tables(ledger):
    ledger.set_baseline(APP, ENV, dt("2026-11-12T00:00:00Z"))
    ledger.record_in_progress("APP-1", APP, assignee=None, appian_user=None, developers=[],
                              started_at=dt("2026-11-24T09:00:00Z"))
    ledger.save_snapshot("APP-1", APP, dt("2026-11-24T09:00:00Z"), {"a": dt("2026-11-01T00:00:00Z")})
    counts = ledger.table_counts()
    assert counts["claims"] == counts["ref_graph"] == counts["deploy_reads"] == counts["cdt_snapshot"] == 0


# -- read-only ---------------------------------------------------------------- #
def test_read_only_ledger_refuses_every_write(ledger):
    ledger.set_baseline(APP, ENV, dt("2026-11-12T00:00:00Z"))
    ro = Ledger(ledger.path, readonly=True)
    assert ro.get_baseline(APP, ENV) == dt("2026-11-12T00:00:00Z")
    writes = [
        lambda: ro.set_baseline(APP, ENV, dt("2026-11-13T00:00:00Z")),
        lambda: ro.seed_baseline_if_absent(APP, ENV, dt("2026-11-13T00:00:00Z")),
        lambda: ro.record_shipped(APP, ENV, "o", "1", shipped_at=dt("2026-11-13T00:00:00Z")),
        lambda: ro.record_in_progress("APP-1", APP, assignee=None, appian_user=None, developers=[],
                                      started_at=dt("2026-11-13T00:00:00Z")),
        lambda: ro.mark_ready("APP-1", APP, ready_at=dt("2026-11-13T00:00:00Z")),
        lambda: ro.save_snapshot("APP-1", APP, dt("2026-11-13T00:00:00Z"), {"a": dt("2026-11-01T00:00:00Z")}),
    ]
    for write in writes:
        with pytest.raises(LedgerReadOnlyError):
            write()
    assert ledger.get_baseline(APP, ENV) == dt("2026-11-12T00:00:00Z")


def test_read_only_connection_cannot_write_even_through_sqlite(ledger):
    ro = Ledger(ledger.path, readonly=True)
    with ro._conn() as conn:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO app_baseline (app_uuid, env, baseline_at) VALUES ('x','y','z')")


def test_read_only_ledger_with_no_file_reads_empty_and_creates_nothing(tmp_path):
    path = tmp_path / "state" / "picker.db"
    ro = Ledger(path, readonly=True)
    assert ro.get_baseline(APP, ENV) is None
    assert ro.shipped_for(APP, ENV) == {} and ro.earliest_shipped_at(APP, ENV) is None
    assert ro.current_inflight("APP-1", APP) is None and ro.other_in_progress(APP, "APP-1") == []
    assert ro.latest_snapshot("APP-1", APP) is None and ro.table_counts() == {}
    assert not path.exists() and not path.parent.exists()
