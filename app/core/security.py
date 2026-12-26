"""HTTP hardening: security headers, same-origin defense, login rate-limiting.

Applied once here so it covers every route. The lockout matters most of anything
generic for this app: a single internet-exposed admin account is the textbook
brute-force target. The strict CSP is affordable because the app ships no inline
scripts/styles and serves posters locally (`img-src 'self'`, Step 16).
"""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

CSP = (
    "default-src 'self'; "
    "img-src 'self'; "
    "style-src 'self'; "
    "script-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)
HSTS = "max-age=63072000; includeSubDomains"
# Nothing in this app uses a device or browser feature, so every one a page could ask for
# is switched off, for the page and for anything it might ever embed.
PERMISSIONS_POLICY = (
    "accelerometer=(), camera=(), display-capture=(), geolocation=(), gyroscope=(), "
    "magnetometer=(), microphone=(), payment=(), usb=()"
)
# Every script, style and image is served from this origin (the poster cache exists for
# that), so the page can refuse to be opened, embedded or read by any other one.
SAME_ORIGIN = "same-origin"
EMBEDDER_POLICY = "require-corp"
NO_STORE = "no-store"
# What a browser may keep: versioned static files and cached posters. Everything else is a
# page, a redirect, JSON or a download, each of which can carry a signed-in person's data
# or a CSRF token, and none of which should be replayed from a cache or a shared proxy.
CACHEABLE_CONTENT_TYPES = (
    "image/", "text/css", "text/javascript", "application/javascript", "font/",
)
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_WINDOW_SECONDS = 300
DEFAULT_LOCK_SECONDS = 900
# The largest body an ordinary form may send. Every form here is a handful of short fields;
# the one file upload gets its own allowance where the guard is installed.
MAX_REQUEST_BODY_BYTES = 64 * 1024
CONTENT_LENGTH_HEADER = b"content-length"
BODY_TOO_LARGE_STATUS = 413
BODY_TOO_LARGE_MESSAGE = "request body too large"
# Opportunistically garbage-collect expired limiter entries once a map grows past this,
# so distinct client IPs can't accumulate unboundedly in a long-lived process.
MAX_TRACKED_KEYS = 1000


def _is_https(request: Request) -> bool:
    # request.url.scheme reflects X-Forwarded-Proto when uvicorn runs --proxy-headers.
    return request.url.scheme == "https"


def _acceptable_hosts(request: Request) -> set[str]:
    """Hosts a same-origin request may legitimately carry.

    Behind a reverse proxy (BoxMedia's intended deployment) the browser's Origin is
    the PUBLIC host, while the container's own Host header is the backend address.
    Proxies convey the original host via X-Forwarded-Host, so we accept that too.
    Spoofing X-Forwarded-Host does not help a CSRF attacker: the SameSite=Strict
    session cookie is never sent cross-site, so this stays defense-in-depth.
    """
    hosts: set[str] = set()
    direct = request.headers.get("host")
    if direct:
        hosts.add(direct)
    forwarded = request.headers.get("x-forwarded-host")
    if forwarded:
        for candidate in forwarded.split(","):
            trimmed = candidate.strip()
            if trimmed:
                hosts.add(trimmed)
    return hosts


def _origin_matches_host(request: Request) -> bool:
    origin = request.headers.get("origin")
    if origin is None or origin == "null":
        # A missing Origin, or an opaque "null" Origin (browsers send "null" for
        # sandboxed/privacy contexts), can't be matched to a host. The SameSite=Strict
        # session cookie is the primary CSRF defense — a real cross-site POST never
        # carries the cookie — so allow these and rely on that. A present, concrete
        # Origin (e.g. https://evil.example) is still required to match.
        return True
    return urlparse(origin).netloc in _acceptable_hosts(request)


def csrf_token_for(session_secret: str, session_id: str) -> str:
    """A per-session CSRF token: HMAC-SHA256 of the session id under the app secret.

    Derived, not stored — no server-side token table to keep in sync with sessions, and
    the value changes with every new session. This is what `BM_SESSION_SECRET` is for.
    """
    return hmac.new(
        session_secret.encode("utf-8"), session_id.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def csrf_valid(session_secret: str, session_id: str | None, supplied: str | None) -> bool:
    """Constant-time check of a submitted token against the session's expected one."""
    if not session_id or not supplied:
        return False
    return hmac.compare_digest(csrf_token_for(session_secret, session_id), supplied)


class _BodyTooLargeError(Exception):
    """A streamed body went past its limit — raised out of `receive` to stop the app reading."""


def _declared_length(scope: Scope) -> int | None:
    for name, value in scope["headers"]:
        if name == CONTENT_LENGTH_HEADER:
            return int(value) if value.isdigit() else None
    return None


class BodySizeLimit:
    """Refuse a request body past its route's limit before the app has parsed any of it.

    Without it an anonymous POST /login carrying a file part was spooled whole into TMPDIR,
    which is the data volume: one held-open connection filled it, and every write the app
    makes failed until the connection closed. A declared length is refused at once; a
    chunked body is counted as it arrives and cut off at the limit.

    Pure ASGI rather than `@app.middleware`: only this can replace the `receive` the app
    reads its body from.
    """

    def __init__(self, app: ASGIApp, *, default_limit: int, limits_by_path: dict[str, int]) -> None:
        self.app = app
        self._default_limit = default_limit
        self._limits_by_path = limits_by_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self._limits_by_path.get(scope["path"], self._default_limit)
        declared = _declared_length(scope)
        if declared is not None and declared > limit:
            await _refuse_body(scope, receive, send)
            return
        received = 0
        response_started = False

        async def counted_receive() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                raise _BodyTooLargeError
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            response_started = response_started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, counted_receive, tracked_send)
        except _BodyTooLargeError:
            # Usually unreachable: the form parser turns any read failure into its own 400,
            # which has already started the response. Either way nothing past the limit was read.
            if not response_started:
                await _refuse_body(scope, receive, send)


async def _refuse_body(scope: Scope, receive: Receive, send: Send) -> None:
    response = PlainTextResponse(BODY_TOO_LARGE_MESSAGE, status_code=BODY_TOO_LARGE_STATUS)
    await response(scope, receive, send)


def install(app: FastAPI) -> None:
    """Register the hardening middleware. Runs outermost (added after the gate)."""

    @app.middleware("http")
    async def harden(request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.method in MUTATING_METHODS and not _origin_matches_host(request):
            return PlainTextResponse("cross-origin request rejected", status_code=403)

        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = PERMISSIONS_POLICY
        response.headers["Cross-Origin-Opener-Policy"] = SAME_ORIGIN
        response.headers["Cross-Origin-Resource-Policy"] = SAME_ORIGIN
        response.headers["Cross-Origin-Embedder-Policy"] = EMBEDDER_POLICY
        if not response.headers.get("content-type", "").startswith(CACHEABLE_CONTENT_TYPES):
            response.headers.setdefault("Cache-Control", NO_STORE)
        if _is_https(request):
            response.headers["Strict-Transport-Security"] = HSTS
        return response


def _still_ahead(deadlines: dict[str, float], now: float) -> dict[str, float]:
    return {key: until for key, until in deadlines.items() if until > now}


class LoginRateLimiter:
    """In-memory fixed-window limiter with lockout, keyed by client IP.

    ponytail: in-memory + single-process. Behind multiple workers each has its own
    counters; move to a shared /data-backed store only if BoxMedia ever runs
    multi-worker (it does not by default).
    """

    def __init__(
        self,
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        window_seconds: int = DEFAULT_WINDOW_SECONDS,
        lock_seconds: int = DEFAULT_LOCK_SECONDS,
    ) -> None:
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._lock_seconds = lock_seconds
        self._failures: dict[str, tuple[int, float]] = {}
        self._locked_until: dict[str, float] = {}
        # Attempts claimed and not yet returned. An entry lives only while a request is in
        # its password check, so this map cannot grow past the number of requests in flight.
        self._in_flight: dict[str, int] = {}
        # Until when a key's refusals have already been reported. A refusal costs the client
        # nothing, so one audit line each let a locked-out address write without limit.
        self._refusal_reported_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def _now(self) -> float:
        return time.monotonic()

    def _locked(self, key: str, now: float) -> bool:
        """Whether `key` is locked out, dropping a lock that has run out. Caller holds the lock."""
        until = self._locked_until.get(key)
        if until is None:
            return False
        if until > now:
            return True
        del self._locked_until[key]
        return False

    def _failures_in_window(self, key: str, now: float) -> int:
        count, window_start = self._failures.get(key, (0, now))
        return 0 if now - window_start > self._window_seconds else count

    def begin_attempt(self, key: str) -> bool:
        """Claim one attempt for `key`, or refuse it. Every claim goes back via `end_attempt`.

        Refused while locked out, and while the failures so far plus the attempts already in
        flight reach the limit. Checking the lock and recording the failure are an Argon2
        verification apart, so a burst sent at once used to pass the check together: thirty
        guesses against a limit of five.
        """
        with self._lock:
            now = self._now()
            if self._locked(key, now):
                return False
            in_flight = self._in_flight.get(key, 0)
            if self._failures_in_window(key, now) + in_flight >= self._max_attempts:
                return False
            self._in_flight[key] = in_flight + 1
            return True

    def end_attempt(self, key: str) -> None:
        """Return a claim. Call it after `record_failure`, so the failure is counted before
        the claim stops being: the other order leaves a moment where neither is."""
        with self._lock:
            remaining = self._in_flight.get(key, 0) - 1
            if remaining > 0:
                self._in_flight[key] = remaining
                return
            self._in_flight.pop(key, None)

    def claim_refusal_report(self, key: str) -> bool:
        """Whether a refused attempt from `key` should be reported. True once per lockout
        period, counting the report `record_failure` asks for when it locks the key."""
        with self._lock:
            now = self._now()
            if self._refusal_reported_until.get(key, now) > now:
                return False
            if len(self._refusal_reported_until) > MAX_TRACKED_KEYS:
                self._refusal_reported_until = _still_ahead(self._refusal_reported_until, now)
            self._refusal_reported_until[key] = now + self._lock_seconds
            return True

    def record_failure(self, key: str) -> bool:
        """Record a failed attempt. Returns True if the key is now locked out."""
        with self._lock:
            now = self._now()
            # Opportunistic GC: entries are otherwise only dropped when their own key is
            # re-read, so distinct IPs would pile up forever. Purge expired ones whenever
            # a map outgrows MAX_TRACKED_KEYS.
            if len(self._failures) > MAX_TRACKED_KEYS:
                self._failures = {
                    tracked_key: value
                    for tracked_key, value in self._failures.items()
                    if now - value[1] <= self._window_seconds
                }
            if len(self._locked_until) > MAX_TRACKED_KEYS:
                self._locked_until = _still_ahead(self._locked_until, now)
            count, window_start = self._failures.get(key, (0, now))
            if now - window_start > self._window_seconds:
                count, window_start = 0, now
            count += 1
            self._failures[key] = (count, window_start)
            if count >= self._max_attempts:
                self._locked_until[key] = now + self._lock_seconds
                self._refusal_reported_until[key] = now + self._lock_seconds
                self._failures.pop(key, None)
                return True
            return False

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)
            self._refusal_reported_until.pop(key, None)
