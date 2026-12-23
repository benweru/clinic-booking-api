#!/usr/bin/env python3
"""Live concurrency & idempotency demonstration against clinic-booking-api.

Uses only the Python standard library so it can be run directly against a local
server or a deployed Render URL without installing third-party packages.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

NAIROBI_TZ = ZoneInfo("Africa/Nairobi")
HEALTH_POLL_TIMEOUT_SECONDS = 90
HEALTH_POLL_INTERVAL_SECONDS = 2
REQUEST_TIMEOUT_SECONDS = 30


def _http_json(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> tuple[int, dict[str, str], Any]:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)

    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp_headers, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        try:
            body = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            body = {"raw": raw}
        return exc.code, resp_headers, body


def _wait_for_health(base_url: str, timeout_seconds: int = HEALTH_POLL_TIMEOUT_SECONDS) -> None:
    deadline = time.monotonic() + timeout_seconds
    url = f"{base_url}/health"
    last_error: str | None = None
    while time.monotonic() < deadline:
        try:
            status_code, _, body = _http_json("GET", url, timeout=10)
            if status_code == 200 and isinstance(body, dict) and body.get("status") == "ok":
                return
            last_error = f"HTTP {status_code}: {body}"
        except Exception as exc:
            last_error = str(exc)
        time.sleep(HEALTH_POLL_INTERVAL_SECONDS)
    raise RuntimeError(
        f"API at {url} did not become healthy within {timeout_seconds}s (last error: {last_error})"
    )


def _find_available_slot(base_url: str) -> tuple[dict[str, Any], str]:
    status_code, _, doctors = _http_json("GET", f"{base_url}/doctors")
    if status_code != 200 or not isinstance(doctors, list) or not doctors:
        raise RuntimeError(f"Failed to list doctors (HTTP {status_code}): {doctors}")

    tomorrow = datetime.now(NAIROBI_TZ).date() + timedelta(days=1)
    for offset in range(14):
        target_date = (tomorrow + timedelta(days=offset)).isoformat()
        for doctor in doctors:
            doc_id = doctor["id"]
            avail_url = f"{base_url}/doctors/{doc_id}/availability?date={target_date}"
            code, _, avail = _http_json("GET", avail_url)
            if code == 200 and isinstance(avail, dict) and avail.get("slots"):
                return doctor, avail["slots"][0]["start_time"]

    raise RuntimeError("No available slots found across any doctor in the next 14 days")


def _create_demo_patients(base_url: str, run_id: str, count: int) -> list[dict[str, Any]]:
    patients: list[dict[str, Any]] = []
    for i in range(1, count + 1):
        code, _, body = _http_json(
            "POST",
            f"{base_url}/patients",
            payload={
                "name": f"Demo Patient {run_id[:8]}-{i}",
                "email": f"demo-{run_id}-{i}@example.com",
                "phone": f"+254700000{i:03d}",
            },
        )
        if code != 201 or not isinstance(body, dict) or "id" not in body:
            raise RuntimeError(f"Failed to create demo patient #{i} (HTTP {code}): {body}")
        patients.append(body)
    return patients


def run_demo(base_url: str, num_requests: int = 5) -> dict[str, Any]:
    """Execute the live concurrency + idempotency replay demo and clean up bookings."""
    if not 2 <= num_requests <= 20:
        raise ValueError("num_requests must be between 2 and 20")

    base_url = base_url.rstrip("/")
    run_id = uuid.uuid4().hex[:12]

    print(f"Target API: {base_url}")
    print("1. Waiting for /health ...")
    _wait_for_health(base_url)
    print("   API is healthy.")

    print("2. Finding an open slot ...")
    doctor, slot_start = _find_available_slot(base_url)
    print(f"   Selected {doctor['name']} ({doctor['id']}) at {slot_start}")

    print(f"3. Creating {num_requests} temporary demo patients ...")
    patients = _create_demo_patients(base_url, run_id, num_requests)

    created_ids: set[str] = set()
    ambiguous_workers: list[dict[str, Any]] = []
    cleanup_ok = True
    results: list[dict[str, Any]] = []
    replay_result: dict[str, Any] = {}

    try:
        print(
            f"4. Firing {num_requests} simultaneous POST /appointments requests "
            f"with a Barrier({num_requests}) ..."
        )
        barrier = threading.Barrier(num_requests, timeout=30)

        def _book_worker(idx: int, patient: dict[str, Any]) -> dict[str, Any]:
            idem_key = f"demo-{run_id}-req-{idx}"
            payload = {
                "doctor_id": doctor["id"],
                "patient_id": patient["id"],
                "start_time": slot_start,
            }
            barrier.wait()
            t0 = time.perf_counter()
            try:
                code, resp_headers, body = _http_json(
                    "POST",
                    f"{base_url}/appointments",
                    payload=payload,
                    headers={"Idempotency-Key": idem_key},
                )
            except Exception as exc:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                return {
                    "request": idx,
                    "patient_id": patient["id"],
                    "idempotency_key": idem_key,
                    "payload": payload,
                    "status_code": None,
                    "elapsed_ms": elapsed_ms,
                    "request_id": "",
                    "body": None,
                    "error": f"{type(exc).__name__}: {exc}",
                    "ambiguous": True,
                }
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {
                "request": idx,
                "patient_id": patient["id"],
                "idempotency_key": idem_key,
                "payload": payload,
                "status_code": code,
                "elapsed_ms": elapsed_ms,
                "request_id": resp_headers.get("x-request-id", ""),
                "body": body,
                "error": None,
                "ambiguous": False,
            }

        with ThreadPoolExecutor(max_workers=num_requests) as pool:
            submitted = [
                (idx, patient, pool.submit(_book_worker, idx, patient))
                for idx, patient in enumerate(patients, start=1)
            ]
            for idx, patient, future in submitted:
                try:
                    outcome = future.result(timeout=60)
                except Exception as exc:
                    outcome = {
                        "request": idx,
                        "patient_id": patient["id"],
                        "idempotency_key": f"demo-{run_id}-req-{idx}",
                        "payload": {
                            "doctor_id": doctor["id"],
                            "patient_id": patient["id"],
                            "start_time": slot_start,
                        },
                        "status_code": None,
                        "elapsed_ms": 0.0,
                        "request_id": "",
                        "body": None,
                        "error": f"{type(exc).__name__}: {exc}",
                        "ambiguous": True,
                    }
                results.append(outcome)

        for r in results:
            if r["status_code"] == 201 and isinstance(r["body"], dict) and "id" in r["body"]:
                created_ids.add(r["body"]["id"])
            elif r.get("ambiguous"):
                ambiguous_workers.append(r)

        print("\n   Concurrency Results:")
        print(
            f"   {'Req':<5} {'Status':<8} {'Time(ms)':<10} "
            f"{'X-Request-ID':<38} Detail / Appointment ID"
        )
        print("   " + "-" * 95)
        for r in results:
            status_display = str(r["status_code"]) if r["status_code"] is not None else "ERR"
            if r["error"]:
                detail = r["error"]
            elif r["status_code"] == 201 and isinstance(r["body"], dict):
                detail = r["body"].get("id")
            elif isinstance(r["body"], dict):
                detail = r["body"].get("detail")
            else:
                detail = str(r["body"])
            print(
                f"   #{r['request']:<4} {status_display:<8} {r['elapsed_ms']:<10} "
                f"{r['request_id']:<38} {detail}"
            )

        errored = [r for r in results if r["error"] is not None]
        if errored:
            raise RuntimeError(
                f"{len(errored)} concurrent booking worker(s) failed: "
                + "; ".join(f"#{r['request']} ({r['error']})" for r in errored)
            )

        winners = [r for r in results if r["status_code"] == 201]
        conflicts = [r for r in results if r["status_code"] == 409]
        print(
            f"\n   Summary: {len(winners)}x 201 Created, {len(conflicts)}x 409 Conflict "
            f"(expected 1x 201, {num_requests - 1}x 409)"
        )

        if len(winners) != 1 or len(conflicts) != num_requests - 1:
            raise AssertionError(
                f"Expected 1x 201 and {num_requests - 1}x 409, "
                f"got {len(winners)}x 201 and {len(conflicts)}x 409"
            )

        winner = winners[0]
        winner_appt_id = winner["body"]["id"]

        print("\n5. Replaying the winning request with the exact same Idempotency-Key ...")
        replay_code, replay_headers, replay_body = _http_json(
            "POST",
            f"{base_url}/appointments",
            payload={
                "doctor_id": doctor["id"],
                "patient_id": winner["patient_id"],
                "start_time": slot_start,
            },
            headers={"Idempotency-Key": winner["idempotency_key"]},
        )
        replayed_header = replay_headers.get("idempotency-replayed")
        replay_id = replay_body.get("id") if isinstance(replay_body, dict) else None
        replay_result = {
            "status_code": replay_code,
            "idempotency_replayed": replayed_header,
            "appointment_id": replay_id,
            "matches_winner_id": replay_id == winner_appt_id,
        }
        print(
            f"   Replay -> HTTP {replay_code}, Idempotency-Replayed: {replayed_header}, "
            f"appointment.id matches winner: {replay_id == winner_appt_id}"
        )

        if replay_code != 201 or replayed_header != "true" or replay_id != winner_appt_id:
            raise AssertionError(f"Idempotency replay verification failed: {replay_result}")

        return {
            "base_url": base_url,
            "doctor_id": doctor["id"],
            "slot_start": slot_start,
            "num_requests": num_requests,
            "created_count": len(winners),
            "conflict_count": len(conflicts),
            "winner_appointment_id": winner_appt_id,
            "replay": replay_result,
            "cleaned_up_ids": sorted(created_ids),
        }
    finally:
        for worker in ambiguous_workers:
            try:
                rec_code, _, rec_body = _http_json(
                    "POST",
                    f"{base_url}/appointments",
                    payload=worker["payload"],
                    headers={"Idempotency-Key": worker["idempotency_key"]},
                )
                if rec_code == 201 and isinstance(rec_body, dict) and "id" in rec_body:
                    created_ids.add(rec_body["id"])
            except Exception as exc:
                cleanup_ok = False
                print(
                    f"   WARNING: Reconciliation replay failed for worker #{worker['request']}: "
                    f"{type(exc).__name__}: {exc}"
                )

        if created_ids:
            print("\n6. Cleaning up booked appointment(s) via PATCH /appointments/{id}/cancel ...")
            for appt_id in sorted(created_ids):
                try:
                    cancel_code, _, cancel_body = _http_json(
                        "PATCH",
                        f"{base_url}/appointments/{appt_id}/cancel",
                        payload={"reason": "Concurrency demo cleanup"},
                    )
                    if cancel_code != 200:
                        cleanup_ok = False
                        print(
                            f"   WARNING: Failed to cancel {appt_id}: "
                            f"HTTP {cancel_code} {cancel_body}"
                        )
                    else:
                        print(f"   Cancelled appointment {appt_id} (slot freed).")
                except Exception as exc:
                    cleanup_ok = False
                    print(
                        f"   WARNING: Exception cancelling {appt_id}: {type(exc).__name__}: {exc}"
                    )
            print(
                "   Note: temporary demo patients and the cancelled appointment audit row remain "
                "in the database (the API intentionally has no DELETE endpoints)."
            )
        if not cleanup_ok and sys.exc_info()[0] is None:
            raise RuntimeError("Cleanup failed for one or more booked demo appointments")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Demonstrate concurrency safety and idempotency replay against clinic-booking-api."
        )
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("BASE_URL", "http://127.0.0.1:8000"),
        help="Base URL of the running API (default: BASE_URL env or http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--requests",
        type=int,
        default=5,
        help="Number of simultaneous booking requests to fire (2..20, default: 5)",
    )
    args = parser.parse_args(argv)
    if not 2 <= args.requests <= 20:
        parser.error("--requests must be between 2 and 20")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        run_demo(args.base_url, num_requests=args.requests)
        print("\nSUCCESS: Concurrency safety, idempotency replay, and cleanup all verified.")
        return 0
    except Exception as exc:
        print(f"\nFAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
