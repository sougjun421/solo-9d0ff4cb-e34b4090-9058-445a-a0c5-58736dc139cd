"""HTTP layer."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response

from .errors import AppError
from .schemas import (
    ClaimRequest,
    ClaimResponse,
    ModelOut,
    QuotaConfigureRequest,
    QuotaOut,
    Receipt,
    ReportOut,
    ReportRequest,
    RoundOut,
    SettleRequest,
    SettlementOut,
    StateResponse,
    iso,
)
from .service import SettlementService

router = APIRouter(prefix="/api", tags=["settlement"])


def get_service(request: Request) -> SettlementService:
    return request.app.state.service


ServiceDep = Annotated[SettlementService, Depends(get_service)]


def _round_out(rnd) -> RoundOut:
    return RoundOut(
        round_no=rnd.round_no,
        status=rnd.status,
        base_model_version=rnd.base_model_version,
        reports_received=rnd.reports_received,
        opened_at=iso(rnd.opened_at),
        published_at=iso(rnd.published_at),
        published_version=rnd.published_version,
    )


def _model_out(model) -> ModelOut:
    return ModelOut(
        version=model.version,
        weights=list(model.weights),
        sample_count=model.sample_count,
        source_round=model.source_round,
    )


@router.post(
    "/claim",
    response_model=ClaimResponse,
    summary="Claim this round's base weights",
    description=(
        "A station asks for the current round and receives the base parameter vector "
        "plus the round number it must quote when returning its local delta. Calling "
        "again is harmless; every claim is recorded for auditing. On a quota round the "
        "claim also reserves (or reuses) a training slot: before the priority cutoff "
        "only first-batch stations may claim, afterwards wait-listed stations fill "
        "forfeited vacancies, first come first served."
    ),
)
def claim(payload: ClaimRequest, service: ServiceDep) -> ClaimResponse:
    claimed = service.claim(payload.station_id, payload.round_no)
    quota = claimed.get("quota")
    return ClaimResponse(
        round_no=claimed["round_no"],
        station_id=claimed["station_id"],
        base_model_version=claimed["base_model_version"],
        base_weights=claimed["base_weights"],
        accepting_reports=claimed["accepting_reports"],
        claim_count=claimed["claim_count"],
        claimed_at=iso(claimed["claimed_at"]),
        quota_slot_no=None if quota is None else quota["slot_no"],
        quota_cohort=None if quota is None else quota["cohort"],
        quota_phase=None if quota is None else quota["phase"],
    )


@router.post(
    "/rounds/{round_no}/quota",
    response_model=QuotaOut,
    status_code=201,
    summary="Configure a round's training quota once, before any claim or report",
    description=(
        "The duty officer reserves training opportunities for stations that have not "
        "participated recently. The body sets the slot count (at least "
        "CALIB_MIN_STATIONS), an explicit ISO-8601 priority cutoff, and the candidate "
        "roster. The first batch is chosen by each station's most recent round that "
        "was counted into a published model: never-counted stations come first, then "
        "the oldest rounds, ties broken by station id. Allowed at most once per round "
        "and only before the round's first weight claim or report."
    ),
)
def configure_quota(round_no: int, payload: QuotaConfigureRequest, service: ServiceDep) -> QuotaOut:
    state = service.configure_quota(
        round_no=round_no,
        slot_count=payload.slot_count,
        cutoff_at=payload.cutoff_at.timestamp(),
        roster=payload.roster,
    )
    return QuotaOut(**state)


@router.get(
    "/rounds/{round_no}/quota",
    response_model=QuotaOut,
    summary="Inspect a round's quota plan and current slot state",
)
def get_quota(round_no: int, service: ServiceDep) -> QuotaOut:
    return QuotaOut(**service.quota_state(round_no))


@router.post(
    "/reports",
    response_model=Receipt,
    status_code=201,
    responses={
        200: {"model": Receipt, "description": "Exact retransmission; original receipt returned."},
        409: {"description": "Round closed, or a different report was already accepted."},
    },
    summary="Return a station's weighted delta",
    description=(
        "Submit the sample count and parameter delta computed locally from vibration "
        "readings. Only the first report per station per round is accepted. Resending "
        "the identical body returns the original receipt unchanged (200) - even after "
        "the round was published - so a station that lost its response can recover it. "
        "A different report for the same round is rejected with 409."
    ),
)
def submit_report(
    payload: ReportRequest,
    request: Request,
    response: Response,
    service: ServiceDep,
) -> Receipt:
    receipt, created = service.submit_report(
        station_id=payload.station_id,
        round_no=payload.round_no,
        sample_count=payload.sample_count,
        delta=payload.delta,
    )
    response.status_code = 201 if created else 200
    response.headers["Receipt-Replayed"] = "false" if created else "true"
    response.headers["Location"] = f"/api/rounds/{receipt['round_no']}/reports/{receipt['report_id']}"
    return Receipt(**receipt)


@router.post(
    "/settle",
    response_model=SettlementOut,
    summary="Merge reports and publish the next model",
    description=(
        "The hub merges the round's deltas, weighted by sample count, into the round's "
        "base weights. At least `CALIB_MIN_STATIONS` (default 2) reports are required. "
        "Reports keep being accepted while the merge runs and every report accepted "
        "before publication is included. Publishing the model and opening the next "
        "round take effect in the same instant; afterwards the old round rejects new "
        "reports. A failed settlement leaves the live model and all reports intact, so "
        "the call can simply be retried."
    ),
)
def settle(service: ServiceDep, payload: SettleRequest | None = None) -> SettlementOut:
    # The body is optional so that a bare ``POST /api/settle`` settles the open
    # round with the default (non-demo) behaviour.
    options = payload or SettleRequest()
    result = service.settle(
        options.round_no,
        simulate_failure=options.simulate_failure,
        aggregation_delay_seconds=options.aggregation_delay_seconds,
    )
    return SettlementOut(**result)


@router.post(
    "/rounds/{round_no}/settle",
    response_model=SettlementOut,
    include_in_schema=True,
    summary="Settle a specific round",
)
def settle_round(round_no: int, service: ServiceDep) -> SettlementOut:
    return SettlementOut(**service.settle(round_no))


@router.get("/state", response_model=StateResponse, summary="Rounds, models and the live state")
def state(service: ServiceDep) -> StateResponse:
    db = service.db
    return StateResponse(
        current_round=_round_out(db.current_round()),
        current_model=_model_out(db.current_model()),
        rounds=[_round_out(rnd) for rnd in db.rounds()],
        models=[_model_out(model) for model in db.models()],
    )


@router.get("/rounds", response_model=list[RoundOut], summary="All rounds")
def list_rounds(service: ServiceDep) -> list[RoundOut]:
    return [_round_out(rnd) for rnd in service.db.rounds()]


@router.get("/rounds/{round_no}", response_model=RoundOut, summary="One round")
def get_round(round_no: int, service: ServiceDep) -> RoundOut:
    rnd = service.db.round(round_no)
    if rnd is None:
        raise AppError(404, "unknown_round", f"Round {round_no} does not exist.")
    return _round_out(rnd)


@router.get(
    "/rounds/{round_no}/reports",
    response_model=list[ReportOut],
    summary="Reports accepted for a round, in arrival order",
)
def list_reports(round_no: int, service: ServiceDep) -> list[ReportOut]:
    if service.db.round(round_no) is None:
        raise AppError(404, "unknown_round", f"Round {round_no} does not exist.")
    return [_report_out(report) for report in service.db.reports(round_no)]


@router.get(
    "/rounds/{round_no}/reports/{report_id}",
    response_model=ReportOut,
    summary="One accepted report",
)
def get_report(round_no: int, report_id: int, service: ServiceDep) -> ReportOut:
    report = service.db.report_by_id(round_no, report_id)
    if report is not None:
        return _report_out(report)
    raise AppError(
        404,
        "unknown_report",
        f"Report {report_id} was not received in round {round_no}.",
        context={"round": round_no, "report_id": report_id},
    )


def _report_out(report) -> ReportOut:
    return ReportOut(
        report_id=report.id,
        station_id=report.station_id,
        sample_count=report.sample_count,
        delta=list(report.delta),
        accepted_at=iso(report.received_at),
    )


@router.get(
    "/rounds/{round_no}/settlements",
    response_model=list[SettlementOut],
    summary="Settlement attempts, including failures",
)
def list_settlements(round_no: int, service: ServiceDep) -> list[SettlementOut]:
    if service.db.round(round_no) is None:
        raise AppError(404, "unknown_round", f"Round {round_no} does not exist.")
    # ``included_stations`` counts the reports in the closed set, and the
    # published model's sample_count is the matching sum; ``late`` is derivable
    # only for the successful attempt and is reported by /settle itself.
    return [
        SettlementOut(
            settlement_id=attempt.id,
            round_no=attempt.round_no,
            status=attempt.status,
            published_version=attempt.published_version,
            included_stations=attempt.included_stations,
            included_samples=attempt.included_samples,
            error=attempt.error,
        )
        for attempt in service.db.settlements(round_no)
    ]


@router.get(
    "/rounds/{round_no}/preview",
    summary="Dry-run the weighted merge (nothing is published)",
)
def preview(round_no: int, service: ServiceDep) -> dict:
    return service.preview_settlement(round_no)


@router.get("/models", response_model=list[ModelOut], summary="Model version history")
def list_models(service: ServiceDep) -> list[ModelOut]:
    return [_model_out(model) for model in service.db.models()]
