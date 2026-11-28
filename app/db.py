"""SQLite persistence and settlement invariants.

Design notes
------------
* All mutable state lives in SQLite (WAL mode) with one short-lived connection
  per operation, so state survives restarts and concurrent HTTP requests are
  serialized by the database itself.
* Report ingestion, settlement snapshots, and publication use
  ``BEGIN IMMEDIATE`` transactions.  The expensive weighted merge runs *outside*
  any transaction, which is what keeps the service accepting reports while a
  settlement is being computed.
* The settlement snapshot is taken when the settlement starts.  Publication
  re-reads the round inside its write transaction and folds any report that was
  accepted during the computation into the aggregate incrementally (the merge
  is an additive, sample-weighted sum, so this is mathematically identical to
  recomputing everything).  Reports that race publication are ordered by the
  database: they either commit before the publication transaction and are
  included, or wait and are rejected because the round is closed.
* Model publication and opening the next round happen in that same transaction.
* A failed settlement only flips its own row to ``failed``; the current model
  and every stored report are untouched, so retrying is always possible.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from .config import Settings
from .errors import AppError

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
    round_no            INTEGER PRIMARY KEY,
    status              TEXT    NOT NULL CHECK (status IN ('collecting', 'published')),
    base_model_version  INTEGER NOT NULL,
    opened_at           REAL    NOT NULL,
    published_at        REAL,
    published_version   INTEGER
);

CREATE TABLE IF NOT EXISTS models (
    version      INTEGER PRIMARY KEY AUTOINCREMENT,
    weights_json TEXT    NOT NULL,
    sample_count INTEGER NOT NULL,
    source_round INTEGER,
    created_at   REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS reports (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id       TEXT    NOT NULL,
    round_no         INTEGER NOT NULL,
    body_fingerprint TEXT    NOT NULL,
    sample_count     INTEGER NOT NULL,
    delta_json       TEXT    NOT NULL,
    received_at      REAL    NOT NULL,
    UNIQUE (station_id, round_no)
);

CREATE TABLE IF NOT EXISTS settlements (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    round_no          INTEGER NOT NULL,
    status            TEXT    NOT NULL CHECK (status IN ('running', 'failed', 'succeeded')),
    requested_at      REAL    NOT NULL,
    finished_at       REAL,
    published_version INTEGER,
    error             TEXT,
    included_stations INTEGER,
    included_samples  INTEGER
);

CREATE TABLE IF NOT EXISTS claims (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    round_no      INTEGER NOT NULL,
    station_id    TEXT    NOT NULL,
    attempt       INTEGER NOT NULL,
    claimed_at    REAL    NOT NULL,
    model_version INTEGER NOT NULL,
    base_weights_json TEXT NOT NULL
);

-- A round may run a *quota*: the duty officer reserves a fixed number of
-- training slots with a priority cutoff.  Rows are inserted once and never
-- modified; the per-station state lives in ``quota_members``.
CREATE TABLE IF NOT EXISTS quota_configs (
    round_no         INTEGER PRIMARY KEY,
    slot_count       INTEGER NOT NULL CHECK (slot_count >= 1),
    cutoff_at        REAL    NOT NULL,
    configured_at    REAL    NOT NULL,
    FOREIGN KEY (round_no) REFERENCES rounds (round_no)
);

-- One row per station on a quota round's roster.  First-batch stations get a
-- ``reserved`` row at configuration time; claiming moves it to ``held`` and an
-- accepted report to ``confirmed``.  Wait-listed stations stay ``waitlisted``
-- until a claim fills a slot that a no-show first-batch station forfeited.
CREATE TABLE IF NOT EXISTS quota_members (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    round_no        INTEGER NOT NULL,
    station_id      TEXT    NOT NULL,
    cohort          TEXT    NOT NULL CHECK (cohort IN ('first_batch', 'waitlist')),
    slot_no         INTEGER,
    status          TEXT    NOT NULL CHECK (
                        status IN ('reserved', 'held', 'confirmed', 'forfeited', 'waitlisted')
                    ),
    last_round_no   INTEGER,
    roster_rank     INTEGER NOT NULL,
    claimed_at      REAL,
    UNIQUE (round_no, station_id)
);

CREATE INDEX IF NOT EXISTS idx_quota_members_round ON quota_members (round_no);
"""


