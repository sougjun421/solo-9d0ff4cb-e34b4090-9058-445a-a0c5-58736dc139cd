"""Verify the two demo-critical behaviours against a live HTTP server.

The pytest suite uses Starlette's TestClient, which runs the app in-process.
This script talks to a real uvicorn process over TCP so that Docker Compose
startup, the `/docs` examples, and genuine request parallelism are exercised
the same way a reviewer would exercise them.

Usage:
    python tools/smoke_test.py http://127.0.0.1:8000
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
FAILURES: list[str] = []


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict, dict]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, _decode(response.read()), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, _decode(exc.read()), dict(exc.headers)


def _decode(payload: bytes) -> dict:
    if not payload:
        return {}
    try:
        return json.loads(payload)
    except json.JSONDecodeError:
        return {"raw": payload[:200].decode("utf-8", "replace")}


def _header(headers: dict, name: str) -> str | None:
    lowered = name.lower()
    for key, value in headers.items():
        if key.lower() == lowered:
            return value
    return None


def check(label: str, condition: bool, detail: object = "") -> None:
    mark = "ok  " if condition else "FAIL"
    print(f"[{mark}] {label}" + ("" if condition else f"  -> {detail}"))
    if not condition:
        FAILURES.append(label)


def main() -> int:
    status, _, _ = call("GET", "/healthz")
    check("healthz", status == 200, status)
    for path in ("/docs", "/demo/", "/openapi.json"):
        status, _, _ = call("GET", path)
        check(f"GET {path}", status == 200, status)

    status, state, _ = call("GET", "/api/state")
    check("state readable", status == 200, status)
    round_no = state["current_round"]["round_no"]
    base_version = state["current_model"]["version"]
    base_weights = state["current_model"]["weights"]
    dimension = len(base_weights)

    # Pick station names that are unique per run so the script is repeatable
    # against a database that already holds earlier demo traffic.
    stamp = str(int(time.time()))[-6:]
    stations = [f"smoke-{stamp}-a", f"smoke-{stamp}-b", f"smoke-{stamp}-c"]

    status, claimed, _ = call("POST", "/api/claim", {"station_id": stations[0]})
    check(
        "claim returns open round + base weights",
        status == 200
        and claimed["round_no"] == round_no
        and claimed["base_model_version"] == base_version
        and claimed["accepting_reports"] is True,
        claimed,
    )

    delta_a = [0.2] + [0.0] * (dimension - 1)
    status, receipt_a, _ = call(
        "POST",
        "/api/reports",
        {
            "station_id": stations[0],
            "round_no": round_no,
            "sample_count": 100,
            "delta": delta_a,
        },
    )
    check("first report accepted (201)", status == 201, (status, receipt_a))

    status, replay, headers = call(
        "POST",
        "/api/reports",
        {
            "station_id": stations[0],
            "round_no": round_no,
            "sample_count": 100,
            "delta": delta_a,
        },
    )
    check(
        "identical retransmission returns the original receipt",
        status == 200 and replay == receipt_a and _header(headers, "Receipt-Replayed") == "true",
        (status, replay, receipt_a),
    )

    status, conflict, _ = call(
        "POST",
        "/api/reports",
        {
            "station_id": stations[0],
            "round_no": round_no,
            "sample_count": 101,
            "delta": delta_a,
        },
    )
    check(
        "different second report rejected (409 duplicate_report)",
        status == 409 and conflict["detail"]["code"] == "duplicate_report",
        (status, conflict),
    )

    status, _, _ = call("POST", "/api/settle", {"round_no": round_no})
    check(
        "settlement blocked below the 2-station minimum",
        status == 409,
        status,
    )

    call("POST", "/api/claim", {"station_id": stations[1]})
    status, _, _ = call(
        "POST",
        "/api/reports",
        {
            "station_id": stations[1],
            "round_no": round_no,
            "sample_count": 300,
            "delta": [0.0, 0.1] + [0.0] * (dimension - 2),
        },
    )
    check("second station report accepted", status == 201, status)

    outcome: dict = {}

    def settle() -> None:
        outcome["result"] = call(
            "POST",
            "/api/settle",
            {"round_no": round_no, "aggregation_delay_seconds": 5},
        )

    worker = threading.Thread(target=settle)
    worker.start()
    time.sleep(1.2)

    status, _, _ = call("GET", "/api/state")
    check("service responsive while merging", status == 200, status)

    call("POST", "/api/claim", {"station_id": stations[2]})
    delta_c = [0.0] * (dimension - 1) + [0.9]
    status, receipt_c, _ = call(
        "POST",
        "/api/reports",
        {
            "station_id": stations[2],
            "round_no": round_no,
            "sample_count": 600,
            "delta": delta_c,
        },
    )
    check("report accepted while merging", status == 201, (status, receipt_c))

    worker.join(timeout=30)
    status, settled, _ = outcome.get("result", (0, {}, {}))
    check(
        "settlement published after merge",
        status == 200
        and settled["status"] == "succeeded"
        and settled["included_stations"] == 3
        and settled["included_samples"] == 1000
        and settled["late_reports_included"] == 1,
        (status, settled),
    )

    status, state, _ = call("GET", "/api/state")
    weights = state["current_model"]["weights"]
    expected = [
        base + contribution / 1000
        for base, contribution in zip(
            base_weights, [0.2 * 100, 0.1 * 300, 0.9 * 600], strict=True
        )
    ]
    check(
        "sample-weighted merge matches the expected vector",
        all(abs(actual - want) < 1e-9 for actual, want in zip(weights, expected, strict=True)),
        {"got": weights, "want": expected},
    )
    check(
        "new round opened at the new model version",
        state["current_round"]["round_no"] == round_no + 1
        and state["current_round"]["base_model_version"] == state["current_model"]["version"],
        state["current_round"],
    )
    check(
        "old round closed",
        [r for r in state["rounds"] if r["round_no"] == round_no][0]["status"] == "published",
        state["rounds"],
    )

    status, late_new, _ = call(
        "POST",
        "/api/reports",
        {
            "station_id": f"smoke-{stamp}-d",
            "round_no": round_no,
            "sample_count": 5,
            "delta": [0.0] * dimension,
        },
    )
    check(
        "old round now rejects new reports (409 round_closed)",
        status == 409 and late_new["detail"]["code"] == "round_closed",
        (status, late_new),
    )

    status, replay_after, _ = call(
        "POST",
        "/api/reports",
        {
            "station_id": stations[0],
            "round_no": round_no,
            "sample_count": 100,
            "delta": delta_a,
        },
    )
    check(
        "original receipt still replayable after publication",
        status == 200 and replay_after == receipt_a,
        (status, replay_after),
    )

    # Failure injection: round is at least 2 stations deep only after reports,
    # so submit two and then force a failure.
    call("POST", "/api/claim", {"station_id": stations[0]})
    call("POST", "/api/claim", {"station_id": stations[1]})
    for station in stations[:2]:
        call(
            "POST",
            "/api/reports",
            {
                "station_id": station,
                "round_no": round_no + 1,
                "sample_count": 10,
                "delta": [0.05] * dimension,
            },
        )
    status, state_before, _ = call("GET", "/api/state")
    status, failed, _ = call(
        "POST", "/api/settle", {"round_no": round_no + 1, "simulate_failure": True}
    )
    check(
        "failure injection surfaces as an error",
        status == 500 and failed["detail"]["code"] == "simulated_failure",
        (status, failed),
    )
    status, state_after, _ = call("GET", "/api/state")
    check(
        "failed settlement kept the live model and open round",
        state_after["current_model"] == state_before["current_model"]
        and state_after["current_round"] == state_before["current_round"],
        state_after,
    )
    status, reports, _ = call("GET", f"/api/rounds/{round_no + 1}/reports")
    check("reports survived the failure", status == 200 and len(reports) == 2, reports)

    status, retry, _ = call("POST", "/api/settle", {"round_no": round_no + 1})
    check(
        "retry after failure succeeds",
        status == 200 and retry["status"] == "succeeded",
        (status, retry),
    )
    status, attempts, _ = call("GET", f"/api/rounds/{round_no + 1}/settlements")
    check(
        "attempt history records failed then succeeded",
        [item["status"] for item in attempts] == ["failed", "succeeded"],
        attempts,
    )

    # -- Quota round: reserved slots, priority cutoff and waitlist fill ----
    # Everything so far ran on rounds without a quota; the newly opened round
    # gets one, exercising the whole feature over real TCP.
    from datetime import datetime, timedelta, timezone

    status, state, _ = call("GET", "/api/state")
    q_round = state["current_round"]["round_no"]
    cutoff = (
        (datetime.now(timezone.utc) + timedelta(seconds=1))
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )
    q_stations = [f"q-{stamp}-fb1", f"q-{stamp}-fb2", f"q-{stamp}-w1", f"q-{stamp}-w2"]
    status, quota, _ = call(
        "POST",
        f"/api/rounds/{q_round}/quota",
        {"slot_count": 2, "cutoff_at": cutoff, "roster": q_stations},
    )
    check(
        "quota configured: 2 first-batch slots, 2 wait-listed",
        status == 201
        and [m["station_id"] for m in quota["first_batch"]] == q_stations[:2]
        and [m["station_id"] for m in quota["waitlist"]] == q_stations[2:]
        and quota["phase"] == "priority"
        and quota["reserved_slots"] == 2,
        (status, quota),
    )

    status, double_config, _ = call(
        "POST",
        f"/api/rounds/{q_round}/quota",
        {"slot_count": 2, "cutoff_at": cutoff, "roster": q_stations},
    )
    check(
        "a second quota configuration is refused (409)",
        status == 409 and double_config["detail"]["code"] == "quota_already_configured",
        (status, double_config),
    )

    status, early_waiter, _ = call("POST", "/api/claim", {"station_id": q_stations[2]})
    check(
        "waitlist cannot claim before the cutoff",
        status == 409 and early_waiter["detail"]["code"] == "quota_priority_phase",
        (status, early_waiter),
    )
    status, outsider, _ = call("POST", "/api/claim", {"station_id": f"q-{stamp}-x"})
    check(
        "stations off the roster cannot claim",
        status == 403 and outsider["detail"]["code"] == "not_on_roster",
        (status, outsider),
    )

    # fb1 claims and reports in time; fb2 only claims and stays a no-show.
    status, claim1, _ = call("POST", "/api/claim", {"station_id": q_stations[0]})
    check(
        "first-batch claim reserves slot 1",
        status == 200 and claim1["quota_slot_no"] == 1 and claim1["quota_cohort"] == "first_batch",
        (status, claim1),
    )
    status, _, _ = call(
        "POST",
        "/api/reports",
        {
            "station_id": q_stations[0],
            "round_no": q_round,
            "sample_count": 100,
            "delta": [0.1] * dimension,
        },
    )
    check("first-batch report accepted before cutoff", status == 201, status)
    status, claim2, _ = call("POST", "/api/claim", {"station_id": q_stations[1]})
    check("first-batch no-show claims slot 2", status == 200 and claim2["quota_slot_no"] == 2, claim2)

    time.sleep(1.1)  # cross the priority cutoff (hub acceptance time decides)

    status, noshow_report, _ = call(
        "POST",
        "/api/reports",
        {
            "station_id": q_stations[1],
            "round_no": q_round,
            "sample_count": 50,
            "delta": [0.2] * dimension,
        },
    )
    check(
        "no-show first-batch report after cutoff is rejected",
        status == 403 and noshow_report["detail"]["code"] == "quota_cutoff_passed",
        (status, noshow_report),
    )
    status, noshow_claim, _ = call("POST", "/api/claim", {"station_id": q_stations[1]})
    check(
        "forfeited first-batch station cannot re-claim",
        status == 403 and noshow_claim["detail"]["code"] == "quota_cutoff_passed",
        (status, noshow_claim),
    )

    # Two wait-listed stations race for the single forfeited slot.
    race: dict = {}

    def waitlist_claim(station: str) -> None:
        race[station] = call("POST", "/api/claim", {"station_id": station})

    workers = [
        threading.Thread(target=waitlist_claim, args=(q_stations[2],)),
        threading.Thread(target=waitlist_claim, args=(q_stations[3],)),
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=20)
    winners = [station for station, (code, body, _) in race.items() if code == 200]
    losers = [
        station
        for station, (code, body, _) in race.items()
        if code == 409 and body["detail"]["code"] == "no_quota_slot"
    ]
    check(
        "concurrent waitlist claims: exactly one wins the last slot",
        len(winners) == 1 and len(losers) == 1,
        {station: result[0] for station, result in race.items()},
    )

    status, quota, _ = call("GET", f"/api/rounds/{q_round}/quota")
    check(
        "quota view shows one confirmed, one forfeited and no free slot",
        status == 200
        and quota["phase"] == "waitlist"
        and quota["confirmed_slots"] == 1
        and quota["forfeited_slots"] == 1
        and quota["free_slots"] == 0,
        quota,
    )

    status, winner_receipt, _ = call(
        "POST",
        "/api/reports",
        {
            "station_id": winners[0],
            "round_no": q_round,
            "sample_count": 200,
            "delta": [0.05] * dimension,
        },
    )
    check("waitlist winner reports against the earned slot", status == 201, (status, winner_receipt))
    status, loser_report, _ = call(
        "POST",
        "/api/reports",
        {
            "station_id": losers[0],
            "round_no": q_round,
            "sample_count": 200,
            "delta": [0.05] * dimension,
        },
    )
    check(
        "waitlist loser cannot report without a slot",
        status == 409 and loser_report["detail"]["code"] == "no_quota_slot",
        (status, loser_report),
    )

    status, settled_quota, _ = call("POST", "/api/settle", {"round_no": q_round})
    check(
        "quota round settles with the two slot-holding stations",
        status == 200 and settled_quota["included_stations"] == 2,
        (status, settled_quota),
    )

    print()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed: {FAILURES}")
        return 1
    print("all smoke checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
