"""Shared pytest fixtures."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings  # noqa: E402
from app.db import Database  # noqa: E402
from app.main import create_app  # noqa: E402
from app.service import SettlementService  # noqa: E402


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(db_path=tmp_path / "calibration.db", initial_weights=(0.5, 0.0, 0.0))


@pytest.fixture()
def db(settings: Settings) -> Database:
    database = Database(settings.db_path)
    database.initialize(settings)
    return database


@pytest.fixture()
def service(db: Database) -> SettlementService:
    return SettlementService(db, min_stations=2, demo_controls=True)


@pytest.fixture()
def client(service: SettlementService) -> TestClient:
    app = create_app(service=service)
    with TestClient(app) as test_client:
        yield test_client
