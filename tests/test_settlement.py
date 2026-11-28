"""End-to-end tests of the settlement contract."""

from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient


def claim(client: TestClient, station: str, round_no: int | None = None) -> dict:
    payload = {"station_id": station}
    if round_no is not None:
        payload["round_no"] = round_no
    response = client.post("/api/claim", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def report(client: TestClient, station: str, round_no: int, samples: int, delta: list[float]):
    return client.post(
        "/api/reports",
        json={
            "station_id": station,
            "round_no": round_no,
            "sample_count": samples,
            "delta": delta,
        },
    )


def test_claim_returns_open_round_and_base_weights(client: TestClient) -> None:
    body = claim(client, "plant-a")
    assert body["round_no"] == 1
    assert body["base_weights"] == [0.5, 0.0, 0.0]
    assert body["accepting_reports"] is True
    assert body["claim_count"] == 1
    # Claiming is repeatable and audited.
    again = claim(client, "plant-a")
    assert again["claim_count"] == 2
    assert again["round_no"] == 1


def test_first_report_wins_and_exact_replay_returns_original_receipt(
    client: TestClient,
) -> None:
    claim(client, "plant-a")
    first = report(client, "plant-a", 1, 100, [0.1, 0.2, 0.3])
    assert first.status_code == 201, first.text
    receipt = first.json()

    replay = report(client, "plant-a", 1, 100, [0.1, 0.2, 0.3])
    assert replay.status_code == 200
    assert replay.json() == receipt
    assert replay.headers["Receipt-Replayed"] == "true"

    altered = report(client, "plant-a", 1, 101, [0.1, 0.2, 0.3])
    assert altered.status_code == 409
    assert altered.json()["detail"]["code"] == "duplicate_report"


def test_replay_still_returns_receipt_after_publication(client: TestClient) -> None:
    claim(client, "plant-a")
    claim(client, "plant-b")
    original = report(client, "plant-a", 1, 100, [0.1, 0.1, 0.1]).json()
    report(client, "plant-b", 1, 100, [0.0, 0.0, 0.0])

    settled = client.post("/api/settle", json={"round_no": 1})
    assert settled.status_code == 200, settled.text

    late_replay = report(client, "plant-a", 1, 100, [0.1, 0.1, 0.1])
    assert late_replay.status_code == 200
    assert late_replay.json() == original

    new_report = report(client, "plant-c", 1, 100, [0.1, 0.1, 0.1])
    assert new_report.status_code == 409
    assert new_report.json()["detail"]["code"] == "round_closed"


def test_settlement_requires_two_stations(client: TestClient) -> None:
    claim(client, "plant-a")
    report(client, "plant-a", 1, 100, [0.1, 0.1, 0.1])

    response = client.post("/api/settle", json={"round_no": 1})
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "insufficient_reports"
    assert detail["context"] == {"round": 1, "received": 1, "required": 2}

    # Nothing was consumed; the report is still there and settlement can be retried.
    assert client.get("/api/rounds/1").json()["status"] == "collecting"
    assert len(client.get("/api/rounds/1/reports").json()) == 1
    assert client.get("/api/state").json()["current_model"]["version"] == 1


def test_weighted_merge_and_atomic_round_advance(client: TestClient) -> None:
    claim(client, "plant-a")
    claim(client, "plant-b")
    report(client, "plant-a", 1, 100, [0.1, 0.0, 0.0])
    report(client, "plant-b", 1, 300, [0.3, 0.6, 0.0])

    result = client.post("/api/settle", json={"round_no": 1})
    assert result.status_code == 200, result.text
    payload = result.json()
    assert payload["status"] == "succeeded"
    assert payload["included_stations"] == 2
    assert payload["included_samples"] == 400

    # weighted: base + (100*0.1 + 300*0.3)/400 = 0.5 + 0.25 = 0.75 ...
    state = client.get("/api/state").json()
    assert state["current_model"]["version"] == 2
    assert state["current_model"]["weights"] == pytest.approx([0.75, 0.45, 0.0])
    assert state["current_model"]["sample_count"] == 400
    assert state["current_model"]["source_round"] == 1

    assert state["current_round"]["round_no"] == 2
    assert state["current_round"]["status"] == "collecting"
    assert state["current_round"]["base_model_version"] == 2
    assert state["rounds"][0]["status"] == "published"
    assert state["rounds"][0]["published_version"] == 2

    # Old round rejects new reports; the new round accepts them.
    assert report(client, "plant-c", 1, 10, [0.1, 0.1, 0.1]).status_code == 409
    fresh = report(client, "plant-c", 2, 10, [0.1, 0.1, 0.1])
    assert fresh.status_code == 201, fresh.text


def test_reports_arriving_during_aggregation_are_included(client: TestClient) -> None:
    claim(client, "plant-a")
    claim(client, "plant-b")
    report(client, "plant-a", 1, 100, [1.0, 0.0, 0.0])
    report(client, "plant-b", 1, 100, [0.0, 1.0, 0.0])

    outcome: dict = {}

    def settle() -> None:
        outcome["response"] = client.post(
            "/api/settle", json={"round_no": 1, "aggregation_delay_seconds": 2.0}
        )

    worker = threading.Thread(target=settle)
    worker.start()
    time.sleep(0.6)  # the merge is now in flight

    # Ingestion must stay open while the merge runs.
    assert claim(client, "plant-c")["accepting_reports"] is True
    late = report(client, "plant-c", 1, 200, [0.0, 0.0, 3.0])
    assert late.status_code == 201, late.text

    worker.join(timeout=15)
    assert not worker.is_alive()
    result = outcome["response"]
    assert result.status_code == 200, result.text
    assert result.json()["included_stations"] == 3
    assert result.json()["included_samples"] == 400
    assert result.json()["late_reports_included"] == 1

    weights = client.get("/api/state").json()["current_model"]["weights"]
    # (100*1 + 0 + 0)/400 = 0.25 ; (100*1)/400 = 0.25 ; (200*3)/400 = 1.5
    assert weights == pytest.approx([0.75, 0.25, 1.5])


def test_failed_settlement_keeps_model_and_reports_then_retry_succeeds(
    client: TestClient,
) -> None:
    claim(client, "plant-a")
    claim(client, "plant-b")
    report(client, "plant-a", 1, 10, [0.1, 0.1, 0.1])
    report(client, "plant-b", 1, 10, [0.2, 0.2, 0.2])
    before = client.get("/api/state").json()

    failed = client.post("/api/settle", json={"round_no": 1, "simulate_failure": True})
    assert failed.status_code == 500
    assert failed.json()["detail"]["code"] == "simulated_failure"

    after = client.get("/api/state").json()
    assert after["current_model"] == before["current_model"]
    assert after["current_round"]["round_no"] == 1
    assert after["current_round"]["status"] == "collecting"
    assert len(client.get("/api/rounds/1/reports").json()) == 2
    attempts = client.get("/api/rounds/1/settlements").json()
    assert [attempt["status"] for attempt in attempts] == ["failed"]

    # Reports are still accepted after a failure, and a retry publishes.
    extra = report(client, "plant-c", 1, 20, [0.0, 0.0, 0.0])
    assert extra.status_code == 201
    retry = client.post("/api/settle", json={"round_no": 1})
    assert retry.status_code == 200, retry.text
    assert retry.json()["included_stations"] == 3
    attempts = client.get("/api/rounds/1/settlements").json()
    assert [attempt["status"] for attempt in attempts] == ["failed", "succeeded"]


def test_settling_twice_is_rejected(client: TestClient) -> None:
    claim(client, "plant-a")
    claim(client, "plant-b")
    report(client, "plant-a", 1, 10, [0.1, 0.1, 0.1])
    report(client, "plant-b", 1, 10, [0.2, 0.2, 0.2])
    assert client.post("/api/settle", json={"round_no": 1}).status_code == 200

    second = client.post("/api/settle", json={"round_no": 1})
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "round_already_published"


def test_dimension_mismatch_is_rejected(client: TestClient) -> None:
    claim(client, "plant-a")
    response = report(client, "plant-a", 1, 10, [0.1, 0.2])
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "dimension_mismatch"


def test_preview_does_not_publish(client: TestClient) -> None:
    claim(client, "plant-a")
    claim(client, "plant-b")
    report(client, "plant-a", 1, 10, [0.5, 0.0, 0.0])
    report(client, "plant-b", 1, 10, [0.0, 0.5, 0.0])

    preview = client.get("/api/rounds/1/preview")
    assert preview.status_code == 200
    body = preview.json()
    assert body["eligible"] is True
    assert body["projected_weights"] == pytest.approx([0.75, 0.25, 0.0])
    assert client.get("/api/state").json()["current_model"]["version"] == 1


def test_demo_controls_can_be_disabled(settings) -> None:
    from fastapi.testclient import TestClient

    from app.db import Database
    from app.main import create_app
    from app.service import SettlementService

    database = Database(settings.db_path)
    database.initialize(settings)
    service = SettlementService(database, min_stations=2, demo_controls=False)
    with TestClient(create_app(service=service)) as client:
        claim(client, "plant-a")
        claim(client, "plant-b")
        report(client, "plant-a", 1, 10, [0.1, 0.1, 0.1])
        report(client, "plant-b", 1, 10, [0.1, 0.1, 0.1])
        response = client.post(
            "/api/settle", json={"round_no": 1, "aggregation_delay_seconds": 3}
        )
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "demo_controls_disabled"


def test_openapi_documents_the_endpoints(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    for path in ("/api/claim", "/api/reports", "/api/settle", "/api/state"):
        assert path in spec["paths"]
    assert spec["info"]["title"] == "Federated Vibration Calibration Hub"
    # The quota configuration and inspection endpoints are part of the contract.
    assert "/api/rounds/{round_no}/quota" in spec["paths"]
    assert {"get", "post"} <= set(spec["paths"]["/api/rounds/{round_no}/quota"])


def test_validation_errors_use_the_same_envelope(client: TestClient) -> None:
    response = client.post(
        "/api/reports",
        json={"station_id": "plant-a", "round_no": 1, "sample_count": 0, "delta": []},
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "validation_error"
    assert {error["loc"][-1] for error in detail["context"]["errors"]} == {
        "sample_count",
        "delta",
    }

    unknown = client.post(
        "/api/reports",
        json={"station_id": "plant-a", "round_no": 42, "sample_count": 1, "delta": [0.1]},
    )
    assert unknown.status_code == 404
    assert unknown.json()["detail"]["code"] == "unknown_round"


def test_state_survives_a_restart(settings) -> None:
    from fastapi.testclient import TestClient

    from app.db import Database
    from app.main import create_app
    from app.service import SettlementService

    def build() -> TestClient:
        database = Database(settings.db_path)
        database.initialize(settings)
        service = SettlementService(database, min_stations=2, demo_controls=True)
        return TestClient(create_app(service=service))

    with build() as client:
        claim(client, "plant-a")
        claim(client, "plant-b")
        report(client, "plant-a", 1, 100, [0.2, 0.0, 0.0])
        report(client, "plant-b", 1, 100, [0.0, 0.2, 0.0])
        assert client.post("/api/settle", json={"round_no": 1}).status_code == 200

    # New process/app instance on the same database file.
    with build() as client:
        state = client.get("/api/state").json()
        assert state["current_round"]["round_no"] == 2
        assert state["current_model"]["version"] == 2
        assert state["current_model"]["weights"] == pytest.approx([0.6, 0.1, 0.0])
        replay = report(client, "plant-a", 1, 100, [0.2, 0.0, 0.0])
        assert replay.status_code == 200


def test_stale_running_settlement_can_be_retried(db) -> None:
    from app.service import SettlementService

    service = SettlementService(db, min_stations=1, demo_controls=True)
    service.claim("plant-a", None)
    service.submit_report(
        station_id="plant-a",
        round_no=1,
        sample_count=10,
        delta=[0.1, 0.0, 0.0],
    )
    # Simulate a process that died between begin and finalize.
    settlement_id, _, _ = db.begin_settlement(1, min_reports=1)

    blocked = SettlementService(db, min_stations=1, demo_controls=True)
    with pytest.raises(Exception) as excinfo:
        blocked.settle(1)
    assert excinfo.value.code == "settlement_in_progress"

    reaper = SettlementService(
        db, min_stations=1, demo_controls=True, stale_after_seconds=0.0
    )
    result = reaper.settle(1)
    assert result["status"] == "succeeded"
    statuses = [attempt.status for attempt in db.settlements(1)]
    assert statuses == ["failed", "succeeded"]
    assert db.settlement(settlement_id).status == "failed"


def test_concurrent_settlements_are_serialized(client: TestClient) -> None:
    claim(client, "plant-a")
    claim(client, "plant-b")
    report(client, "plant-a", 1, 10, [0.2, 0.0, 0.0])
    report(client, "plant-b", 1, 10, [0.0, 0.2, 0.0])

    first: dict = {}

    def run_delayed() -> None:
        first["response"] = client.post(
            "/api/settle", json={"round_no": 1, "aggregation_delay_seconds": 2.0}
        )

    worker = threading.Thread(target=run_delayed)
    worker.start()
    time.sleep(0.5)
    second = client.post("/api/settle", json={"round_no": 1})
    worker.join(timeout=15)
    assert first["response"].status_code == 200
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "settlement_in_progress"
    attempts = client.get("/api/rounds/1/settlements").json()
    assert [attempt["status"] for attempt in attempts] == ["succeeded"]


def test_every_accepted_report_is_in_the_published_model(client: TestClient) -> None:
    """Reports racing the merge may be accepted or rejected, never silently lost."""
    claim(client, "plant-a")
    claim(client, "plant-b")
    report(client, "plant-a", 1, 50, [1.0, 0.0, 0.0])
    report(client, "plant-b", 1, 50, [0.0, 1.0, 0.0])

    accepted: list[str] = []
    rejected: list[str] = []
    lock = threading.Lock()

    def submit(index: int) -> None:
        station = f"racer-{index}"
        response = report(client, station, 1, 10, [0.0, 0.0, 0.1 * (index + 1)])
        with lock:
            (accepted if response.status_code == 201 else rejected).append(station)

    outcome: dict = {}

    def settle() -> None:
        outcome["response"] = client.post(
            "/api/settle", json={"round_no": 1, "aggregation_delay_seconds": 1.0}
        )

    worker = threading.Thread(target=settle)
    worker.start()
    threads = [threading.Thread(target=submit, args=(i,)) for i in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    worker.join(timeout=20)

    assert outcome["response"].status_code == 200, outcome["response"].text
    stored = client.get("/api/rounds/1/reports").json()
    assert {row["station_id"] for row in stored} == set(accepted) | {"plant-a", "plant-b"}
    assert len(stored) == len(accepted) + 2
    # Every stored report must be reflected in the published aggregate.
    total = sum(row["sample_count"] for row in stored)
    expected = [0.5, 0.0, 0.0]
    for row in stored:
        for index, value in enumerate(row["delta"]):
            expected[index] += value * row["sample_count"] / total
    published = client.get("/api/state").json()["current_model"]
    assert published["weights"] == pytest.approx(expected)
    assert published["sample_count"] == total
    assert outcome["response"].json()["included_stations"] == len(stored)


def test_settle_accepts_an_empty_body(client: TestClient) -> None:
    claim(client, "plant-a")
    claim(client, "plant-b")
    report(client, "plant-a", 1, 10, [0.2, 0.0, 0.0])
    report(client, "plant-b", 1, 10, [0.0, 0.4, 0.0])
    response = client.post("/api/settle")
    assert response.status_code == 200, response.text
    assert response.json()["included_stations"] == 2
