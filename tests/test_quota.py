"""Quota round tests: reserved training slots, priority cutoff and waitlist.

Covers the contract from the duty-officer feature:

* a quota is configured once per round, before the first claim/report, and its
  slot count must reach the settlement threshold;
* the first batch is ordered by the most recent round counted into a published
  model (never counted first, oldest round next, station id as tie-breaker);
* only first-batch stations may claim before the cutoff and must claim before
  their first report;
* after the cutoff, first-batch no-shows forfeit their slots and can no longer
  report, while wait-listed stations fill vacancies first come first served;
* hub acceptance time decides expiry, concurrent claims can never over-issue,
  settlement failures or restarts neither add nor remove slots;
* rounds without a quota keep the original behaviour.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient


def claim(client: TestClient, station: str, round_no: int | None = None):
    payload = {"station_id": station}
    if round_no is not None:
        payload["round_no"] = round_no
    return client.post("/api/claim", json=payload)


def report(client: TestClient, station: str, round_no: int, samples: int = 100,
           delta: list[float] | None = None):
    return client.post(
        "/api/reports",
        json={
            "station_id": station,
            "round_no": round_no,
            "sample_count": samples,
            "delta": delta or [0.1, 0.0, 0.0],
        },
    )


def configure(client: TestClient, round_no: int, slot_count: int, roster: list[str],
              cutoff_seconds: float = 3600):
    cutoff = datetime.now(timezone.utc) + timedelta(seconds=cutoff_seconds)
    return client.post(
        f"/api/rounds/{round_no}/quota",
        json={
            "slot_count": slot_count,
            "cutoff_at": cutoff.isoformat().replace("+00:00", "Z"),
            "roster": roster,
        },
    )


def settle_round(client: TestClient, round_no: int, stations: list[str]) -> None:
    """Publish ``round_no`` so its reports count into a model."""
    for station in stations:
        claim(client, station, round_no)
        assert report(client, station, round_no).status_code == 201
    response = client.post("/api/settle", json={"round_no": round_no})
    assert response.status_code == 200, response.text


# -- configuration ---------------------------------------------------------

def test_quota_requires_future_aware_cutoff_and_minimum_slot_count(
    client: TestClient,
) -> None:
    past = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
    response = client.post(
        "/api/rounds/1/quota",
        json={"slot_count": 2, "cutoff_at": past, "roster": ["a", "b", "c"]},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_quota"

    naive = datetime.now().replace(microsecond=0).isoformat()
    response = client.post(
        "/api/rounds/1/quota",
        json={"slot_count": 2, "cutoff_at": naive, "roster": ["a", "b", "c"]},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "validation_error"

    # Settlement threshold for the test service is 2 stations.
    response = configure(client, 1, slot_count=1, roster=["a", "b"])
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_quota"
    assert detail["context"]["required_min_stations"] == 2

    response = configure(client, 1, slot_count=2, roster=["a"])
    assert response.status_code == 422
    assert detail["code"] == "invalid_quota"


def test_quota_can_be_configured_only_once_and_only_before_activity(
    client: TestClient,
) -> None:
    first = configure(client, 1, 2, ["plant-a", "plant-b", "plant-c"])
    assert first.status_code == 201, first.text
    second = configure(client, 1, 2, ["plant-a", "plant-b", "plant-c"])
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "quota_already_configured"

    # The next round only exists after round 1 is published; once a claim has
    # been made on it, quota configuration must be refused.
    settle_round(client, 1, ["plant-a", "plant-b"])
    claim(client, "plant-a", 2)
    response = configure(client, 2, 2, ["plant-a", "plant-b"])
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "round_already_active"


def test_get_quota_404_without_configuration(client: TestClient) -> None:
    response = client.get("/api/rounds/3/quota")
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "unknown_round"
    response = client.get("/api/rounds/1/quota")
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "quota_not_configured"


# -- first-batch ordering --------------------------------------------------

def test_first_batch_orders_never_counted_first_then_oldest_round_then_id(
    client: TestClient,
) -> None:
    # Round 1: old-a and old-b count into the first published model.
    settle_round(client, 1, ["old-a", "old-b"])
    # Round 2: only old-a participates again, so its last counted round is newer.
    settle_round(client, 2, ["old-a", "new-z"])

    response = configure(
        client,
        3,
        slot_count=3,
        roster=["old-a", "fresh-x", "old-b", "fresh-m"],
    )
    assert response.status_code == 201, response.text
    body = response.json()
    first_batch = [member["station_id"] for member in body["first_batch"]]
    # Two never-counted stations lead (id tie-break), then the oldest counted
    # round (old-b=1); the more recently counted old-a is wait-listed.
    assert first_batch == ["fresh-m", "fresh-x", "old-b"]
    assert [member["station_id"] for member in body["waitlist"]] == ["old-a"]
    assert [member["slot_no"] for member in body["first_batch"]] == [1, 2, 3]
    assert all(member["status"] == "reserved" for member in body["first_batch"])
    assert body["reserved_slots"] == 3
    assert all(member["status"] == "waitlisted" for member in body["waitlist"])
    history = {
        member["station_id"]: member["last_counted_round"]
        for member in body["first_batch"] + body["waitlist"]
    }
    assert history == {
        "fresh-m": None,
        "fresh-x": None,
        "old-b": 1,
        "old-a": 2,
    }


# -- priority phase --------------------------------------------------------

def test_priority_phase_only_first_batch_may_claim(client: TestClient) -> None:
    body = configure(client, 1, 2, ["fb-1", "fb-2", "wl-1", "wl-2"]).json()
    assert body["phase"] == "priority"

    denied = claim(client, "wl-1", 1)
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "quota_priority_phase"

    outsider = claim(client, "stranger", 1)
    assert outsider.status_code == 403
    assert outsider.json()["detail"]["code"] == "not_on_roster"

    first = claim(client, "fb-1", 1)
    assert first.status_code == 200
    payload = first.json()
    assert payload["quota_slot_no"] == 1
    assert payload["quota_cohort"] == "first_batch"
    assert payload["quota_phase"] == "priority"

    # Re-claiming reuses the original slot instead of issuing another one.
    again = claim(client, "fb-1", 1).json()
    assert again["quota_slot_no"] == 1
    assert again["claim_count"] == 2


def test_report_requires_a_claimed_slot(client: TestClient) -> None:
    configure(client, 1, 2, ["fb-1", "fb-2", "wl-1"])

    denied = report(client, "fb-1", 1)
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "no_quota_slot"

    denied = report(client, "stranger", 1)
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "not_on_roster"

    claim(client, "fb-1", 1)
    accepted = report(client, "fb-1", 1)
    assert accepted.status_code == 201
    quota = client.get("/api/rounds/1/quota").json()
    slot = next(m for m in quota["first_batch"] if m["station_id"] == "fb-1")
    assert slot["status"] == "confirmed"
    assert quota["confirmed_slots"] == 1
    # Before the cutoff slot 2 is still promised to fb-2, so there is no
    # vacancy for the waitlist yet.
    assert quota["reserved_slots"] == 1
    assert quota["free_slots"] == 0


# -- cutoff: expiry judged by hub acceptance time --------------------------

def test_cutoff_expires_noshow_first_batch_and_opens_waitlist(client: TestClient) -> None:
    configure(client, 1, 2, ["fb-1", "fb-2", "wl-1", "wl-2"], cutoff_seconds=1)

    # fb-1 claims and reports in time; fb-2 only claims; wl stations wait.
    claim(client, "fb-1", 1)
    assert report(client, "fb-1", 1).status_code == 201
    claim(client, "fb-2", 1)
    assert claim(client, "wl-1", 1).status_code == 409
    time.sleep(1.05)

    quota = client.get("/api/rounds/1/quota").json()
    assert quota["phase"] == "waitlist"

    # The no-show first-batch station lost its slot and cannot report anymore.
    expired = report(client, "fb-2", 1)
    assert expired.status_code == 403
    assert expired.json()["detail"]["code"] == "quota_cutoff_passed"
    late_claim = claim(client, "fb-2", 1)
    assert late_claim.status_code == 403
    assert late_claim.json()["detail"]["code"] == "quota_cutoff_passed"

    # The confirmed station keeps its slot and an exact replay still works.
    replay = report(client, "fb-1", 1)
    assert replay.status_code == 200
    assert replay.headers["Receipt-Replayed"] == "true"


def test_waitlist_fills_forfeited_slot_and_holds_against_the_cutoff(
    client: TestClient,
) -> None:
    configure(client, 1, 2, ["fb-1", "fb-2", "wl-1"], cutoff_seconds=1)
    claim(client, "fb-1", 1)
    claim(client, "fb-2", 1)
    assert report(client, "fb-1", 1).status_code == 201
    time.sleep(1.05)

    # Claiming after the cutoff forfeits fb-2 and hands slot 2 to wl-1.
    filled = claim(client, "wl-1", 1)
    assert filled.status_code == 200
    assert filled.json()["quota_slot_no"] == 2
    assert filled.json()["quota_cohort"] == "waitlist"

    # A wait-listed station reports against the slot it earned.
    accepted = report(client, "wl-1", 1)
    assert accepted.status_code == 201

    # Only one slot was forfeited, so there is nothing left to take.
    quota = client.get("/api/rounds/1/quota").json()
    assert quota["free_slots"] == 0
    assert quota["confirmed_slots"] == 2
    assert quota["forfeited_slots"] == 1

    # The round can now settle at the 2-station threshold.
    settled = client.post("/api/settle", json={"round_no": 1})
    assert settled.status_code == 200, settled.text
    assert settled.json()["included_stations"] == 2


def test_never_claimed_first_batch_slot_is_forfeited_after_cutoff(
    client: TestClient,
) -> None:
    configure(client, 1, 2, ["fb-1", "fb-2", "wl-1"], cutoff_seconds=1)
    # fb-1 goes through the full flow; fb-2 never even claims.
    claim(client, "fb-1", 1)
    assert report(client, "fb-1", 1).status_code == 201
    time.sleep(1.05)

    quota = client.get("/api/rounds/1/quota").json()
    fb2 = next(m for m in quota["first_batch"] if m["station_id"] == "fb-2")
    assert fb2["status"] == "forfeited"
    assert fb2["slot_no"] is None
    assert quota["free_slots"] == 1

    # The waitlist fills the never-claimed slot.
    filled = claim(client, "wl-1", 1)
    assert filled.status_code == 200
    assert filled.json()["quota_slot_no"] == 2
    assert report(client, "wl-1", 1).status_code == 201


def test_waitlisted_station_without_slot_cannot_report_after_cutoff(
    client: TestClient,
) -> None:
    configure(client, 1, 2, ["fb-1", "fb-2", "wl-1", "wl-2"], cutoff_seconds=1)
    claim(client, "fb-1", 1)
    claim(client, "fb-2", 1)
    assert report(client, "fb-1", 1).status_code == 201
    assert report(client, "fb-2", 1).status_code == 201
    time.sleep(1.05)

    # Nothing was forfeited: both first-batch slots were confirmed.
    denied = claim(client, "wl-1", 1)
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "no_quota_slot"
    denied_report = report(client, "wl-2", 1)
    assert denied_report.status_code == 409
    assert denied_report.json()["detail"]["code"] == "no_quota_slot"


# -- concurrency: the last slot can never be over-issued -------------------

def test_concurrent_waitlist_claims_race_for_the_last_slot(client: TestClient) -> None:
    configure(
        client,
        1,
        slot_count=2,
        roster=["fb-1", "fb-2", "wl-1", "wl-2", "wl-3"],
        cutoff_seconds=1,
    )
    claim(client, "fb-1", 1)
    claim(client, "fb-2", 1)
    assert report(client, "fb-1", 1).status_code == 201
    # fb-2 never reports; both waiters will race for its single vacancy.
    time.sleep(1.05)

    winners: list[str] = []
    losers: list[str] = []
    start = threading.Event()
    lock = threading.Lock()

    def race(station: str) -> None:
        start.wait(timeout=10)
        response = claim(client, station, 1)
        with lock:
            if response.status_code == 200:
                winners.append(station)
            elif response.json()["detail"]["code"] == "no_quota_slot":
                losers.append(station)
            else:  # pragma: no cover - surfaces unexpected failures
                losers.append(f"{station}:{response.status_code}")

    threads = [threading.Thread(target=race, args=(s,)) for s in ("wl-1", "wl-2", "wl-3")]
    for thread in threads:
        thread.start()
    start.set()
    for thread in threads:
        thread.join(timeout=20)

    assert len(winners) == 1, (winners, losers)
    assert len(losers) == 2
    quota = client.get("/api/rounds/1/quota").json()
    used = quota["confirmed_slots"] + quota["held_slots"]
    assert used == 2
    assert quota["free_slots"] == 0
    slot_holders = {
        member["station_id"]: member["slot_no"]
        for member in quota["first_batch"] + quota["waitlist"]
        if member["slot_no"] is not None
    }
    assert set(slot_holders.values()) == {1, 2}
    assert winners[0] in slot_holders

    # The winner reports on the slot; a loser still cannot report.
    assert report(client, winners[0], 1).status_code == 201
    loser_report = report(client, losers[0].split(":")[0], 1)
    assert loser_report.status_code == 409


def test_concurrent_claims_never_exceed_slot_count(client: TestClient) -> None:
    # Three first-batch slots all claimed at the same instant.
    configure(client, 1, 3, ["fb-1", "fb-2", "fb-3", "wl-1"], cutoff_seconds=30)
    start = threading.Event()
    results: dict[str, int] = {}
    lock = threading.Lock()

    def race(station: str) -> None:
        start.wait(timeout=10)
        response = claim(client, station, 1)
        with lock:
            results[station] = response.status_code

    threads = [threading.Thread(target=race, args=(s,)) for s in ("fb-1", "fb-2", "fb-3")]
    for thread in threads:
        thread.start()
    start.set()
    for thread in threads:
        thread.join(timeout=20)

    assert results == {"fb-1": 200, "fb-2": 200, "fb-3": 200}
    quota = client.get("/api/rounds/1/quota").json()
    assert quota["held_slots"] == 3
    assert quota["free_slots"] == 0


# -- failures and restarts do not move slots --------------------------------

def test_settlement_failure_and_retry_keep_quota_state_intact(client: TestClient) -> None:
    configure(client, 1, 2, ["fb-1", "fb-2", "wl-1"], cutoff_seconds=1)
    claim(client, "fb-1", 1)
    claim(client, "fb-2", 1)
    assert report(client, "fb-1", 1).status_code == 201
    time.sleep(1.05)
    assert claim(client, "wl-1", 1).status_code == 200
    assert report(client, "wl-1", 1).status_code == 201

    failed = client.post(
        "/api/settle", json={"round_no": 1, "simulate_failure": True}
    )
    assert failed.status_code == 500
    quota = client.get("/api/rounds/1/quota").json()
    assert quota["confirmed_slots"] == 2
    assert quota["forfeited_slots"] == 1
    assert quota["free_slots"] == 0

    retry = client.post("/api/settle", json={"round_no": 1})
    assert retry.status_code == 200
    assert retry.json()["included_stations"] == 2
    # The following round was not configured and behaves as a normal round.
    assert client.get("/api/rounds/2/quota").status_code == 404
    assert claim(client, "anybody", 2).status_code == 200
    assert report(client, "anybody", 2).status_code == 201


def test_quota_state_survives_restart(settings) -> None:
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
        configure(client, 1, 2, ["fb-1", "fb-2", "wl-1"], cutoff_seconds=1)
        claim(client, "fb-1", 1)
        assert report(client, "fb-1", 1).status_code == 201
        claim(client, "fb-2", 1)
        time.sleep(1.05)
        assert claim(client, "wl-1", 1).status_code == 200

    with build() as client:
        quota = client.get("/api/rounds/1/quota").json()
        assert quota["phase"] == "waitlist"
        assert quota["forfeited_slots"] == 1
        waiter = next(m for m in quota["waitlist"] if m["station_id"] == "wl-1")
        assert waiter["status"] == "held"
        assert waiter["slot_no"] == 2
        # The wait-listed slot earned before the restart still authorizes a report.
        assert report(client, "wl-1", 1).status_code == 201
        # The forfeited first-batch station is still blocked.
        assert report(client, "fb-2", 1).status_code == 403


# -- rounds without a quota are unchanged ----------------------------------

def test_rounds_without_quota_keep_the_open_first_come_behaviour(
    client: TestClient,
) -> None:
    # No configuration on round 1 at all: claiming and reporting stay open.
    response = claim(client, "plant-a", 1)
    assert response.status_code == 200
    assert response.json()["quota_slot_no"] is None
    assert report(client, "plant-a", 1).status_code == 201
    assert report(client, "plant-b", 1).status_code == 201
    assert client.post("/api/settle", json={"round_no": 1}).status_code == 200

    # Round 2 is unconfigured as well.
    assert claim(client, "plant-c", 2).status_code == 200
    assert report(client, "plant-c", 2).status_code == 201


def test_quota_round_rejects_configuration_after_publication(client: TestClient) -> None:
    settle_round(client, 1, ["plant-a", "plant-b"])
    response = configure(client, 1, 2, ["plant-a", "plant-b", "plant-c"])
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "round_already_published"
