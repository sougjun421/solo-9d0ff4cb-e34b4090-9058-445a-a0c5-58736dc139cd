"""Settlement orchestration.

The HTTP layer stays thin; this module owns the order of operations:

1. ``begin_settlement`` snapshots the reports and reserves the attempt inside a
   short write transaction.  The transaction ends before aggregation begins.
2. Aggregation is pure computation over the snapshot, deliberately outside any
   transaction, so ingestion continues at full speed.
3. ``finalize_settlement`` re-enters a write transaction, folds in every report
   accepted meanwhile, publishes the model, and opens the next round in the same
   commit.
4. Any failure is recorded on the attempt only.  The live model and all stored
   reports are left untouched, making a plain retry safe.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any, Sequence

from .db import Database, Model, Report, weighted_delta
from .errors import AppError
from .schemas import iso


def body_fingerprint(body: dict[str, Any]) -> str:
    """Canonical hash of a report body, used for exact-retransmission detection."""
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def receipt_id(round_no: int, report_id: int) -> str:
    """Deterministic receipt identifier, so replays return byte-identical receipts."""
    digest = hashlib.sha256(f"{round_no}:{report_id}".encode("utf-8")).hexdigest()[:16]
    return f"rcpt-{round_no}-{digest}"


class SettlementService:
    def __init__(
        self,
        db: Database,
        *,
        min_stations: int = 2,
        demo_controls: bool = False,
        stale_after_seconds: float = 300.0,
    ) -> None:
        self.db = db
        self.min_stations = min_stations
        self.demo_controls = demo_controls
        self.stale_after_seconds = stale_after_seconds

    # -- claims -------------------------------------------------------------
    def claim(self, station_id: str, round_no: int | None) -> dict[str, Any]:
        return self.db.claim(station_id, round_no)

    # -- quota --------------------------------------------------------------
    def configure_quota(
        self,
        *,
        round_no: int | None,
        slot_count: int,
        cutoff_at: float,
        roster: list[str],
    ) -> dict[str, Any]:
        if round_no is None:
            round_no = self.db.current_round().round_no
        _, members = self.db.configure_quota(
            round_no=round_no,
            slot_count=slot_count,
            cutoff_at=cutoff_at,
            roster=roster,
            min_stations=self.min_stations,
        )
        return self.quota_state(round_no)

    def quota_state(self, round_no: int) -> dict[str, Any]:
        """Render the quota plan, including slot counts derived from the members."""
        if self.db.round(round_no) is None:
            raise AppError(404, "unknown_round", f"Round {round_no} does not exist.")
        # Hub acceptance time drives expiry: once the cutoff has passed, fold
        # no-show first-batch slots before rendering the view.
        self.db.apply_cutoff_forfeitures(round_no)
        config, members = self.db.quota_config(round_no)
        now = time.time()
        phase = "priority" if now < config.cutoff_at else "waitlist"
        first_batch = [member for member in members if member.cohort == "first_batch"]
        waitlist = [member for member in members if member.cohort == "waitlist"]

        def _member_out(member) -> dict[str, Any]:
            return {
                "station_id": member.station_id,
                "cohort": member.cohort,
                "slot_no": member.slot_no,
                "status": member.status,
                "last_counted_round": member.last_round_no,
                "roster_rank": member.roster_rank,
            }

        confirmed = [m for m in members if m.status == "confirmed"]
        held = [m for m in members if m.status == "held"]
        reserved = [m for m in members if m.status == "reserved"]
        forfeited = [m for m in members if m.status == "forfeited"]
        # Before the cutoff every first-batch slot is still promised (reserved,
        # held or confirmed), so no vacancy exists yet. After the cutoff the
        # reservation is gone: forfeited slots are free vacancies the waitlist
        # fills, and only held/confirmed slots remain occupied.
        if phase == "priority":
            occupied = len(confirmed) + len(held) + len(reserved)
        else:
            occupied = len(confirmed) + len(held)
        return {
            "round_no": config.round_no,
            "slot_count": config.slot_count,
            "cutoff_at": iso(config.cutoff_at),
            "configured_at": iso(config.configured_at),
            "phase": phase,
            "confirmed_slots": len(confirmed),
            "held_slots": len(held),
            "reserved_slots": len(reserved),
            "forfeited_slots": len(forfeited),
            "free_slots": config.slot_count - occupied,
            "first_batch": [_member_out(member) for member in first_batch],
            "waitlist": [_member_out(member) for member in waitlist],
        }

    # -- reports ------------------------------------------------------------
    def submit_report(
        self,
        *,
        station_id: str,
        round_no: int,
        sample_count: int,
        delta: Sequence[float],
    ) -> tuple[dict[str, Any], bool]:
        body = {
            "station_id": station_id,
            "round_no": round_no,
            "sample_count": sample_count,
            "delta": [float(v) for v in delta],
        }
        report, created = self.db.submit_report(
            station_id=station_id,
            round_no=round_no,
            body_fingerprint=body_fingerprint(body),
            sample_count=sample_count,
            delta=delta,
        )
        return (
            {
                "receipt_id": receipt_id(report.round_no, report.id),
                "report_id": report.id,
                "station_id": report.station_id,
                "round_no": report.round_no,
                "sample_count": report.sample_count,
                "accepted_at": iso(report.received_at),
            },
            created,
        )

    # -- settlement ---------------------------------------------------------
    def settle(
        self,
        round_no: int | None,
        *,
        simulate_failure: bool = False,
        aggregation_delay_seconds: float | None = None,
    ) -> dict[str, Any]:
        if round_no is None:
            round_no = self.db.current_round().round_no
        if simulate_failure and not self.demo_controls:
            raise AppError(
                403,
                "demo_controls_disabled",
                "Failure simulation is disabled; start the service with CALIB_DEMO_CONTROLS=1.",
            )
        if aggregation_delay_seconds and not self.demo_controls:
            raise AppError(
                403,
                "demo_controls_disabled",
                "Aggregation delay is disabled; start the service with CALIB_DEMO_CONTROLS=1.",
                context={"aggregation_delay_seconds": aggregation_delay_seconds},
            )

        self._reap_stale_settlement(round_no)

        settlement_id, base_model, snapshot = self.db.begin_settlement(
            round_no, self.min_stations
        )
        try:
            total_samples, accumulator = self._aggregate(
                snapshot,
                base_model,
                delay_seconds=aggregation_delay_seconds or 0.0,
            )
            if simulate_failure:
                raise AppError(500, "simulated_failure", "Simulated aggregation failure.")
            model, station_count, sample_count, late = self.db.finalize_settlement(
                settlement_id=settlement_id,
                round_no=round_no,
                base_model=base_model,
                snapshot=snapshot,
                snapshot_samples=total_samples,
                snapshot_accumulator=accumulator,
            )
        except Exception as exc:
            self.db.fail_settlement(settlement_id, _describe(exc))
            if isinstance(exc, AppError):
                raise
            raise AppError(
                500,
                "settlement_failed",
                "Settlement failed; the live model and received reports were kept. Retry is safe.",
                context={"round": round_no, "settlement_id": settlement_id, "reason": _describe(exc)},
            ) from exc

        return {
            "settlement_id": settlement_id,
            "round_no": round_no,
            "status": "succeeded",
            "published_version": model.version,
            "included_stations": station_count,
            "included_samples": sample_count,
            "late_reports_included": late,
            "error": None,
        }

    def preview_settlement(self, round_no: int | None) -> dict[str, Any]:
        """Dry-run the aggregate without publishing, for demo inspection."""
        if round_no is None:
            round_no = self.db.current_round().round_no
        rnd = self.db.round(round_no)
        if rnd is None:
            raise AppError(404, "unknown_round", f"Round {round_no} does not exist.")
        base = self.db.model(rnd.base_model_version)
        if base is None:
            raise AppError(409, "stale_base_model", "The round's base model no longer exists.")
        reports = self.db.reports(round_no)
        samples = sum(report.sample_count for report in reports)
        if reports and samples:
            delta_accum = [0.0] * len(base.weights)
            for report in reports:
                if len(report.delta) != len(base.weights):
                    raise AppError(
                        422,
                        "dimension_mismatch",
                        "A report's dimension does not match the base model.",
                        context={"report_id": report.id},
                    )
                for index, value in enumerate(report.delta):
                    delta_accum[index] += value * report.sample_count
            weights = [
                b + contribution / samples for b, contribution in zip(base.weights, delta_accum, strict=True)
            ]
        else:
            weights = list(base.weights)
        return {
            "round_no": round_no,
            "base_model_version": base.version,
            "eligible": len(reports) >= self.min_stations,
            "required_stations": self.min_stations,
            "reports": [
                {
                    "report_id": report.id,
                    "station_id": report.station_id,
                    "sample_count": report.sample_count,
                    "delta": list(report.delta),
                    "accepted_at": iso(report.received_at),
                }
                for report in reports
            ],
            "total_samples": samples,
            "projected_weights": weights,
        }

    # -- internals ----------------------------------------------------------
    def _aggregate(
        self,
        reports: Sequence[Report],
        base_model: Model,
        *,
        delay_seconds: float,
    ) -> tuple[int, list[float]]:
        """Weighted merge over the snapshot, outside any DB transaction."""
        if delay_seconds > 0:
            # A genuinely slow merge: the request stays in flight while other
            # requests keep writing reports.
            deadline = time.monotonic() + delay_seconds
            while time.monotonic() < deadline:
                time.sleep(min(0.05, max(deadline - time.monotonic(), 0)))
        return weighted_delta(reports, len(base_model.weights))

    def _reap_stale_settlement(self, round_no: int) -> None:
        """Unblock a round whose settlement died with its process."""
        for attempt in self.db.settlements(round_no):
            if attempt.status != "running":
                continue
            if time.time() - attempt.requested_at < self.stale_after_seconds:
                continue
            self.db.fail_settlement(
                attempt.id,
                f"stale: settlement did not finish within {self.stale_after_seconds:.0f}s",
            )


def _describe(exc: Exception) -> str:
    if isinstance(exc, AppError):
        return f"{exc.code}: {exc.message}"
    return f"{type(exc).__name__}: {exc}"


def config_from_env() -> dict[str, Any]:
    def _int(name: str, default: int) -> int:
        raw = os.getenv(name)
        if raw is None or raw.strip() == "":
            return default
        return int(raw)

    def _float(name: str, default: float) -> float:
        raw = os.getenv(name)
        if raw is None or raw.strip() == "":
            return default
        return float(raw)

    return {
        "min_stations": _int("CALIB_MIN_STATIONS", 2),
        "demo_controls": os.getenv("CALIB_DEMO_CONTROLS", "1").strip() not in ("0", "false", "no"),
        "stale_after_seconds": _float("CALIB_STALE_SETTLEMENT_SECONDS", 300.0),
    }
