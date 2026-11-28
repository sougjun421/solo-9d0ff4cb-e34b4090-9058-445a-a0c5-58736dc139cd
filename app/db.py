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
        """Return the base weights of a round and record the claim."""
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
            model_row = conn.execute(
                "SELECT * FROM models WHERE version = ?", (rnd["base_model_version"],)
            ).fetchone()
            previous = conn.execute(
                "SELECT COUNT(*) AS n FROM claims WHERE round_no = ? AND station_id = ?",
                (rnd["round_no"], station_id),
            ).fetchone()["n"]
            now = time.time()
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
            }
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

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
            now = time.time()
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
