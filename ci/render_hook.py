"""Ask Render to deploy an exact image, without ever revealing the deploy hook URL.

The URL contains the key that authorizes deploys. Python's network errors can quote the URL
they failed on, so nothing here prints an exception or a response without removing it first.
"""

import enum
import http.client
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from email.message import Message
from typing import IO
from urllib.parse import parse_qsl, quote, urlsplit

ATTEMPTS = 3
TIMEOUT = 30.0


class Outcome(enum.Enum):
    STARTED = "started"
    QUEUED = "queued"
    REJECTED = "rejected"
    # No clear answer. Render may or may not have accepted the deploy.
    UNCLEAR = "unclear"


@dataclass(frozen=True)
class HookResult:
    outcome: Outcome
    detail: str


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect would send the key to another address, so treat it as an error."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Message,
        newurl: str,
    ) -> None:
        return None


def is_valid(hook_url: str) -> bool:
    try:
        parts = urlsplit(hook_url)
        local = parts.hostname in {"127.0.0.1", "localhost"}
        return bool(
            parts.hostname
            and parts.query
            and (parts.scheme == "https" or (local and parts.scheme == "http"))
            and hook_url.isascii()
            and hook_url.isprintable()
            and " " not in hook_url
        )
    except ValueError:
        return False


def redact(text: str, hook_url: str) -> str:
    parts = urlsplit(hook_url)
    secrets = {hook_url, parts.query, parts.path, parts.path.rsplit("/", 1)[-1]}
    secrets |= {value for _, value in parse_qsl(parts.query)}
    for secret in sorted(filter(None, secrets), key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
    return " ".join(text.split())[:300]


def _call(hook_url: str, image: str) -> HookResult:
    request = urllib.request.Request(f"{hook_url}&imgURL={quote(image, safe='')}", method="POST")
    try:
        with urllib.request.build_opener(_NoRedirects).open(request, timeout=TIMEOUT) as response:
            status = response.status
            body = ""
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            body = redact(exc.read(2000).decode("utf-8", "replace"), hook_url)
        except (OSError, http.client.HTTPException):
            body = ""
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return HookResult(Outcome.UNCLEAR, f"no response ({type(exc).__name__})")

    if status == 200:
        return HookResult(Outcome.STARTED, "HTTP 200: the deploy has started")
    if status == 202:
        return HookResult(Outcome.QUEUED, "HTTP 202: queued behind a deploy already in progress")
    detail = f"HTTP {status}" + (f": {body}" if body else "")
    if status == 429 or status >= 500 or status < 300:
        return HookResult(Outcome.UNCLEAR, detail)
    return HookResult(Outcome.REJECTED, detail)


def trigger_deploy(hook_url: str, image: str, retry_delay: float) -> HookResult:
    """Request the deploy, retrying unclear answers. Asking twice for one digest is harmless."""
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(retry_delay)
        result = _call(hook_url, image)
        if result.outcome is not Outcome.UNCLEAR:
            break
    return result
