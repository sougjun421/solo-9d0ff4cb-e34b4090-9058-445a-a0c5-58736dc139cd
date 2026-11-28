"""Runtime configuration."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_INITIAL_WEIGHTS = (0.0, 0.0, 0.0)
MAX_DIMENSION = 64


def parse_initial_weights(raw: str) -> tuple[float, ...]:
    """Parse a comma-separated initial parameter vector."""
    parts = [part.strip() for part in raw.split(",")]
    if not parts or any(part == "" for part in parts):
        raise ValueError("CALIB_INITIAL_WEIGHTS must be a comma-separated list of numbers")
    weights = tuple(float(part) for part in parts)
    if not 1 <= len(weights) <= MAX_DIMENSION:
        raise ValueError(f"CALIB_INITIAL_WEIGHTS must contain 1..{MAX_DIMENSION} values")
    if any(not math.isfinite(value) for value in weights):
        raise ValueError("CALIB_INITIAL_WEIGHTS must contain only finite numbers")
    return tuple(0.0 if value == 0 else value for value in weights)


@dataclass(frozen=True)
class Settings:
    """Application settings, resolved once at process start."""

    db_path: Path
    initial_weights: tuple[float, ...] = DEFAULT_INITIAL_WEIGHTS

    @classmethod
    def from_env(cls) -> "Settings":
        db_path = Path(os.getenv("CALIB_DB_PATH", "./data/calibration.db")).expanduser()
        initial = parse_initial_weights(
            os.getenv("CALIB_INITIAL_WEIGHTS", ",".join(str(v) for v in DEFAULT_INITIAL_WEIGHTS))
        )
        return cls(db_path=db_path, initial_weights=initial)
