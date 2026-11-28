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

    print()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed: {FAILURES}")
        return 1
    print("all smoke checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
