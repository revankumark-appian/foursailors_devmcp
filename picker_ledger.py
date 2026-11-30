"""Durable picker state: a small SQLite ledger (plan v2.1, section 4).

The ledger answers "what has reached the target, and who is working on what".
Phase 2 reads and writes only:

* `app_baseline`: everything saved at or before this time is already on the target
* `shipped`: what reached each environment (read here; written by tests and by
  the later deploy phases)
* `inflight` and `inflight_snapshot`: In Progress events and the per-ticket
  `{uuid: lastModifiedOn}` snapshot taken at that moment

`claims`, `ref_graph`, `deploy_reads` and `cdt_snapshot` are created so the
schema is complete, but nothing reads or writes them yet.

A dry run must never write. `Ledger(path, readonly=True)` opens the file with
SQLite's own `mode=ro`, so a write is impossible rather than merely avoided, and
a missing file reads as an empty ledger instead of being created.

Standard library only. Every operation opens its own short-lived connection, so
a `Ledger` is safe to share between asyncio tasks (the calls are fast and
synchronous, with no await inside).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_VERSION = 3          # 2 (Phase 5b): names and types on shipped and claims, claim timestamps and `carries`
                            # 3: the `runs` table (run reports, and the context of a run waiting for review)

# Columns added after version 1, applied to a ledger created before them.
_ADDED_COLUMNS = (
    ("shipped", "object_name", "TEXT"), ("shipped", "object_type", "TEXT"),
    ("claims", "object_name", "TEXT"), ("claims", "object_type", "TEXT"), ("claims", "claimed_at", "TEXT"),
    ("claims", "shipped_at", "TEXT"), ("claims", "carries", "TEXT"),
)

TABLES = (
    "app_baseline",
    "shipped",
    "claims",
    "inflight",
    "inflight_snapshot",
    "deploy_reads",
    "cdt_snapshot",
    "ref_graph",
    "runs",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    ticket_id     TEXT,
    state         TEXT,
    saved_at      TEXT NOT NULL,
    report_json   TEXT NOT NULL,
    context_json  TEXT
);

CREATE TABLE IF NOT EXISTS app_baseline (
    app_uuid     TEXT NOT NULL,
    env          TEXT NOT NULL,
    baseline_at  TEXT NOT NULL,
    set_by       TEXT,
    set_at       TEXT,
    PRIMARY KEY (app_uuid, env)
);

CREATE TABLE IF NOT EXISTS shipped (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    app_uuid          TEXT NOT NULL,
    env               TEXT NOT NULL,
    object_uuid       TEXT NOT NULL,
    version_token     TEXT,
    version_saved_on  TEXT,
    shipped_at        TEXT NOT NULL,
    ticket_id         TEXT,
    run_id            TEXT,
    evidence          TEXT NOT NULL DEFAULT 'export',
    marked_by         TEXT,
    note              TEXT,
    object_name       TEXT,
    object_type       TEXT
);
CREATE INDEX IF NOT EXISTS idx_shipped_obj ON shipped (app_uuid, env, object_uuid);

CREATE TABLE IF NOT EXISTS claims (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    app_uuid       TEXT NOT NULL,
    object_uuid    TEXT NOT NULL,
    version_token  TEXT,
    ticket_id      TEXT NOT NULL,
    run_id         TEXT,
    state          TEXT NOT NULL DEFAULT 'claimed',
    object_name    TEXT,
    object_type    TEXT,
    claimed_at     TEXT,
    shipped_at     TEXT,
    carries        TEXT
);
CREATE INDEX IF NOT EXISTS idx_claims_obj ON claims (app_uuid, object_uuid);

CREATE TABLE IF NOT EXISTS inflight (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id   TEXT NOT NULL,
    app_uuid    TEXT NOT NULL,
    assignee    TEXT,
    appian_user TEXT,
    developers  TEXT,
    started_at  TEXT,
    ready_at    TEXT,
    status      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inflight_ticket ON inflight (ticket_id, app_uuid);

CREATE TABLE IF NOT EXISTS inflight_snapshot (
    ticket_id         TEXT NOT NULL,
    app_uuid          TEXT NOT NULL,
    taken_at          TEXT NOT NULL,
    object_uuid       TEXT NOT NULL,
    last_modified_on  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snapshot_ticket ON inflight_snapshot (ticket_id, app_uuid, taken_at);

CREATE TABLE IF NOT EXISTS deploy_reads (
    run_id         TEXT NOT NULL,
    phase          TEXT NOT NULL,
    object_uuid    TEXT NOT NULL,
    version_token  TEXT,
    saved_by       TEXT,
    saved_on       TEXT
);

CREATE TABLE IF NOT EXISTS cdt_snapshot (
    app_uuid        TEXT NOT NULL,
    env             TEXT NOT NULL,
    type_reference  TEXT NOT NULL,
    version_id      TEXT,
    fields_json     TEXT,
    PRIMARY KEY (app_uuid, env, type_reference)
);

CREATE TABLE IF NOT EXISTS ref_graph (
    app_uuid        TEXT NOT NULL,
    src_uuid        TEXT NOT NULL,
    dst_uuid        TEXT NOT NULL,
    source          TEXT NOT NULL,
    object_version  TEXT
);
"""