@dataclass(frozen=True)
class Model:
    version: int
    weights: tuple[float, ...]
    sample_count: int
    source_round: int | None
    created_at: float


@dataclass(frozen=True)
class Round:
    round_no: int
    status: str
    base_model_version: int
    opened_at: float
    published_at: float | None
    published_version: int | None
    reports_received: int = 0


@dataclass(frozen=True)
class Report:
    id: int
    station_id: str
    round_no: int
    body_fingerprint: str
    sample_count: int
    delta: tuple[float, ...]
    received_at: float


@dataclass(frozen=True)
class Settlement:
    id: int
    round_no: int
    status: str
    requested_at: float
    finished_at: float | None
    published_version: int | None
    error: str | None
    included_stations: int | None
    included_samples: int | None


@dataclass(frozen=True)
class QuotaConfig:
    round_no: int
    slot_count: int
    cutoff_at: float
    configured_at: float


@dataclass(frozen=True)
class QuotaMember:
    id: int
    round_no: int
    station_id: str
    cohort: str
    slot_no: int | None
    status: str
    last_round_no: int | None
    roster_rank: int
    claimed_at: float | None


class Database:
    """Thin SQLite wrapper around the settlement state machine."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._init_lock = threading.Lock()
        self._initialized = False

    # -- connection helpers -------------------------------------------------
    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def initialize(self, settings: Settings) -> None:
        with self._init_lock:
            if self._initialized:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = self.connect()
            try:
                conn.executescript(SCHEMA)
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT COUNT(*) AS n FROM models").fetchone()["n"] == 0:
                    conn.execute(
                        "INSERT INTO models (weights_json, sample_count, source_round, created_at)"
                        " VALUES (?, 0, NULL, ?)",
                        (json.dumps(list(settings.initial_weights)), time.time()),
                    )
                if conn.execute("SELECT COUNT(*) AS n FROM rounds").fetchone()["n"] == 0:
                    version = conn.execute("SELECT MAX(version) AS v FROM models").fetchone()["v"]
                    conn.execute(
                        "INSERT INTO rounds (round_no, status, base_model_version, opened_at)"
                        " VALUES (1, 'collecting', ?, ?)",
                        (version, time.time()),
                    )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
            self._initialized = True

    # -- reads --------------------------------------------------------------
    def current_model(self) -> Model:
        conn = self.connect()
        try:
            row = conn.execute("SELECT * FROM models ORDER BY version DESC LIMIT 1").fetchone()
        finally:
            conn.close()
        return _model(row)

    def model(self, version: int) -> Model | None:
        conn = self.connect()
        try:
            row = conn.execute("SELECT * FROM models WHERE version = ?", (version,)).fetchone()
        finally:
            conn.close()
        return _model(row) if row else None

    def models(self) -> list[Model]:
        conn = self.connect()
        try:
            rows = conn.execute("SELECT * FROM models ORDER BY version").fetchall()
        finally:
            conn.close()
        return [_model(row) for row in rows]

    def current_round(self) -> Round:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT r.*, (SELECT COUNT(*) FROM reports p WHERE p.round_no = r.round_no)"
                " AS reports_received FROM rounds r ORDER BY r.round_no DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        return _round(row)

    def round(self, round_no: int) -> Round | None:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT r.*, (SELECT COUNT(*) FROM reports p WHERE p.round_no = r.round_no)"
                " AS reports_received FROM rounds r WHERE r.round_no = ?",
                (round_no,),
            ).fetchone()
        finally:
            conn.close()
        return _round(row) if row else None

    def rounds(self) -> list[Round]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT r.*, (SELECT COUNT(*) FROM reports p WHERE p.round_no = r.round_no)"
                " AS reports_received FROM rounds r ORDER BY r.round_no"
            ).fetchall()
        finally:
            conn.close()
        return [_round(row) for row in rows]

    def report_by_id(self, round_no: int, report_id: int) -> Report | None:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM reports WHERE round_no = ? AND id = ?", (round_no, report_id)
            ).fetchone()
        finally:
            conn.close()
        return _report(row) if row else None

    def reports(self, round_no: int) -> list[Report]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM reports WHERE round_no = ? ORDER BY id", (round_no,)
            ).fetchall()
        finally:
            conn.close()
        return [_report(row) for row in rows]

    def settlement(self, settlement_id: int) -> Settlement | None:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM settlements WHERE id = ?", (settlement_id,)
            ).fetchone()
        finally:
            conn.close()
        return _settlement(row) if row else None

    def settlements(self, round_no: int) -> list[Settlement]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM settlements WHERE round_no = ? ORDER BY id", (round_no,)
            ).fetchall()
        finally:
            conn.close()
        return [_settlement(row) for row in rows]

    # -- claims -------------------------------------------------------------
    def claim(self, station_id: str, round_no: int | None) -> dict:
        """Return the base weights of a round and record the claim.

        On a quota round the claim doubles as slot reservation.  All writers
        take ``BEGIN IMMEDIATE``, so concurrent claims are serialized by the
        database and a free slot can never be handed out twice.
        """
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if round_no is None:
                rnd = conn.execute(
                    "SELECT * FROM rounds ORDER BY round_no DESC LIMIT 1"
                ).fetchone()
            else:
                rnd = conn.execute(
                    "SELECT * FROM rounds WHERE round_no = ?", (round_no,)
                ).fetchone()
            if rnd is None:
                raise AppError(404, "unknown_round", f"Round {round_no} does not exist.")
            now = time.time()
            quota = self._claim_quota_slot(conn, int(rnd["round_no"]), station_id, now)
            model_row = conn.execute(
                "SELECT * FROM models WHERE version = ?", (rnd["base_model_version"],)
            ).fetchone()
            previous = conn.execute(
                "SELECT COUNT(*) AS n FROM claims WHERE round_no = ? AND station_id = ?",
                (rnd["round_no"], station_id),
            ).fetchone()["n"]
            conn.execute(
                "INSERT INTO claims (round_no, station_id, attempt, claimed_at,"
                " model_version, base_weights_json) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    rnd["round_no"],
                    station_id,
                    int(previous) + 1,
                    now,
                    model_row["version"],
                    model_row["weights_json"],
                ),
            )
            conn.execute("COMMIT")
            return {
                "round_no": int(rnd["round_no"]),
                "station_id": station_id,
                "base_model_version": int(model_row["version"]),
                "base_weights": [float(v) for v in json.loads(model_row["weights_json"])],
                "accepting_reports": rnd["status"] == "collecting",
                "claim_count": int(previous) + 1,
                "claimed_at": now,
                "quota": quota,
            }
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _claim_quota_slot(
        self, conn: sqlite3.Connection, round_no: int, station_id: str, now: float
    ) -> dict | None:
        """Enforce the quota roster inside an already-open write transaction."""
        config = conn.execute(
            "SELECT * FROM quota_configs WHERE round_no = ?", (round_no,)
        ).fetchone()
        if config is None:
            # Rounds without a quota keep the original first-come behaviour.
            return None
        member = conn.execute(
            "SELECT * FROM quota_members WHERE round_no = ? AND station_id = ?",
            (round_no, station_id),
        ).fetchone()
        if member is None:
            raise AppError(
                403,
                "not_on_roster",
                "This station is not on the training roster for this quota round.",
                context={"round": round_no, "station_id": station_id},
            )
        cutoff = float(config["cutoff_at"])
        if now >= cutoff:
            self._forfeit_noshow_slots(conn, round_no)
            member = conn.execute(
                "SELECT * FROM quota_members WHERE id = ?", (member["id"],)
            ).fetchone()
        phase = "priority" if now < cutoff else "waitlist"
        if member["cohort"] == "first_batch":
            if member["status"] == "forfeited":
                raise AppError(
                    403,
                    "quota_cutoff_passed",
                    "The priority cutoff passed without an accepted report; this slot was"
                    " forfeited and the station can no longer claim or report this round.",
                    context={
                        "round": round_no,
                        "station_id": station_id,
                        "cutoff_at": cutoff,
                    },
                )
            if member["status"] == "reserved":
                # First claim turns the roster reservation into an active hold.
                conn.execute(
                    "UPDATE quota_members SET status = 'held', claimed_at = ? WHERE id = ?",
                    (now, member["id"]),
                )
                member = conn.execute(
                    "SELECT * FROM quota_members WHERE id = ?", (member["id"],)
                ).fetchone()
            # ``held`` (claimed, not yet reported) and ``confirmed`` keep their slot;
            # re-claiming simply reuses the original reservation.
            return {
                "slot_no": int(member["slot_no"]),
                "cohort": "first_batch",
                "phase": phase,
                "status": member["status"],
            }
        # Wait-listed station.
        if now < cutoff:
            raise AppError(
                409,
                "quota_priority_phase",
                "Only first-batch stations may claim before the priority cutoff.",
                context={
                    "round": round_no,
                    "station_id": station_id,
                    "cutoff_at": cutoff,
                },
            )
        if member["status"] == "waitlisted":
            slot_no = self._take_free_slot(conn, round_no, int(config["slot_count"]))
            if slot_no is None:
                raise AppError(
                    409,
                    "no_quota_slot",
                    "Every quota slot is already taken; no vacancy is available to fill.",
                    context={"round": round_no, "slot_count": int(config["slot_count"])},
                )
            conn.execute(
                "UPDATE quota_members SET status = 'held', slot_no = ?, claimed_at = ?"
                " WHERE id = ?",
                (slot_no, now, member["id"]),
            )
            return {
                "slot_no": slot_no,
                "cohort": "waitlist",
                "phase": "waitlist",
                "status": "held",
            }
        # A re-claim by a wait-listed station that already holds a slot reuses it.
        return {
            "slot_no": int(member["slot_no"]),
            "cohort": "waitlist",
            "phase": "waitlist",
            "status": member["status"],
        }

    def _take_free_slot(
        self, conn: sqlite3.Connection, round_no: int, slot_count: int
    ) -> int | None:
        """Return the lowest still-free slot number, or ``None`` when full."""
        used = {
            int(row["slot_no"])
            for row in conn.execute(
                "SELECT slot_no FROM quota_members WHERE round_no = ? AND slot_no IS NOT NULL",
                (round_no,),
            ).fetchall()
        }
        for slot_no in range(1, slot_count + 1):
            if slot_no not in used:
                return slot_no
        return None

    def _forfeit_noshow_slots(self, conn: sqlite3.Connection, round_no: int) -> None:
        """Release first-batch slots that never produced an accepted report.

        Both ``reserved`` (never claimed) and ``held`` (claimed, no report yet)
        first-batch stations lose their slots once the cutoff has passed.
        """
        conn.execute(
            "UPDATE quota_members SET status = 'forfeited', slot_no = NULL"
            " WHERE round_no = ? AND cohort = 'first_batch'"
            " AND status IN ('reserved', 'held')"
            " AND NOT EXISTS ("
            "     SELECT 1 FROM reports p"
            "     WHERE p.round_no = quota_members.round_no"
            "     AND p.station_id = quota_members.station_id"
            " )",
            (round_no,),
        )

    def _report_quota_gate(
        self,
        conn: sqlite3.Connection,
        round_no: int,
        station_id: str,
        now: float,
    ) -> sqlite3.Row | None:
        """Decide whether a new report on a quota round may be accepted."""
        config = conn.execute(
            "SELECT * FROM quota_configs WHERE round_no = ?", (round_no,)
        ).fetchone()
        if config is None:
            return None
        member = conn.execute(
            "SELECT * FROM quota_members WHERE round_no = ? AND station_id = ?",
            (round_no, station_id),
        ).fetchone()
        if member is None:
            raise AppError(
                403,
                "not_on_roster",
                "This station is not on the training roster for this quota round.",
                context={"round": round_no, "station_id": station_id},
            )
        if now >= float(config["cutoff_at"]):
            self._forfeit_noshow_slots(conn, round_no)
            member = conn.execute(
                "SELECT * FROM quota_members WHERE id = ?", (member["id"],)
            ).fetchone()
        if member["status"] in ("reserved", "waitlisted", "forfeited") or member["slot_no"] is None:
            reason = (
                "quota_cutoff_passed"
                if member["status"] == "forfeited"
                else "no_quota_slot"
            )
            raise AppError(
                409 if reason == "no_quota_slot" else 403,
                reason,
                (
                    "The priority cutoff passed without an accepted report; this station"
                    " can no longer report this round."
                    if reason == "quota_cutoff_passed"
                    else "This station does not hold a claimed quota slot; claim weights before reporting."
                ),
                context={
                    "round": round_no,
                    "station_id": station_id,
                    "status": member["status"],
                    "cutoff_at": float(config["cutoff_at"]),
                },
            )
        return member

    # -- quota configuration ------------------------------------------------
    def configure_quota(
        self,
        *,
        round_no: int,
        slot_count: int,
        cutoff_at: float,
        roster: Sequence[str],
        min_stations: int,
    ) -> tuple[QuotaConfig, list[QuotaMember]]:
        """Freeze a quota plan for a round before its first claim/report.

        The first batch is selected by each station's most recent round that
        fed a published model: never-counted stations first, then oldest round,
        then station id.  The whole plan lands in one write transaction.
        """
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rnd = conn.execute(
                "SELECT * FROM rounds WHERE round_no = ?", (round_no,)
            ).fetchone()
            if rnd is None:
                raise AppError(404, "unknown_round", f"Round {round_no} does not exist.")
            if rnd["status"] != "collecting":
                raise AppError(
                    409,
                    "round_already_published",
                    f"Round {round_no} is already closed; a quota cannot be configured.",
                    context={"round": round_no},
                )
            existing = conn.execute(
                "SELECT 1 FROM quota_configs WHERE round_no = ?", (round_no,)
            ).fetchone()
            if existing is not None:
                raise AppError(
                    409,
                    "quota_already_configured",
                    "A quota may be configured at most once per round.",
                    context={"round": round_no},
                )
            if (
                conn.execute(
                    "SELECT COUNT(*) AS n FROM claims WHERE round_no = ?", (round_no,)
                ).fetchone()["n"]
                > 0
                or conn.execute(
                    "SELECT COUNT(*) AS n FROM reports WHERE round_no = ?", (round_no,)
                ).fetchone()["n"]
                > 0
            ):
                raise AppError(
                    409,
                    "round_already_active",
                    "The quota must be configured before the round's first weight claim or report.",
                    context={"round": round_no},
                )
            if slot_count < min_stations:
                raise AppError(
                    422,
                    "invalid_quota",
                    "The slot count must be at least the settlement threshold.",
                    context={"slot_count": slot_count, "required_min_stations": min_stations},
                )
            if len(roster) < slot_count:
                raise AppError(
                    422,
                    "invalid_quota",
                    "The roster must contain at least as many stations as there are slots.",
                    context={"roster_size": len(roster), "slot_count": slot_count},
                )
            if cutoff_at <= time.time():
                raise AppError(
                    422,
                    "invalid_quota",
                    "The priority cutoff must lie in the future.",
                    context={"cutoff_at": cutoff_at},
                )
            history = self._station_history(conn)
            never_counted = sorted(station for station in roster if station not in history)
            counted = sorted(
                (station for station in roster if station in history),
                key=lambda station: (history[station], station),
            )
            ordered = never_counted + counted
            first_batch_stations = set(ordered[:slot_count])
            now = time.time()
            conn.execute(
                "INSERT INTO quota_configs (round_no, slot_count, cutoff_at, configured_at)"
                " VALUES (?, ?, ?, ?)",
                (round_no, slot_count, cutoff_at, now),
            )
            members: list[QuotaMember] = []
            for rank, station in enumerate(ordered):
                in_first_batch = station in first_batch_stations
                conn.execute(
                    "INSERT INTO quota_members (round_no, station_id, cohort, slot_no,"
                    " status, last_round_no, roster_rank, claimed_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                    (
                        round_no,
                        station,
                        "first_batch" if in_first_batch else "waitlist",
                        rank + 1 if in_first_batch else None,
                        "reserved" if in_first_batch else "waitlisted",
                        history.get(station),
                        rank,
                    ),
                )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        return self.quota_config(round_no)

    def _station_history(self, conn: sqlite3.Connection) -> dict[str, int]:
        """Most recent round whose report fed a published model, per station."""
        rows = conn.execute(
            "SELECT p.station_id AS station_id, MAX(p.round_no) AS last_round"
            " FROM reports p JOIN rounds r ON r.round_no = p.round_no"
            " WHERE r.status = 'published'"
            " GROUP BY p.station_id"
        ).fetchall()
        return {row["station_id"]: int(row["last_round"]) for row in rows}

    def apply_cutoff_forfeitures(self, round_no: int) -> None:
        """Apply cutoff forfeitures from a read path so views never look stale."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            config = conn.execute(
                "SELECT cutoff_at FROM quota_configs WHERE round_no = ?", (round_no,)
            ).fetchone()
            if config is not None and time.time() >= float(config["cutoff_at"]):
                self._forfeit_noshow_slots(conn, round_no)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def quota_config(self, round_no: int) -> tuple[QuotaConfig, list[QuotaMember]]:
        conn = self.connect()
        try:
            config_row = conn.execute(
                "SELECT * FROM quota_configs WHERE round_no = ?", (round_no,)
            ).fetchone()
            if config_row is None:
                raise AppError(
                    404,
                    "quota_not_configured",
                    f"Round {round_no} has no quota configured.",
                    context={"round": round_no},
                )
            member_rows = conn.execute(
                "SELECT * FROM quota_members WHERE round_no = ? ORDER BY roster_rank",
                (round_no,),
            ).fetchall()
        finally:
            conn.close()
        return _quota_config(config_row), [_quota_member(row) for row in member_rows]

    # -- report ingestion ---------------------------------------------------
    def submit_report(
        self,
        *,
        station_id: str,
        round_no: int,
        body_fingerprint: str,
        sample_count: int,
        delta: Sequence[float],
    ) -> tuple[Report, bool]:
        """Store the first report for (station, round).

        Returns ``(report, created)``.  An exact retransmission (same body)
        returns the stored report with ``created=False`` even if the round has
        since been published.  Any other second submission for the same
        station/round is a conflict.
        """
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rnd = conn.execute("SELECT * FROM rounds WHERE round_no = ?", (round_no,)).fetchone()
            if rnd is None:
                raise AppError(404, "unknown_round", f"Round {round_no} does not exist.")
            existing = conn.execute(
                "SELECT * FROM reports WHERE station_id = ? AND round_no = ?",
                (station_id, round_no),
            ).fetchone()
            if existing is not None:
                # "Identical retransmission" is defined by report content, so
                # a retry recovers the receipt byte for byte.
                if existing["body_fingerprint"] == body_fingerprint:
                    conn.execute("COMMIT")
                    return _report(existing), False
                raise AppError(
                    409,
                    "duplicate_report",
                    "This station already submitted a different report for this round.",
                    context={
                        "round": round_no,
                        "station_id": station_id,
                        "existing_report_id": int(existing["id"]),
                    },
                )
            # Reject new reports once the round stops collecting.  Checked only
            # after replay handling so that a station that never saw its
            # receipt can still recover it after publication.
            if rnd["status"] != "collecting":
                raise AppError(
                    409,
                    "round_closed",
                    f"Round {round_no} is no longer accepting reports.",
                    context={"round": round_no, "round_status": rnd["status"]},
                )
            now = time.time()
            quota_member = self._report_quota_gate(conn, round_no, station_id, now)
            base = conn.execute(
                "SELECT * FROM models WHERE version = ?", (rnd["base_model_version"],)
            ).fetchone()
            base_weights = json.loads(base["weights_json"])
            if len(delta) != len(base_weights):
                raise AppError(
                    422,
                    "dimension_mismatch",
                    f"Expected a delta of dimension {len(base_weights)}.",
                    context={"expected": len(base_weights), "received": len(delta)},
                )
            cur = conn.execute(
                "INSERT INTO reports (station_id, round_no, body_fingerprint,"
                " sample_count, delta_json, received_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    station_id,
                    round_no,
                    body_fingerprint,
                    sample_count,
                    json.dumps([float(v) for v in delta]),
                    now,
                ),
            )
            if quota_member is not None:
                # The accepted report occupies the claimed slot permanently.
                conn.execute(
                    "UPDATE quota_members SET status = 'confirmed'"
                    " WHERE id = ? AND status IN ('held', 'confirmed')",
                    (quota_member["id"],),
                )
            row = conn.execute(
                "SELECT * FROM reports WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            conn.execute("COMMIT")
            return _report(row), True
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # -- settlement ---------------------------------------------------------
    def begin_settlement(
        self, round_no: int, min_reports: int
    ) -> tuple[int, Model, list[Report]]:
        """Reserve a settlement attempt and take the initial report snapshot.

        The snapshot is read under ``BEGIN IMMEDIATE`` (so no report can be
        inserted between the eligibility check and the snapshot) but the lock
        is released immediately afterwards, long before aggregation runs.
        """
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rnd = conn.execute("SELECT * FROM rounds WHERE round_no = ?", (round_no,)).fetchone()
            if rnd is None:
                raise AppError(404, "unknown_round", f"Round {round_no} does not exist.")
            if rnd["status"] != "collecting":
                raise AppError(
                    409,
                    "round_already_published",
                    f"Round {round_no} has already been settled and closed.",
                    context={"round": round_no},
                )
            running = conn.execute(
                "SELECT id FROM settlements WHERE round_no = ? AND status = 'running'",
                (round_no,),
            ).fetchone()
            if running is not None:
                raise AppError(
                    409,
                    "settlement_in_progress",
                    "A settlement for this round is already being computed.",
                    context={"round": round_no, "settlement_id": int(running["id"])},
                )
            rows = conn.execute(
                "SELECT * FROM reports WHERE round_no = ? ORDER BY id", (round_no,)
            ).fetchall()
            if len(rows) < min_reports:
                raise AppError(
                    409,
                    "insufficient_reports",
                    f"At least {min_reports} stations must report before settlement.",
                    context={
                        "round": round_no,
                        "received": len(rows),
                        "required": min_reports,
                    },
                )
            base_row = conn.execute(
                "SELECT * FROM models WHERE version = ?", (rnd["base_model_version"],)
            ).fetchone()
            if base_row is None:
                raise AppError(
                    409,
                    "stale_base_model",
                    "The round's base model no longer exists.",
                    context={"round": round_no},
                )
            cur = conn.execute(
                "INSERT INTO settlements (round_no, status, requested_at)"
                " VALUES (?, 'running', ?)",
                (round_no, time.time()),
            )
            conn.execute("COMMIT")
            return int(cur.lastrowid), _model(base_row), [_report(row) for row in rows]
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def finalize_settlement(
        self,
        *,
        settlement_id: int,
        round_no: int,
        base_model: Model,
        snapshot: Sequence[Report],
        snapshot_samples: int,
        snapshot_accumulator: Sequence[float],
    ) -> tuple[Model, int, int, int]:
        """Publish the merged model and open the next round atomically.

        Re-reads the round inside ``BEGIN IMMEDIATE``.  Reports accepted while
        aggregation was running are folded into the accumulator; because the
        merge is additive this is exactly the sample-weighted merge over every
        report accepted before the publication instant.
        """
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rnd = conn.execute("SELECT * FROM rounds WHERE round_no = ?", (round_no,)).fetchone()
            if rnd is None:
                raise AppError(404, "unknown_round", f"Round {round_no} does not exist.")
            if rnd["status"] != "collecting":
                raise AppError(
                    409,
                    "round_already_published",
                    f"Round {round_no} has already been settled and closed.",
                    context={"round": round_no},
                )
            settlement_row = conn.execute(
                "SELECT * FROM settlements WHERE id = ?", (settlement_id,)
            ).fetchone()
            if settlement_row is None or settlement_row["status"] != "running":
                raise AppError(
                    409,
                    "settlement_not_running",
                    "This settlement attempt is no longer running.",
                    context={"settlement_id": settlement_id},
                )
            current_version = conn.execute("SELECT MAX(version) AS v FROM models").fetchone()["v"]
            if (
                int(rnd["base_model_version"]) != base_model.version
                or int(current_version) != base_model.version
            ):
                raise AppError(
                    409,
                    "stale_base_model",
                    "The base model changed while this settlement was running.",
                    context={"round": round_no},
                )

            rows = conn.execute(
                "SELECT * FROM reports WHERE round_no = ? ORDER BY id", (round_no,)
            ).fetchall()
            snapshot_ids = {report.id for report in snapshot}
            present_ids = {int(row["id"]) for row in rows}
            if not snapshot_ids <= present_ids:
                raise AppError(
                    409,
                    "settlement_superseded",
                    "A report that was part of the snapshot no longer exists.",
                    context={"round": round_no},
                )
            late = [_report(row) for row in rows if int(row["id"]) not in snapshot_ids]

            dimension = len(base_model.weights)
            total_samples = int(snapshot_samples)
            accumulator = [float(v) for v in snapshot_accumulator]
            for report in late:
                if report.sample_count <= 0:
                    raise AppError(
                        422,
                        "invalid_sample_count",
                        "Report sample counts must be positive.",
                        context={"report_id": report.id},
                    )
                if len(report.delta) != dimension:
                    raise AppError(
                        422,
                        "dimension_mismatch",
                        "Report dimension does not match the base model.",
                        context={"report_id": report.id, "expected": dimension},
                    )
                total_samples += report.sample_count
                for index, value in enumerate(report.delta):
                    accumulator[index] += value * report.sample_count
            if total_samples <= 0:
                raise AppError(409, "no_samples", "Cannot settle a round with zero total samples.")
            weights = tuple(
                base + contribution / total_samples
                for base, contribution in zip(base_model.weights, accumulator, strict=True)
            )

            now = time.time()
            cur = conn.execute(
                "INSERT INTO models (weights_json, sample_count, source_round, created_at)"
                " VALUES (?, ?, ?, ?)",
                (json.dumps(list(weights)), total_samples, round_no, now),
            )
            version = int(cur.lastrowid)
            conn.execute(
                "UPDATE rounds SET status = 'published', published_at = ?, published_version = ?"
                " WHERE round_no = ?",
                (now, version, round_no),
            )
            conn.execute(
                "INSERT INTO rounds (round_no, status, base_model_version, opened_at)"
                " VALUES (?, 'collecting', ?, ?)",
                (round_no + 1, version, now),
            )
            conn.execute(
                "UPDATE settlements SET status = 'succeeded', finished_at = ?,"
                " published_version = ?, included_stations = ?, included_samples = ?"
                " WHERE id = ?",
                (now, version, len(rows), total_samples, settlement_id),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        return Model(version, weights, total_samples, round_no, now), len(rows), total_samples, len(late)

    def fail_settlement(self, settlement_id: int, error: str) -> None:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE settlements SET status = 'failed', finished_at = ?, error = ?"
                " WHERE id = ? AND status = 'running'",
                (time.time(), error, settlement_id),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def weighted_delta(
    reports: Iterable[Report], dimension: int
) -> tuple[int, list[float]]:
    """Accumulate sample-weighted deltas over a set of reports."""
    total = 0
    accumulator = [0.0] * dimension
    for report in reports:
        if report.sample_count <= 0:
            raise AppError(
                422,
                "invalid_sample_count",
                "Report sample counts must be positive.",
                context={"report_id": report.id},
            )
        if len(report.delta) != dimension:
            raise AppError(
                422,
                "dimension_mismatch",
                "Report dimension does not match the base model.",
                context={"report_id": report.id, "expected": dimension},
            )
        total += report.sample_count
        for index, value in enumerate(report.delta):
            accumulator[index] += value * report.sample_count
    return total, accumulator


def _model(row: sqlite3.Row) -> Model:
    return Model(
        version=int(row["version"]),
        weights=tuple(float(v) for v in json.loads(row["weights_json"])),
        sample_count=int(row["sample_count"]),
        source_round=row["source_round"],
        created_at=float(row["created_at"]),
    )


def _round(row: sqlite3.Row) -> Round:
    return Round(
        round_no=int(row["round_no"]),
        status=row["status"],
        base_model_version=int(row["base_model_version"]),
        opened_at=float(row["opened_at"]),
        published_at=row["published_at"],
        published_version=row["published_version"],
        reports_received=int(row["reports_received"]),
    )


def _report(row: sqlite3.Row) -> Report:
    return Report(
        id=int(row["id"]),
        station_id=row["station_id"],
        round_no=int(row["round_no"]),
        body_fingerprint=row["body_fingerprint"],
        sample_count=int(row["sample_count"]),
        delta=tuple(float(v) for v in json.loads(row["delta_json"])),
        received_at=float(row["received_at"]),
    )


def _settlement(row: sqlite3.Row) -> Settlement:
    return Settlement(
        id=int(row["id"]),
        round_no=int(row["round_no"]),
        status=row["status"],
        requested_at=float(row["requested_at"]),
        finished_at=row["finished_at"],
        published_version=row["published_version"],
        error=row["error"],
        included_stations=row["included_stations"],
        included_samples=row["included_samples"],
    )


def _quota_config(row: sqlite3.Row) -> QuotaConfig:
    return QuotaConfig(
        round_no=int(row["round_no"]),
        slot_count=int(row["slot_count"]),
        cutoff_at=float(row["cutoff_at"]),
        configured_at=float(row["configured_at"]),
    )


def _quota_member(row: sqlite3.Row) -> QuotaMember:
    return QuotaMember(
        id=int(row["id"]),
        round_no=int(row["round_no"]),
        station_id=row["station_id"],
        cohort=row["cohort"],
        slot_no=None if row["slot_no"] is None else int(row["slot_no"]),
        status=row["status"],
        last_round_no=None if row["last_round_no"] is None else int(row["last_round_no"]),
        roster_rank=int(row["roster_rank"]),
        claimed_at=row["claimed_at"],
    )
