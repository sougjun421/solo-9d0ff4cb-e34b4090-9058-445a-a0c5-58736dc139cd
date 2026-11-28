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