class LedgerReadOnlyError(RuntimeError):
    """A write was attempted on a read-only ledger (a dry run)."""


def to_iso(value: datetime | str | None) -> str | None:
    """Store timestamps as UTC ISO-8601 so they sort and parse the same everywhere."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _token_tuple(token: Any) -> tuple[int, ...] | None:
    try:
        return tuple(int(p) for p in str(token).split("."))
    except ValueError:
        return None


def _token_covered(claim_token: str | None, shipped_token: str | None) -> bool:
    """Is a claimed version part of what shipped (the same or an older one)?"""
    if claim_token is None:
        return True                                     # a draft-only process model has no token: it ships with the object
    a, b = _token_tuple(claim_token), _token_tuple(shipped_token)
    if a is not None and b is not None:
        return a <= b
    return claim_token == shipped_token


def from_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


@dataclass(frozen=True)
class ShippedRow:
    object_uuid: str
    version_token: str | None
    version_saved_on: datetime | None
    shipped_at: datetime
    ticket_id: str | None
    evidence: str
    name: str | None = None
    type: str | None = None


@dataclass(frozen=True)
class ClaimRow:
    object_uuid: str
    token: str | None
    ticket_id: str
    run_id: str | None
    name: str | None
    type: str | None
    state: str
    claimed_at: datetime | None
    carries: list[str]


class ClaimConflictError(RuntimeError):
    """Another ticket holds a claim on a version this ticket tried to claim."""

    def __init__(self, conflicts: list[dict[str, Any]]):
        super().__init__("; ".join(
            f"{c['object_name'] or c['object_uuid']} v{c['token']} is claimed by {c['ticket_id']}" for c in conflicts))
        self.conflicts = conflicts


@dataclass(frozen=True)
class InflightRow:
    id: int
    ticket_id: str
    app_uuid: str
    assignee: str | None
    appian_user: str | None
    developers: list[dict[str, Any]]
    started_at: datetime | None
    ready_at: datetime | None
    status: str


@dataclass(frozen=True)
class Snapshot:
    ticket_id: str
    app_uuid: str
    taken_at: datetime
    objects: dict[str, datetime]


class Ledger:
    def __init__(self, path: str | Path, *, readonly: bool = False):
        self.path = Path(path)
        self.readonly = readonly
        if not readonly:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._conn() as conn:
                # Opening an up-to-date ledger must not write: only create or
                # upgrade the schema when the stored version differs.
                if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                    conn.executescript(_SCHEMA)
                    for table, column, kind in _ADDED_COLUMNS:
                        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
                        if column not in have:
                            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # -- connections -------------------------------------------------------- #
    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection | None]:
        """Yield a connection, or None when a read-only ledger has no file yet."""
        if self.readonly:
            if not self.path.exists():
                yield None
                return
            conn = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        else:
            conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            if not self.readonly:
                conn.commit()
        except BaseException:
            if not self.readonly:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _writable(self) -> None:
        if self.readonly:
            raise LedgerReadOnlyError("the ledger is read-only (dry run); nothing may be written")

    # -- app_baseline ------------------------------------------------------- #
    def get_baseline(self, app_uuid: str, env: str) -> datetime | None:
        with self._conn() as conn:
            if conn is None:
                return None
            row = conn.execute(
                "SELECT baseline_at FROM app_baseline WHERE app_uuid=? AND env=?", (app_uuid, env)
            ).fetchone()
        return from_iso(row["baseline_at"]) if row else None

    def set_baseline(self, app_uuid: str, env: str, baseline_at: datetime | str, *, set_by: str = "manual") -> None:
        self._writable()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO app_baseline (app_uuid, env, baseline_at, set_by, set_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(app_uuid, env) DO UPDATE SET baseline_at=excluded.baseline_at, "
                "set_by=excluded.set_by, set_at=excluded.set_at",
                (app_uuid, env, to_iso(baseline_at), set_by, to_iso(datetime.now(timezone.utc))),
            )

    def seed_baseline_if_absent(self, app_uuid: str, env: str, baseline_at: datetime, *, set_by: str = "config") -> bool:
        """Record the configured baseline once. A baseline already in the ledger wins."""
        self._writable()
        if self.get_baseline(app_uuid, env) is not None:
            return False
        self.set_baseline(app_uuid, env, baseline_at, set_by=set_by)
        return True

    # -- shipped ------------------------------------------------------------ #
    def record_shipped(
        self,
        app_uuid: str,
        env: str,
        object_uuid: str,
        version_token: str | None,
        *,
        shipped_at: datetime,
        version_saved_on: datetime | None = None,
        ticket_id: str | None = None,
        run_id: str | None = None,
        evidence: str = "export",
        marked_by: str | None = None,
        note: str | None = None,
        name: str | None = None,
        type: str | None = None,
    ) -> None:
        self._writable()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO shipped (app_uuid, env, object_uuid, version_token, version_saved_on, shipped_at, "
                "ticket_id, run_id, evidence, marked_by, note, object_name, object_type) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (app_uuid, env, object_uuid, version_token, to_iso(version_saved_on), to_iso(shipped_at),
                 ticket_id, run_id, evidence, marked_by, note, name, type),
            )

    def ship(
        self, app_uuid: str, env: str, rows: list[dict[str, Any]], *, ticket_id: str | None, run_id: str | None,
        shipped_at: datetime, evidence: str = "export", marked_by: str | None = None, note: str | None = None,
    ) -> int:
        """Record what reached `env`, and flip this ticket's claims on those versions to `shipped`, together.

        `rows` are `{"object_uuid", "token", "saved_on", "name", "type"}`. One transaction: all of it or none.
        """
        self._writable()
        stamp = to_iso(shipped_at)
        with self._conn() as conn:
            for r in rows:
                conn.execute(
                    "INSERT INTO shipped (app_uuid, env, object_uuid, version_token, version_saved_on, shipped_at, "
                    "ticket_id, run_id, evidence, marked_by, note, object_name, object_type) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (app_uuid, env, r["object_uuid"], r.get("token"), to_iso(r.get("saved_on")), stamp, ticket_id,
                     run_id, evidence, marked_by, note, r.get("name"), r.get("type")))
                # An export ships an object whole, so every unshipped claim on a version up to the shipped one
                # is shipped too, whoever holds it (a bundled object carries another ticket's work).
                for c in conn.execute(
                    "SELECT id, version_token FROM claims WHERE app_uuid=? AND object_uuid=? AND state='claimed'",
                        (app_uuid, r["object_uuid"])).fetchall():
                    if _token_covered(c["version_token"], r.get("token")):
                        conn.execute("UPDATE claims SET state='shipped', shipped_at=? WHERE id=?", (stamp, c["id"]))
        return len(rows)

    # -- claims (Phase 5b) --------------------------------------------------- #
    @staticmethod
    def _claim(row: sqlite3.Row) -> ClaimRow:
        have = row.keys()
        return ClaimRow(
            object_uuid=row["object_uuid"], token=row["version_token"], ticket_id=row["ticket_id"],
            run_id=row["run_id"], name=row["object_name"] if "object_name" in have else None,
            type=row["object_type"] if "object_type" in have else None, state=row["state"],
            claimed_at=from_iso(row["claimed_at"]) if "claimed_at" in have else None,
            carries=json.loads((row["carries"] if "carries" in have else None) or "[]"))

    def claim_conflicts(self, app_uuid: str, ticket_id: str, pairs: list[tuple[str, str | None]]) -> list[dict[str, Any]]:
        """Claims held by OTHER tickets on any of these `(object, token)` pairs."""
        out: list[dict[str, Any]] = []
        with self._conn() as conn:
            if conn is None:
                return out
            for uuid, token in pairs:
                for r in conn.execute(
                    "SELECT * FROM claims WHERE app_uuid=? AND object_uuid=? AND ticket_id!=? AND state='claimed' "
                    "AND (version_token IS ? OR version_token=?)", (app_uuid, uuid, ticket_id, token, token)):
                    out.append({"object_uuid": uuid, "object_name": r["object_name"], "token": token,
                                "ticket_id": r["ticket_id"]})
        return out

    def write_claims(
        self, app_uuid: str, ticket_id: str, run_id: str | None, rows: list[dict[str, Any]], *,
        claimed_at: datetime, shared: frozenset[str] = frozenset(),
    ) -> int:
        """Claim every `(object, token)` in `rows` for this ticket, in ONE transaction.

        `rows` are `{"object_uuid", "token", "name", "type", "carries"}`. If another ticket holds a claim on
        any of them (and the object is not in `shared`, which is how a `bundle` decision claims what
        is also another ticket's), nothing is written and `ClaimConflictError` is raised. A ticket's own
        earlier unshipped claim on the same version is renewed to this run, not duplicated.
        """
        self._writable()
        stamp = to_iso(claimed_at)
        with self._conn() as conn:
            clashes = []
            for r in rows:
                if r["object_uuid"] in shared:
                    continue
                for other in conn.execute(
                    "SELECT * FROM claims WHERE app_uuid=? AND object_uuid=? AND ticket_id!=? AND state='claimed' "
                    "AND (version_token IS ? OR version_token=?)",
                        (app_uuid, r["object_uuid"], ticket_id, r.get("token"), r.get("token"))):
                    clashes.append({"object_uuid": r["object_uuid"], "object_name": r.get("name"),
                                    "token": r.get("token"), "ticket_id": other["ticket_id"]})
            if clashes:
                raise ClaimConflictError(clashes)
            for r in rows:
                token = r.get("token")
                own = conn.execute(
                    "SELECT id, state FROM claims WHERE app_uuid=? AND object_uuid=? AND ticket_id=? "
                    "AND (version_token IS ? OR version_token=?) ORDER BY id DESC LIMIT 1",
                    (app_uuid, r["object_uuid"], ticket_id, token, token)).fetchone()
                carries = json.dumps(r.get("carries") or [])
                if own is not None and own["state"] == "shipped":
                    continue
                if own is not None:
                    conn.execute(
                        "UPDATE claims SET state='claimed', run_id=?, object_name=?, object_type=?, claimed_at=?, "
                        "carries=? WHERE id=?", (run_id, r.get("name"), r.get("type"), stamp, carries, own["id"]))
                else:
                    conn.execute(
                        "INSERT INTO claims (app_uuid, object_uuid, version_token, ticket_id, run_id, state, "
                        "object_name, object_type, claimed_at, carries) VALUES (?,?,?,?,?,'claimed',?,?,?,?)",
                        (app_uuid, r["object_uuid"], token, ticket_id, run_id, r.get("name"), r.get("type"), stamp,
                         carries))
        return len(rows)

    def claims_of_ticket(self, app_uuid: str, ticket_id: str, states: tuple[str, ...] = ("claimed",)) -> list[ClaimRow]:
        with self._conn() as conn:
            if conn is None:
                return []
            marks = ",".join("?" * len(states))
            rows = conn.execute(
                f"SELECT * FROM claims WHERE app_uuid=? AND ticket_id=? AND state IN ({marks}) ORDER BY id",
                (app_uuid, ticket_id, *states)).fetchall()
        return [self._claim(r) for r in rows]

    def all_claims(self, app_uuid: str, states: tuple[str, ...] = ("claimed",)) -> list[ClaimRow]:
        with self._conn() as conn:
            if conn is None:
                return []
            marks = ",".join("?" * len(states))
            rows = conn.execute(
                f"SELECT * FROM claims WHERE app_uuid=? AND state IN ({marks}) ORDER BY id", (app_uuid, *states)
            ).fetchall()
        return [self._claim(r) for r in rows]

    def release_ticket(self, app_uuid: str | None, ticket_id: str) -> list[ClaimRow]:
        """Release this ticket's unshipped claims (in one application, or all). Shipped claims stay as the record."""
        self._writable()
        with self._conn() as conn:
            where, args = ("ticket_id=? AND state='claimed'", [ticket_id])
            if app_uuid is not None:
                where, args = ("app_uuid=? AND " + where, [app_uuid, *args])
            rows = conn.execute(f"SELECT * FROM claims WHERE {where} ORDER BY id", args).fetchall()
            conn.execute(f"UPDATE claims SET state='released' WHERE {where}", args)
        return [self._claim(r) for r in rows]

    def shipped_for(self, app_uuid: str, env: str) -> dict[str, ShippedRow]:
        """The newest shipped row per object (by shipped_at, then insertion order)."""
        with self._conn() as conn:
            if conn is None:
                return {}
            rows = conn.execute(
                "SELECT * FROM shipped WHERE app_uuid=? AND env=? ORDER BY shipped_at ASC, id ASC",
                (app_uuid, env),
            ).fetchall()
        latest: dict[str, ShippedRow] = {}
        for row in rows:
            latest[row["object_uuid"]] = ShippedRow(
                object_uuid=row["object_uuid"],
                version_token=row["version_token"],
                version_saved_on=from_iso(row["version_saved_on"]),
                shipped_at=from_iso(row["shipped_at"]),
                ticket_id=row["ticket_id"],
                evidence=row["evidence"],
                # a version-1 file opened read-only (a dry run) has not been upgraded yet: no names
                name=row["object_name"] if "object_name" in row.keys() else None,
                type=row["object_type"] if "object_type" in row.keys() else None,
            )
        return latest

    def earliest_shipped_at(self, app_uuid: str, env: str) -> datetime | None:
        with self._conn() as conn:
            if conn is None:
                return None
            row = conn.execute(
                "SELECT MIN(shipped_at) AS m FROM shipped WHERE app_uuid=? AND env=?", (app_uuid, env)
            ).fetchone()
        return from_iso(row["m"]) if row and row["m"] else None

    # -- claims (read only until Phase 5b writes them) ---------------------- #
    def claims_for(self, app_uuid: str) -> dict[str, list[dict[str, Any]]]:
        """Versions another ticket has claimed: `{object_uuid: [{"token", "ticket_id", "state"}]}`.

        Only rows still in force count (`claimed`; a released claim does not). The table
        stays empty until the claim lifecycle exists (Phase 5b), so on a real ledger this
        is `{}`; a missing file reads as empty.
        """
        with self._conn() as conn:
            if conn is None:
                return {}
            rows = conn.execute(
                "SELECT object_uuid, version_token, ticket_id, state FROM claims WHERE app_uuid=? AND state='claimed' "
                "ORDER BY id ASC", (app_uuid,)).fetchall()
        out: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            out.setdefault(row["object_uuid"], []).append(
                {"token": row["version_token"], "ticket_id": row["ticket_id"], "state": row["state"]})
        return out

    # -- inflight ----------------------------------------------------------- #
    @staticmethod
    def _inflight(row: sqlite3.Row) -> InflightRow:
        return InflightRow(
            id=row["id"],
            ticket_id=row["ticket_id"],
            app_uuid=row["app_uuid"],
            assignee=row["assignee"],
            appian_user=row["appian_user"],
            developers=json.loads(row["developers"]) if row["developers"] else [],
            started_at=from_iso(row["started_at"]),
            ready_at=from_iso(row["ready_at"]),
            status=row["status"],
        )

    def record_in_progress(
        self,
        ticket_id: str,
        app_uuid: str,
        *,
        assignee: str | None,
        appian_user: str | None,
        developers: list[dict[str, Any]],
        started_at: datetime,
    ) -> int:
        """Record an In Progress event. An earlier open row for the same ticket is
        kept for audit but marked `superseded` (rework starts a fresh window)."""
        self._writable()
        with self._conn() as conn:
            conn.execute(
                "UPDATE inflight SET status='superseded' WHERE ticket_id=? AND app_uuid=? AND status='in_progress'",
                (ticket_id, app_uuid),
            )
            cur = conn.execute(
                "INSERT INTO inflight (ticket_id, app_uuid, assignee, appian_user, developers, started_at, status) "
                "VALUES (?,?,?,?,?,?, 'in_progress')",
                (ticket_id, app_uuid, assignee, appian_user, json.dumps(developers), to_iso(started_at)),
            )
            return int(cur.lastrowid)

    def current_inflight(self, ticket_id: str, app_uuid: str) -> InflightRow | None:
        """The ticket's latest row that is not superseded."""
        with self._conn() as conn:
            if conn is None:
                return None
            row = conn.execute(
                "SELECT * FROM inflight WHERE ticket_id=? AND app_uuid=? AND status!='superseded' "
                "ORDER BY id DESC LIMIT 1",
                (ticket_id, app_uuid),
            ).fetchone()
        return self._inflight(row) if row else None

    def other_in_progress(self, app_uuid: str, exclude_ticket: str) -> list[InflightRow]:
        """Other tickets that are in progress (started, not yet Ready for Test)."""
        with self._conn() as conn:
            if conn is None:
                return []
            rows = conn.execute(
                "SELECT * FROM inflight WHERE app_uuid=? AND ticket_id!=? AND status='in_progress' ORDER BY id",
                (app_uuid, exclude_ticket),
            ).fetchall()
        return [self._inflight(r) for r in rows]

    def mark_ready(
        self,
        ticket_id: str,
        app_uuid: str,
        *,
        ready_at: datetime,
        assignee: str | None = None,
        appian_user: str | None = None,
        developers: list[dict[str, Any]] | None = None,
    ) -> None:
        """Record that the ticket reached Ready for Test.

        Updates the ticket's open row. With none (the card went straight to
        Ready for Test) it inserts a row with no start time, so the developer's
        next window can still start from this event.
        """
        self._writable()
        current = self.current_inflight(ticket_id, app_uuid)
        with self._conn() as conn:
            if current is not None:
                conn.execute(
                    "UPDATE inflight SET status='ready', ready_at=? WHERE id=?", (to_iso(ready_at), current.id)
                )
            else:
                conn.execute(
                    "INSERT INTO inflight (ticket_id, app_uuid, assignee, appian_user, developers, started_at, "
                    "ready_at, status) VALUES (?,?,?,?,?,NULL,?, 'ready')",
                    (ticket_id, app_uuid, assignee, appian_user, json.dumps(developers or []), to_iso(ready_at)),
                )

    def last_ready_at(
        self, app_uuid: str, appian_user: str, *, exclude_ticket: str, before: datetime
    ) -> datetime | None:
        """When this developer last reached Ready for Test on another ticket."""
        with self._conn() as conn:
            if conn is None:
                return None
            rows = conn.execute(
                "SELECT ready_at FROM inflight WHERE app_uuid=? AND appian_user=? AND ticket_id!=? "
                "AND ready_at IS NOT NULL",
                (app_uuid, appian_user, exclude_ticket),
            ).fetchall()
        times = [from_iso(r["ready_at"]) for r in rows]
        times = [t for t in times if t is not None and t < before]
        return max(times) if times else None

    # -- inflight_snapshot -------------------------------------------------- #
    def save_snapshot(
        self, ticket_id: str, app_uuid: str, taken_at: datetime, objects: dict[str, datetime]
    ) -> int:
        """Store `{uuid: lastModifiedOn}`. Earlier snapshots of the ticket are kept for audit."""
        self._writable()
        stamp = to_iso(taken_at)
        with self._conn() as conn:
            conn.executemany(
                "INSERT INTO inflight_snapshot (ticket_id, app_uuid, taken_at, object_uuid, last_modified_on) "
                "VALUES (?,?,?,?,?)",
                [(ticket_id, app_uuid, stamp, uuid, to_iso(lmo)) for uuid, lmo in objects.items()],
            )
        return len(objects)

    def latest_snapshot(self, ticket_id: str, app_uuid: str) -> Snapshot | None:
        with self._conn() as conn:
            if conn is None:
                return None
            row = conn.execute(
                "SELECT MAX(taken_at) AS t FROM inflight_snapshot WHERE ticket_id=? AND app_uuid=?",
                (ticket_id, app_uuid),
            ).fetchone()
            if not row or not row["t"]:
                return None
            rows = conn.execute(
                "SELECT object_uuid, last_modified_on FROM inflight_snapshot "
                "WHERE ticket_id=? AND app_uuid=? AND taken_at=?",
                (ticket_id, app_uuid, row["t"]),
            ).fetchall()
        return Snapshot(
            ticket_id=ticket_id,
            app_uuid=app_uuid,
            taken_at=from_iso(row["t"]),
            objects={r["object_uuid"]: from_iso(r["last_modified_on"]) for r in rows},
        )

    # -- runs (Part A of Phase 6: a waiting run survives a restart) --------- #
    def save_run(
        self, run_id: str, ticket_id: str | None, state: str | None, report_json: str, context_json: str | None,
        *, saved_at: datetime,
    ) -> None:
        """Keep a run's report, and (only for a run waiting for review) the context needed to continue it."""
        self._writable()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO runs (run_id, ticket_id, state, saved_at, report_json, context_json) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(run_id) DO UPDATE SET ticket_id=excluded.ticket_id, state=excluded.state, "
                "saved_at=excluded.saved_at, report_json=excluded.report_json, context_json=excluded.context_json",
                (run_id, ticket_id, state, to_iso(saved_at), report_json, context_json))

    def load_runs(self, limit: int = 200) -> list[dict[str, Any]]:
        """The newest `limit` runs, oldest first: `{run_id, state, saved_at, report_json, context_json}`."""
        with self._conn() as conn:
            if conn is None:
                return []
            rows = conn.execute(
                "SELECT run_id, ticket_id, state, saved_at, report_json, context_json FROM "
                "(SELECT rowid AS rid, * FROM runs ORDER BY saved_at DESC, rowid DESC LIMIT ?) "
                "ORDER BY saved_at ASC, rid ASC", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # -- diagnostics -------------------------------------------------------- #
    def table_counts(self) -> dict[str, int]:
        with self._conn() as conn:
            if conn is None:
                return {}
            return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}
