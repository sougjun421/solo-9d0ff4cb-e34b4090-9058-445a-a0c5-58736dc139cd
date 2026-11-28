"""Request and response models for the settlement API."""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config import MAX_DIMENSION


def iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")


class ClaimRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"example": {"station_id": "plant-a"}},
    )

    station_id: str = Field(min_length=1, max_length=128)
    round_no: int | None = Field(
        default=None, ge=1, description="Omit to claim the currently open round."
    )

    @field_validator("station_id")
    @classmethod
    def _normalize_station(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("station_id must not be blank")
        return value


class ClaimResponse(BaseModel):
    round_no: int
    station_id: str
    base_model_version: int
    base_weights: list[float] = Field(
        description="Parameter vector the station should fine-tune from (small demo vector)."
    )
    accepting_reports: bool
    claim_count: int
    claimed_at: str
    quota_slot_no: int | None = Field(
        default=None,
        description="Reserved quota slot on a quota round; null when the round has no quota.",
    )
    quota_cohort: str | None = Field(
        default=None, description="first_batch or waitlist on a quota round."
    )
    quota_phase: str | None = Field(
        default=None, description="priority (before cutoff) or waitlist (after cutoff)."
    )


class QuotaConfigureRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "slot_count": 2,
                "cutoff_at": "2030-01-01T00:00:00Z",
                "roster": ["plant-a", "plant-b", "plant-c", "plant-d"],
            }
        },
    )

    slot_count: int = Field(
        ge=1,
        description=(
            "Number of training slots reserved for the round. Must be at least the"
            " settlement threshold (CALIB_MIN_STATIONS)."
        ),
    )
    cutoff_at: datetime = Field(
        description=(
            "Priority cutoff as an explicit ISO-8601 instant with timezone offset"
            " (e.g. 2030-01-01T00:00:00Z). Hub acceptance time decides expiry."
        )
    )
    roster: list[str] = Field(
        min_length=1,
        max_length=1000,
        description=(
            "Candidate stations. The first slot_count stations form the first batch,"
            " ordered by most recent round counted into a published model (never"
            " counted first, then oldest round, then station id); the rest waitlist."
        ),
    )

    @field_validator("cutoff_at")
    @classmethod
    def _cutoff_must_be_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("cutoff_at must carry an explicit timezone, e.g. 2030-01-01T00:00:00Z")
        return value

    @field_validator("roster")
    @classmethod
    def _normalize_and_deduplicate_roster(cls, value: list[str]) -> list[str]:
        normalized = [item.strip() for item in value]
        if any(not item for item in normalized):
            raise ValueError("roster station ids must not be blank")
        if any(len(item) > 128 for item in normalized):
            raise ValueError("roster station ids must be at most 128 characters")
        if len(set(normalized)) != len(normalized):
            raise ValueError("roster must not contain duplicate station ids")
        return normalized


class QuotaMemberOut(BaseModel):
    station_id: str
    cohort: str
    slot_no: int | None
    status: str
    last_counted_round: int | None
    roster_rank: int


class QuotaOut(BaseModel):
    round_no: int
    slot_count: int
    cutoff_at: str
    configured_at: str
    phase: str = Field(description="priority before the cutoff, waitlist afterwards.")
    confirmed_slots: int
    held_slots: int = Field(description="Claimed first-batch or waitlist slots without an accepted report yet.")
    reserved_slots: int = Field(description="First-batch slots still unclaimed during the priority phase.")
    forfeited_slots: int
    free_slots: int
    first_batch: list[QuotaMemberOut]
    waitlist: list[QuotaMemberOut]


class ReportRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "station_id": "plant-a",
                "round_no": 1,
                "sample_count": 120,
                "delta": [0.2, -0.1, 0.05],
            }
        },
    )

    station_id: str = Field(min_length=1, max_length=128)
    round_no: int = Field(ge=1)
    sample_count: int = Field(ge=1, le=10_000_000)
    delta: list[float] = Field(
        min_length=1,
        max_length=MAX_DIMENSION,
        description="Station-local weight delta, same dimension as the claimed base weights.",
    )

    @field_validator("station_id")
    @classmethod
    def _normalize_station(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("station_id must not be blank")
        return value

    @field_validator("delta")
    @classmethod
    def _finite(cls, value: list[float]) -> list[float]:
        for item in value:
            if item != item or item in (float("inf"), float("-inf")):
                raise ValueError("delta values must be finite")
        return [0.0 if item == 0 else item for item in value]


class Receipt(BaseModel):
    receipt_id: str
    report_id: int
    station_id: str
    round_no: int
    sample_count: int
    accepted_at: str


class ModelOut(BaseModel):
    version: int
    weights: list[float]
    sample_count: int
    source_round: int | None


class RoundOut(BaseModel):
    round_no: int
    status: str
    base_model_version: int
    reports_received: int
    opened_at: str
    published_at: str | None
    published_version: int | None


class ReportOut(BaseModel):
    report_id: int
    station_id: str
    sample_count: int
    delta: list[float]
    accepted_at: str


class SettlementOut(BaseModel):
    settlement_id: int
    round_no: int
    status: str
    published_version: int | None
    included_stations: int | None
    included_samples: int | None
    late_reports_included: int | None = None
    error: str | None = None


class SettleRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "round_no": 1,
                "simulate_failure": False,
                "aggregation_delay_seconds": 8,
            }
        },
    )

    round_no: int | None = Field(
        default=None, ge=1, description="Omit to settle the currently open round."
    )
    simulate_failure: bool = Field(
        default=False,
        description="Demo-only fault injection; honoured only when CALIB_DEMO_CONTROLS=1.",
    )
    aggregation_delay_seconds: float | None = Field(
        default=None,
        ge=0,
        le=60,
        description=(
            "Demo-only artificial slowdown of the weighted merge (max 60s). Submit more "
            "reports while the request is still running to watch them being included."
        ),
    )


class StateResponse(BaseModel):
    current_round: RoundOut
    current_model: ModelOut
    rounds: list[RoundOut]
    models: list[ModelOut]
