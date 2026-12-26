"""Step 21 integration test: headers on all routes, lockout, cross-origin rejection."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.conftest import ACTIVE_PASSWORD, AppHarness, build_harness


def test_security_headers_present(harness: AppHarness) -> None:
    response = harness.client.get("/login")
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"


def test_browser_features_and_cross_origin_access_are_switched_off(harness: AppHarness) -> None:
    response = harness.client.get("/login")
    assert "camera=()" in response.headers["permissions-policy"]
    assert response.headers["cross-origin-opener-policy"] == "same-origin"
    assert response.headers["cross-origin-resource-policy"] == "same-origin"
    assert response.headers["cross-origin-embedder-policy"] == "require-corp"


def test_pages_and_redirects_are_never_stored_but_static_files_may_be(
    harness: AppHarness,
) -> None:
    """The sign-in page carries a CSRF token and every other page a signed-in person's
    data. A versioned stylesheet is the one kind of thing worth a browser keeping."""
    assert harness.client.get("/login").headers["cache-control"] == "no-store"
    redirect = harness.client.get("/library", follow_redirects=False)
    assert redirect.headers["cache-control"] == "no-store"
    harness.activate()
    assert harness.client.get("/library").headers["cache-control"] == "no-store"
    stylesheet = harness.client.get("/static/css/app.css")
    assert stylesheet.status_code == 200
    assert stylesheet.headers.get("cache-control") != "no-store"


def test_headers_on_redirects_too(harness: AppHarness) -> None:
    # An unauthenticated protected route 303s — headers must still be applied.
    response = harness.client.get("/library", follow_redirects=False)
    assert response.status_code == 303
    assert "content-security-policy" in response.headers


def test_login_lockout_after_five_failures(harness: AppHarness) -> None:
    for _ in range(5):
        harness.client.post(
            "/login", data={"username": "admin", "password": "wrong"}, follow_redirects=False
        )
    locked = harness.client.post(
        "/login", data={"username": "admin", "password": "wrong"}, follow_redirects=False
    )
    assert locked.status_code == 429
    assert "login_locked" in "\n".join(harness.audit_lines())
    # Even the correct password is refused while locked.
    still_locked = harness.client.post(
        "/login",
        data={"username": "admin", "password": harness.bootstrap_password},
        follow_redirects=False,
    )
    assert still_locked.status_code == 429


def test_a_locked_out_client_cannot_flood_the_audit_log(harness: AppHarness) -> None:
    """Every refused request used to write a line, at no cost to the sender: enough of them
    rotated the security history away and pushed the failures out of the sign-in notice."""
    wrong = {"username": "admin", "password": "wrong"}
    for _ in range(5):
        harness.client.post("/login", data=wrong, follow_redirects=False)
    lines_when_locked = len(harness.audit_lines())

    refused = [
        harness.client.post("/login", data=wrong, follow_redirects=False).status_code
        for _ in range(40)
    ]

    assert refused == [429] * 40
    assert len(harness.audit_lines()) == lines_when_locked
    assert "\n".join(harness.audit_lines()).count("login_locked") == 1


def test_a_burst_of_guesses_gets_no_more_tries_than_the_limit(tmp_path) -> None:  # noqa: ANN001
    """Sent at once, every guess used to pass the lockout check before any had failed:
    thirty were verified against a limit of five."""
    limit, burst = 3, 12
    harness = build_harness(tmp_path, login_max_attempts=limit)

    def guess(_: int) -> int:
        return harness.client.post(
            "/login", data={"username": "admin", "password": "wrong"}, follow_redirects=False
        ).status_code

    with ThreadPoolExecutor(max_workers=burst) as pool:
        codes = sorted(pool.map(guess, range(burst)))

    assert codes.count(401) <= limit
    assert codes.count(429) >= burst - limit
    assert "\n".join(harness.audit_lines()).count("login_failure") <= limit


def test_cross_origin_post_rejected(harness: AppHarness) -> None:
    response = harness.client.post(
        "/login",
        data={"username": "admin", "password": "x"},
        headers={"origin": "http://evil.example"},
        follow_redirects=False,
    )
    assert response.status_code == 403


def test_same_origin_post_allowed(harness: AppHarness) -> None:
    # Origin matching the Host header passes the same-origin check.
    response = harness.client.post(
        "/login",
        data={"username": "admin", "password": "wrong"},
        headers={"origin": "http://testserver"},
        follow_redirects=False,
    )
    assert response.status_code == 401  # reached the handler (bad password), not 403


def test_opaque_null_origin_allowed(harness: AppHarness) -> None:
    # Browsers send Origin: null in sandboxed/privacy contexts; it must not be blocked
    # (SameSite=Strict is the real CSRF defense). Reaches the handler, not a 403.
    response = harness.client.post(
        "/login",
        data={"username": "admin", "password": "wrong"},
        headers={"origin": "null"},
        follow_redirects=False,
    )
    assert response.status_code == 401


def test_forwarded_host_origin_allowed(harness: AppHarness) -> None:
    # Behind a reverse proxy the browser Origin is the public host; the container's
    # Host is the backend. Origin matching X-Forwarded-Host must be accepted.
    response = harness.client.post(
        "/login",
        data={"username": "admin", "password": "wrong"},
        headers={
            "origin": "https://boxmedia.example.com",
            "x-forwarded-host": "boxmedia.example.com",
        },
        follow_redirects=False,
    )
    assert response.status_code == 401


def test_mutating_post_without_csrf_token_is_rejected(harness: AppHarness) -> None:
    # `.request` bypasses the harness client's automatic token injection, simulating a
    # forged cross-site POST that rides the session cookie.
    harness.activate()
    response = harness.client.request(
        "POST", "/settings/backups/create", data={}, follow_redirects=False
    )
    assert response.status_code == 403
    assert harness.client.app.state.backups.list_backups() == []  # nothing happened


def test_mutating_post_with_csrf_token_succeeds(harness: AppHarness) -> None:
    harness.activate()
    # Scrape the token out of the rendered page exactly as a browser would submit it.
    page = harness.client.get("/settings")
    token = re.search(r'name="csrf_token" value="([0-9a-f]{64})"', page.text).group(1)
    response = harness.client.request(
        "POST", "/settings/backups/create", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    assert len(harness.client.app.state.backups.list_backups()) == 1


def test_null_origin_no_longer_bypasses_csrf(harness: AppHarness) -> None:
    # The Origin: null allowance (sandboxed browsers) is no longer a free pass: without
    # the per-session token the request is refused.
    harness.activate()
    response = harness.client.request(
        "POST",
        "/reports/report-does-not-exist/delete",
        data={},
        headers={"Origin": "null"},
        follow_redirects=False,
    )
    assert response.status_code == 403


def test_forged_csrf_token_is_rejected(harness: AppHarness) -> None:
    harness.activate()
    response = harness.client.request(
        "POST", "/settings/backups/create", data={"csrf_token": "0" * 64},
        follow_redirects=False,
    )
    assert response.status_code == 403


def test_login_is_exempt_from_csrf(harness: AppHarness) -> None:
    # No session exists yet, so there is no token to bind to; login keeps the Origin
    # check and the rate limiter as its defenses.
    response = harness.client.request(
        "POST",
        "/login",
        data={"username": "admin", "password": harness.bootstrap_password},
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_lockout_threshold_follows_configuration(tmp_path) -> None:
    # BM_LOGIN_MAX_ATTEMPTS=2 must lock on the second failure, not the built-in fifth.
    harness = build_harness(tmp_path, login_max_attempts=2)
    first = harness.client.post(
        "/login", data={"username": "admin", "password": "wrong"}, follow_redirects=False
    )
    assert first.status_code == 401  # rejected, not yet locked
    second = harness.client.post(
        "/login", data={"username": "admin", "password": "wrong"}, follow_redirects=False
    )
    assert second.status_code == 401
    locked = harness.client.post(
        "/login",
        data={"username": "admin", "password": harness.bootstrap_password},
        follow_redirects=False,
    )
    assert locked.status_code == 429  # even the CORRECT password is refused while locked
    assert "Too many failed attempts" in locked.text
    assert "login_locked" in "\n".join(harness.audit_lines())


TWO_MEBIBYTES = 2 * 1024 * 1024


def test_an_anonymous_upload_to_the_login_form_is_refused_unread(harness: AppHarness) -> None:
    """A file part used to be spooled whole into TMPDIR — the data volume — before the
    login handler ran: one held-open connection filled the disk."""
    response = harness.client.post(
        "/login",
        data={"username": "admin", "password": "wrong"},
        files={"blob": ("a.bin", b"\0" * TWO_MEBIBYTES)},
        follow_redirects=False,
    )

    assert response.status_code == 413
    assert "login_failure" not in "\n".join(harness.audit_lines())  # the handler never ran


def test_a_chunked_body_is_cut_off_at_the_limit(harness: AppHarness) -> None:
    """No Content-Length to refuse up front: the body is counted as it arrives."""
    sent = [0]

    def chunks():
        for _ in range(TWO_MEBIBYTES // 4096):
            sent[0] += 4096
            yield b"x" * 4096

    response = harness.client.post(
        "/login",
        content=chunks(),
        headers={"content-type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )

    assert response.status_code in {400, 413}
    assert "login_failure" not in "\n".join(harness.audit_lines())


@pytest.mark.parametrize("url_base", ["", "/boxmedia"])
def test_the_backup_import_keeps_its_own_allowance(tmp_path, url_base: str) -> None:  # noqa: ANN001
    harness = build_harness(tmp_path, url_base=url_base)
    harness.client.post(
        f"{url_base}/login",
        data={"username": "admin", "password": harness.bootstrap_password},
        follow_redirects=False,
    )
    harness.client.post(
        f"{url_base}/change-password",
        data={"new_password": ACTIVE_PASSWORD, "confirm_password": ACTIVE_PASSWORD},
        follow_redirects=False,
    )

    response = harness.client.post(
        f"{url_base}/settings/backups/import",
        files={"backup_file": ("big.backup", b"\0" * TWO_MEBIBYTES)},
        follow_redirects=False,
    )

    assert response.status_code == 303  # reached the restore, which refuses it on its merits
    assert "status=backup_" in response.headers["location"]
