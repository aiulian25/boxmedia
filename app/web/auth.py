"""Login, logout, and the forced first-run password change (Step 7).

The forced-change page is what the gate redirects a freshly-bootstrapped admin
to; it does not require the current password because the user just authenticated
this session. That only holds while the change is owed: afterwards both routes send
the user to Settings, where the voluntary change (Step 8) does require it.
"""

from __future__ import annotations

from fastapi import APIRouter, Form, Request, status
from fastapi.responses import RedirectResponse

from app.core.audit import AuditAction, AuditLog
from app.core.config import Settings
from app.core.sessions import COOKIE_NAME
from app.services.users import (
    ForcedChangeNotPendingError,
    PasswordPolicyError,
    User,
    UserStore,
    burn_password_check,
)
from app.web.deps import client_ip, current_user, render

router = APIRouter()

LOGIN_PATH = "/login"
CHANGE_PASSWORD_PATH = "/change-password"  # noqa: S105 — URL path, not a secret
LIBRARY_PATH = "/library"
SETTINGS_PATH = "/settings"
# How far back to look for the previous sign-in when building the post-login notice.
SIGN_IN_HISTORY_LIMIT = 500
FORCED_CHANGE_NOT_PENDING_REASON = "forced_change_not_pending"
STATUS_QUERY_KEY = "status"
# A restore signs everybody out, so its result is said here. A closed set keyed by the same
# codes Settings uses: nothing a link carries can put text on the sign-in page.
LOGIN_NOTICES = {
    "backup_restored": "Backup restored. Sign in with the password from that backup.",
    "backup_imported": "Backup imported. Sign in with the password from that backup.",
}


def _redirect(request: Request, path: str) -> RedirectResponse:
    return RedirectResponse(
        url=f"{request.app.state.settings.url_base}{path}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


def _sign_in_notice(audit: AuditLog) -> dict | None:
    """The previous successful sign-in and how many failures followed it.

    Walks the audit log newest-first, counting failed attempts until it reaches the last
    success — the pair of facts that tell an admin whether someone else has been trying
    (or has already got in). None on the very first sign-in with nothing tried before it.

    Failures with no success among them still make a notice. The history read is bounded,
    and a brute force long enough to push the last success out of it used to return
    nothing at all — silencing the warning exactly when it mattered most. `at_least` says
    the count stopped at the end of what was read rather than at a sign-in.
    """
    failures = 0
    entries = audit.tail(SIGN_IN_HISTORY_LIMIT)
    for entry in entries:
        action = entry.get("action")
        if action == AuditAction.LOGIN_SUCCESS:
            return {
                "at": entry.get("ts"),
                "ip": entry.get("source_ip"),
                "failed": failures,
            }
        if action == AuditAction.LOGIN_FAILURE:
            failures += 1
    if not failures:
        return None
    return {
        "at": None,
        "ip": None,
        "failed": failures,
        "at_least": len(entries) >= SIGN_IN_HISTORY_LIMIT,
    }


def _cookie_path(settings: Settings) -> str:
    """The session cookie's Path — the deployment's url_base, or root. Shared by set and
    delete so the two can never drift (a mismatch strands the cookie in the browser)."""
    return f"{settings.url_base}/" if settings.url_base else "/"


def _set_session_cookie(request: Request, response: RedirectResponse, session_id: str) -> None:
    settings = request.app.state.settings
    response.set_cookie(
        key=COOKIE_NAME,
        value=session_id,
        httponly=True,
        secure=settings.secure_cookies,
        samesite="strict",
        path=_cookie_path(settings),
    )


def clear_session_cookie(request: Request, response: RedirectResponse) -> None:
    response.delete_cookie(COOKIE_NAME, path=_cookie_path(request.app.state.settings))


def rotate_session(request: Request, response: RedirectResponse, username: str) -> None:
    """Invalidate every session, then sign THIS browser back in on a fresh one.

    What a password change has to do, in one place because both change handlers do it and
    it is the security-critical half of either.

    EVERY session goes, not merely the other ones. The caller's own id is precisely what
    a stolen cookie is a copy of, so sparing it would leave the thief signed in — the one
    outcome changing the password exists to prevent. Issuing a new id immediately keeps
    the person who just changed it signed in, so nothing about the visible flow changes.

    No `notice`: that one-shot banner reports an actual sign-in, and replaying it here
    would announce a login that never happened.
    """
    sessions = request.app.state.sessions
    sessions.delete_all()
    _set_session_cookie(request, response, sessions.create(username))


def _awaiting_first_sign_in(users: UserStore, audit: AuditLog) -> bool:
    """Whether to tell the visitor where the first-run password is.

    Only until somebody has signed in with it. The page is public, and for as long as the
    password went unchanged it told every visitor this install still had its temporary
    one, though whoever had found it once no longer needed telling. The log is read only
    while that password stands, so an ordinary sign-in page never pays for it.
    """
    if not (users.exists() and users.load().must_change_password):
        return False
    return all(
        entry.get("action") != AuditAction.LOGIN_SUCCESS
        for entry in audit.tail(SIGN_IN_HISTORY_LIMIT)
    )


@router.get(LOGIN_PATH)
def login_form(request: Request) -> object:
    if getattr(request.state, "user", None) is not None:
        return _redirect(request, LIBRARY_PATH)
    first_run = _awaiting_first_sign_in(request.app.state.users, request.app.state.audit)
    notice = LOGIN_NOTICES.get(request.query_params.get(STATUS_QUERY_KEY, ""))
    return render(request, "login.html", error=None, first_run=first_run, notice=notice)


def _credentials_match(users: UserStore, username: str, password: str) -> bool:
    """Both branches cost the same: verifying only when the username matches would leak
    which half of the credential was wrong (see burn_password_check)."""
    if users.exists() and username == users.load().username:
        return users.verify_password(password)
    burn_password_check(password)
    return False


@router.post(LOGIN_PATH)
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
) -> object:
    users = request.app.state.users
    audit = request.app.state.audit
    limiter = request.app.state.rate_limiter
    ip = client_ip(request)
    limiter_key = ip or "unknown"

    if not limiter.begin_attempt(limiter_key):
        # Once per lockout, not once per request: a refusal costs the client nothing, and a
        # line for each let a locked-out address rotate the whole security history away.
        if limiter.claim_refusal_report(limiter_key):
            audit.record(AuditAction.LOGIN_LOCKED, actor=username, source_ip=ip)
        return render(
            request, "login.html", status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error="Too many failed attempts. Try again later.",
        )
    try:
        ok = _credentials_match(users, username, password)
        if not ok:
            audit.record(AuditAction.LOGIN_FAILURE, actor=username, source_ip=ip)
            if limiter.record_failure(limiter_key):
                audit.record(AuditAction.LOGIN_LOCKED, actor=username, source_ip=ip)
    finally:
        limiter.end_attempt(limiter_key)
    if not ok:
        return render(
            request, "login.html", status_code=status.HTTP_401_UNAUTHORIZED,
            error="Invalid username or password.",
        )

    limiter.reset(limiter_key)
    # Read the history BEFORE recording this sign-in, so "last sign-in" means the previous
    # one. Carried on the session, never through the URL: query strings end up in browser
    # history and access logs, and a crafted link could otherwise fake this banner.
    notice = _sign_in_notice(audit)
    session_id = request.app.state.sessions.create(username, notice=notice)
    audit.record(AuditAction.LOGIN_SUCCESS, actor=username, source_ip=ip)
    response = _redirect(request, LIBRARY_PATH)
    _set_session_cookie(request, response, session_id)
    return response


