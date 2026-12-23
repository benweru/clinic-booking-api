"""Read-only checks against the live API. Nothing here may send anything but a GET."""

import http.client
import json
import time
import urllib.request
from collections.abc import Callable
from typing import Any
from uuid import UUID

# A sleeping free Render service holds the first request for about a minute while it starts.
REQUEST_TIMEOUT = 75.0
DOCTOR_FIELDS = {"id", "name", "specialty", "working_hours"}
EXPECTED_PATHS = {"/version", "/doctors", "/doctors/{doctor_id}/availability", "/appointments"}


class CheckFailed(Exception):
    pass


def get_json(base_url: str, path: str, deadline: float) -> Any:
    timeout = min(REQUEST_TIMEOUT, max(1.0, deadline - time.monotonic()))
    try:
        with urllib.request.urlopen(f"{base_url}{path}", timeout=timeout) as response:
            if response.status != 200:
                raise CheckFailed(f"GET {path} returned HTTP {response.status}")
            return json.load(response)
    except ValueError:
        raise CheckFailed(f"GET {path} did not return JSON") from None
    except (OSError, http.client.HTTPException) as exc:
        # Includes HTTPError, so 502 and 503 while an instance starts end up here too.
        raise CheckFailed(f"GET {path} failed: {exc}") from None


def live_commit(base_url: str, deadline: float) -> str:
    body = get_json(base_url, "/version", deadline)
    if not isinstance(body, dict) or not isinstance(body.get("commit"), str):
        raise CheckFailed("GET /version did not return a commit")
    return str(body["commit"])


def wait_for_commit(
    base_url: str, wanted: str | None, seconds: float, interval: float
) -> tuple[bool, str]:
    """Poll /version until it reports `wanted`, or any commit at all if `wanted` is None.

    Returns whether that happened, and the last commit or error seen. Errors are expected while
    a service wakes up or switches version, so they only count once the time is up.
    """
    started = time.monotonic()
    deadline = started + seconds
    seen = ""
    while True:
        try:
            now = live_commit(base_url, deadline)
            done = wanted is None or now == wanted
        except CheckFailed as exc:
            now, done = str(exc), False
        if now != seen:
            print(f"  [{time.monotonic() - started:4.0f}s] /version: {now}", flush=True)
            seen = now
        if done:
            return True, seen
        if time.monotonic() + interval >= deadline:
            return False, seen
        time.sleep(interval)


def _check_ready(body: Any) -> None:
    if body != {"status": "ready", "database": "ok"}:
        raise CheckFailed(f"/health/ready returned {body!r}")


def _check_doctors(body: Any) -> None:
    if not isinstance(body, list) or not body:
        raise CheckFailed("/doctors is not a non-empty list")
    for doctor in body:
        if not isinstance(doctor, dict) or not doctor.keys() >= DOCTOR_FIELDS:
            raise CheckFailed(f"/doctors has an entry without {sorted(DOCTOR_FIELDS)}")
        try:
            UUID(doctor["id"])
        except (ValueError, TypeError, AttributeError):
            raise CheckFailed("/doctors has an entry whose id is not a UUID") from None
        texts = (doctor["name"], doctor["specialty"])
        if not all(isinstance(text, str) and text for text in texts):
            raise CheckFailed("/doctors has an entry with an empty name or specialty")
        if not isinstance(doctor["working_hours"], list):
            raise CheckFailed("/doctors has an entry whose working_hours is not a list")


def _check_openapi(body: Any) -> None:
    if not isinstance(body, dict) or not isinstance(body.get("paths"), dict):
        raise CheckFailed("/openapi.json is not an OpenAPI document")
    if missing := EXPECTED_PATHS - body["paths"].keys():
        raise CheckFailed(f"/openapi.json is missing {sorted(missing)}")


SMOKE_TESTS: tuple[tuple[str, Callable[[Any], None]], ...] = (
    ("/health/ready", _check_ready),
    ("/doctors", _check_doctors),
    ("/openapi.json", _check_openapi),
)


def smoke_test(base_url: str, commit: str, seconds: float, interval: float) -> str | None:
    """Return None if every check passes, otherwise the first problem that did not clear up.

    Checks are retried because the database may be waking up as well. /version is read again
    at the end, so a release that went live and then fell over does not pass.
    """
    deadline = time.monotonic() + seconds

    def check_version(body: Any) -> None:
        if not isinstance(body, dict) or body.get("commit") != commit:
            raise CheckFailed(f"/version changed to {body!r} during the smoke tests")

    for path, check in (*SMOKE_TESTS, ("/version", check_version)):
        while True:
            try:
                check(get_json(base_url, path, deadline))
                print(f"  ok: GET {path}", flush=True)
                break
            except CheckFailed as exc:
                if time.monotonic() + interval >= deadline:
                    return str(exc)
                time.sleep(interval)
    return None
