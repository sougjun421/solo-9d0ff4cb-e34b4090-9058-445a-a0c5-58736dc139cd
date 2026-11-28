"""Configuration parsing tests."""

from __future__ import annotations

import pytest

from app.config import Settings, parse_initial_weights
from app.service import config_from_env


def test_initial_weights_parse_and_normalize() -> None:
    assert parse_initial_weights("0.5, 0.0 ,-1") == (0.5, 0.0, -1.0)


@pytest.mark.parametrize("raw", ["", " ", "0.1,,0.2", "abc", "nan,0", "1,2,"])
def test_initial_weights_reject_bad_input(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_initial_weights(raw)


def test_initial_weights_reject_empty_or_oversized_vectors() -> None:
    with pytest.raises(ValueError):
        parse_initial_weights(",".join(["0.0"] * 65))


def test_settings_read_the_environment(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("CALIB_DB_PATH", str(tmp_path / "x.db"))
    monkeypatch.setenv("CALIB_INITIAL_WEIGHTS", "1,2,3")
    settings = Settings.from_env()
    assert settings.db_path == tmp_path / "x.db"
    assert settings.initial_weights == (1.0, 2.0, 3.0)


def test_service_config_defaults_and_overrides(monkeypatch) -> None:
    for name in ("CALIB_MIN_STATIONS", "CALIB_DEMO_CONTROLS", "CALIB_STALE_SETTLEMENT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    assert config_from_env() == {
        "min_stations": 2,
        "demo_controls": True,
        "stale_after_seconds": 300.0,
    }

    monkeypatch.setenv("CALIB_MIN_STATIONS", "3")
    monkeypatch.setenv("CALIB_DEMO_CONTROLS", "0")
    monkeypatch.setenv("CALIB_STALE_SETTLEMENT_SECONDS", "60")
    assert config_from_env() == {
        "min_stations": 3,
        "demo_controls": False,
        "stale_after_seconds": 60.0,
    }