@router.post("/logout")
def logout(request: Request) -> RedirectResponse:
    session_id = request.cookies.get(COOKIE_NAME)
    request.app.state.sessions.delete(session_id)
    user = getattr(request.state, "user", None)
    request.app.state.audit.record(
        AuditAction.LOGOUT,
        actor=user.username if user else None,
        source_ip=client_ip(request),
    )
    response = _redirect(request, LOGIN_PATH)
    clear_session_cookie(request, response)
    return response


@router.get(CHANGE_PASSWORD_PATH)
def change_password_form(request: Request) -> object:
    user = current_user(request)  # gate guarantees a user; 401 otherwise
    if not user.must_change_password:
        return _redirect(request, SETTINGS_PATH)
    return render(request, "change_password.html", error=None)


def _refuse_finished_forced_change(request: Request, user: User) -> RedirectResponse:
    """Audited because nothing in the app links here once activated: this is a stale tab,
    or someone holding a session and trying to skip the current-password check."""
    request.app.state.audit.record(
        AuditAction.PASSWORD_CHANGE_REJECTED,
        actor=user.username,
        source_ip=client_ip(request),
        reason=FORCED_CHANGE_NOT_PENDING_REASON,
    )
    return _redirect(request, SETTINGS_PATH)


@router.post(CHANGE_PASSWORD_PATH)
def change_password_submit(
    request: Request,
    new_password: str = Form(...),
    confirm_password: str = Form(...),
) -> object:
    user = current_user(request)
    users = request.app.state.users

    if not user.must_change_password:
        return _refuse_finished_forced_change(request, user)
    if new_password != confirm_password:
        return render(
            request, "change_password.html",
            status_code=status.HTTP_400_BAD_REQUEST, error="Passwords do not match.",
        )
    try:
        users.complete_forced_change(new_password)
    except ForcedChangeNotPendingError:
        return _refuse_finished_forced_change(request, user)
    except PasswordPolicyError as exc:
        return render(
            request, "change_password.html",
            status_code=status.HTTP_400_BAD_REQUEST, error=str(exc),
        )

    request.app.state.audit.record(
        AuditAction.PASSWORD_CHANGED,
        actor=user.username,
        source_ip=client_ip(request),
        # On the same line rather than as a second action: one password change is one
        # event, and the Security page prints this in its detail column.
        sessions_reset=True,
    )
    # First-run mini-wizard: with no Radarr connection yet, send the admin straight
    # to Settings to add one rather than to an empty library.
    needs_a_connection = not request.app.state.apps.list_apps()
    response = _redirect(request, SETTINGS_PATH if needs_a_connection else LIBRARY_PATH)
    # The bootstrap password was printed to the container logs, so anyone who read them
    # could be holding a session right now. This is the moment those stop working.
    rotate_session(request, response, user.username)
    return response
