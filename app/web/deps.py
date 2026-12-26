"""Shared web helpers: templating and per-request accessors.

Handlers behind the gate can assume an authenticated user (the middleware in
`app.main` redirects otherwise); `current_user` simply surfaces what the
middleware already attached to the request.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.core import security
from app.core.sessions import COOKIE_NAME
from app.services.apps import (
    KIND_SONARR,
    AppNotFoundError,
    ExternalApp,
    InvalidAppError,
    client_for_credentials,
    sonarr_client_for_credentials,
)
from app.services.backoff import RadarrBackoff
from app.services.mediaserver import (
    LIBRARY_CACHE_TTL_SECONDS,
    MediaServerError,
    MediaServerSnapshot,
)
from app.services.posters import POSTER_WIDTH, sized
from app.services.radarr import RadarrClient, RadarrError, RadarrMovie
from app.services.radarr_options import RadarrOptions, fetch_options
from app.services.series import CachedSeries, SeriesMatch
from app.services.sonarr import SonarrClient, SonarrError
from app.services.users import THEME_DARK, User

BRAND_NAME = "BoxMedia"
RADARR_OPTIONS_TIMEOUT_SECONDS = 4.0
RADARR_LIBRARY_TIMEOUT_SECONDS = 4.0
# How long stored profiles and folders are shown before the servers are asked again, and the
# key that keeps that to one refresh at a time however many pages ask.
RADARR_OPTIONS_MAX_AGE_SECONDS = 15 * 60
RADARR_OPTIONS_REFRESH_KEY = "radarr-options-refresh"
# The three chips both Discover and the Calendar offer. Shared for the reason the banner
# messages below are shared: two pages now ask the reader the same question, and a chip
# labelled differently on one of them would read as a different filter. `all` first
# because it is the default and the widest answer.
TYPE_ALL = "all"
TYPE_MOVIES = "movies"
TYPE_TV = "tv"
MEDIA_TYPES = (TYPE_ALL, TYPE_MOVIES, TYPE_TV)
LOGIN_PATH = "/login"  # exempt from the CSRF check — no session exists yet
CSRF_REJECTED_DETAIL = "cross-origin request rejected"
# What each action reports back to the page it returns to. Shared, because more
# than one router now lands a user on a page that has to explain an add: the weekly
# view and the film's own page, which is where an add with no report context returns.
BANNER_SUCCESS = "success"
BANNER_ERROR = "error"
DETAIL_STATUS_MESSAGES = {
    "added": (BANNER_SUCCESS, "Added to Radarr at that connection’s quality."),
    "already_in_radarr": (
        BANNER_ERROR,
        "That title is already in Radarr — not adding a duplicate.",
    ),
    "add_config": (
        BANNER_ERROR,
        "Set a Radarr connection, a default root folder, and a quality profile in Settings first.",
    ),
    "add_failed": (
        BANNER_ERROR,
        "Radarr rejected the request — check the connection and try again.",
    ),
    "upgraded": (BANNER_SUCCESS, "Quality updated — Radarr is searching for the new version."),
    "ignored": (BANNER_SUCCESS, "Ignored — it won’t be added on any week."),
    "unignored": (BANNER_SUCCESS, "Removed from your ignore list."),
    "match_fixed": (BANNER_SUCCESS, "Match updated — you can add the title now."),
    "titles_retried": (BANNER_SUCCESS, "Looked up again — every title now has an answer."),
    "titles_still_failing": (
        BANNER_ERROR,
        "Radarr still did not answer for some titles. They will be retried automatically.",
    ),
    "retry_busy": (BANNER_ERROR, "Another run is in progress — try again in a moment."),
    "unchanged": (
        BANNER_SUCCESS,
        "Already up to date — this week’s chart hasn’t changed, so nothing was added.",
    ),
}
_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


def radarr_backoff(request: Request) -> RadarrBackoff:
    """This app instance's backoff map."""
    return request.app.state.radarr_backoff


async def csrf_guard(request: Request) -> None:
    """Reject mutating requests that don't carry this session's CSRF token.

    Runs as a router-level dependency rather than in the hardening middleware on purpose:
    `request.form()` is cached on this same Request object, so the endpoint's own Form
    parameters re-use the parsed body instead of reading a consumed stream. Login is
    exempt (no session exists yet) and keeps the Origin check plus the rate limiter.
    """
    if request.method not in security.MUTATING_METHODS:
        return
    settings = request.app.state.settings
    if request.url.path == f"{settings.url_base}{LOGIN_PATH}":
        return
    form = await request.form()
    supplied = form.get("csrf_token")
    session_id = request.cookies.get(COOKIE_NAME)
    if not security.csrf_valid(settings.session_secret, session_id, supplied):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=CSRF_REJECTED_DETAIL
        )


def render(
    request: Request,
    template_name: str,
    *,
    status_code: int = status.HTTP_200_OK,
    active_nav: str | None = None,
    **context: object,
) -> HTMLResponse:
    settings = request.app.state.settings
    session_id = request.cookies.get(COOKIE_NAME, "")
    user = getattr(request.state, "user", None)
    base_context: dict[str, object] = {
        "request": request,
        "brand": BRAND_NAME,
        "url_base": settings.url_base,
        "current_user": user,
        # Derived here, not in the template: the nav shows it on every page and the
        # rule (first + last initial) is logic, not markup.
        "user_initials": display_initials(user.display_name) if user else "",
        "active_nav": active_nav,
        # Decided here so every page agrees, and so a logged-out page (login, the forced
        # password change) is dark whatever the account stores.
        "theme": user.theme if user else THEME_DARK,
        "asset_version": request.app.state.asset_version,
        "csrf_token": security.csrf_token_for(settings.session_secret, session_id),
        # What to call the media server anywhere a card mentions it. Base context, not
        # per-view, because two pages print it and neither should be able to disagree
        # with the Settings card about which server is connected. Reads the stored
        # connection, which is a small YAML file, and only for a signed-in page.
        "server_name": _media_server_name(request) if user else "",
    }
    base_context.update(context)
    return templates.TemplateResponse(request, template_name, base_context, status_code=status_code)


def _media_server_name(request: Request) -> str:
    """The connected server's display name, or empty when none is configured.

    Empty rather than a default: a page that says "Already in Plex" to someone running
    Jellyfin would be worse than one that says nothing, and no hint renders without a
    connection anyway.
    """
    stored = getattr(request.app.state, "media_server", None)
    connection = stored.load() if stored is not None else None
    return connection.name if connection is not None else ""


def display_initials(display_name: str) -> str:
    """Initials for the nav avatar: first letter of the first and last word.

    One word gives one letter. Sliced after upper-casing because some scripts expand on
    upper (German "ß" -> "SS"), and the disc has room for two characters.
    """
    words = display_name.split()
    if not words:
        return ""
    first = words[0][:1].upper()[:1]
    last = words[-1][:1].upper()[:1] if len(words) > 1 else ""
    return f"{first}{last}"


def current_user(request: Request) -> User:
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    return user


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def validated_media_type(raw: str | None) -> str:
    """Which chip is active. Anything unrecognised is All.

    Read-tolerant for the reason every other read in this app is: a bookmarked or
    hand-edited `?type=` should show the widest view, not an error page.
    """
    return raw if raw in MEDIA_TYPES else TYPE_ALL


def format_timestamp(moment: datetime | None) -> str:
    """Day-first date and time, matching how dates read everywhere else in the app."""
    if moment is None:
        return "—"
    return f"{moment.day}/{moment.month}/{moment.year} {moment:%H:%M}"


def parse_timestamp(value: object) -> datetime | None:
    """Parse an ISO timestamp as written into the audit log; None when unparseable."""
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def optional_int(text: str) -> int | None:
    """Parse a form value into an int, or None when it isn't a plain integer."""
    text = text.strip()
    return int(text) if text.lstrip("-").isdigit() else None


def radarr_client_for(
    request: Request, app_id: str, *, timeout: float | None = None
) -> RadarrClient:
    """Build a Radarr client for a connection using the app's outbound-TLS settings.
    One place for the tls_verify / ca_file dance so the call sites can't drift."""
    settings = request.app.state.settings
    return request.app.state.apps.build_client(
        app_id,
        **settings.outbound_tls(),
        timeout=timeout,
    )


def sonarr_client_for(
    request: Request, app_id: str, *, timeout: float | None = None
) -> SonarrClient:
    """The Sonarr twin of `radarr_client_for` — one place for the TLS dance."""
    settings = request.app.state.settings
    return request.app.state.apps.build_sonarr_client(
        app_id,
        **settings.outbound_tls(),
        timeout=timeout,
    )


def sonarr_client_for_credentials_dep(
    request: Request, url: str, api_key: str, *, timeout: float | None = None
) -> SonarrClient:
    """The Sonarr twin of `radarr_client_for_credentials`, for the pre-save test.

    The outbound-TLS settings are the app's own rather than anything the form can
    influence — a page must not be able to talk BoxMedia out of verifying a certificate.
    """
    settings = request.app.state.settings
    return sonarr_client_for_credentials(
        url,
        api_key,
        **settings.outbound_tls(),
        timeout=timeout,
    )


def radarr_client_for_credentials(
    request: Request, url: str, api_key: str, *, timeout: float | None = None
) -> RadarrClient:
    """The same client `radarr_client_for` builds, for a connection not yet saved.

    Used by Test Connection in the Add form: nothing is stored, and the outbound-TLS
    settings are the app's own rather than anything the form can influence.
    """
    settings = request.app.state.settings
    return client_for_credentials(
        url,
        api_key,
        **settings.outbound_tls(),
        timeout=timeout,
    )


async def cache_posters(
    request: Request, items: list[dict], *, width: str = POSTER_WIDTH, wait: bool = False
) -> None:
    """Set each item's same-origin `poster_local` URL, or None while it is not cached yet.
    Shared by the dashboard, the report detail, and the television pages.

    Never downloads. Whatever is already cached is used; the rest goes to the prefetcher,
    which fetches it after the response, so the poster is there on the next view and the
    template shows its placeholder until then. A page used to wait for every poster it had
    not shown before — up to 1.2s on a first visit to a large library.

    `wait=True` keeps the old in-request download, for views opened once and looked at now:
    a series' modal, the search results, and the fix-match chooser, whose whole point is to
    tell same-titled films apart by their artwork. A placeholder there would rarely ever be
    replaced, and they are a handful of posters each rather than a library's worth.

    `width` defaults to the film width, so every caller that predates television is
    untouched. Television passes SERIES_POSTER_WIDTH — its surfaces are smaller, and one
    width per medium keeps one cache entry per image. Whatever the width, the SAME value
    must reach `prune`'s keep-set, or maintenance deletes what the page just fetched.
    """
    cache = request.app.state.posters
    url_base = request.app.state.settings.url_base
    # Every poster path routes through posters.sized() — the cache keys on the URL, so
    # fetching one form and pruning another would delete the whole cache.
    urls = {sized(item["poster_url"], width) for item in items if item.get("poster_url")}
    if wait:
        async with httpx.AsyncClient() as client:
            await asyncio.gather(*[cache.ensure(client, url) for url in urls])
    else:
        request.app.state.poster_prefetcher.want(urls)
    for item in items:
        poster_url = sized(item.get("poster_url"), width)
        if poster_url and cache.is_cached(poster_url):
            item["poster_local"] = f"{url_base}/posters/{cache.local_name(poster_url)}"
        else:
            item["poster_local"] = None


async def load_radarr_library(
    request: Request, app_id: str | None = None
) -> dict[int, RadarrMovie] | None:
    """A live snapshot of one Radarr's library keyed by tmdb_id, or None when
    unavailable (no app / unreachable). Defaults to the primary. Best-effort and bounded.

    A successful read is reused for a minute (`LibrarySnapshots`), so browsing from page to
    page no longer downloads the whole library each time. Adds, upgrades and connection
    edits made from this app clear it at once.
    """
    app_id = app_id or request.app.state.apps.primary_id()
    if app_id is None:
        return None
    snapshots = request.app.state.radarr_library_snapshots
    recent = snapshots.get(app_id)
    if recent is not None:
        return recent
    if radarr_backoff(request).should_skip(app_id):
        # Same answer this call would have produced, without the wait. Callers already
        # treat None as "could not look" rather than "not there", so nothing downstream
        # has to know the difference.
        return None
    seen = snapshots.version(app_id)
    try:
        client = radarr_client_for(request, app_id, timeout=RADARR_LIBRARY_TIMEOUT_SECONDS)
        library = await asyncio.wait_for(
            client.list_movies(), timeout=RADARR_LIBRARY_TIMEOUT_SECONDS
        )
    except (RadarrError, TimeoutError, KeyError):
        radarr_backoff(request).note_failure(app_id)
        return None
    radarr_backoff(request).note_success(app_id)
    by_tmdb = {movie.tmdb_id: movie for movie in library}
    # Not kept if the connection was written to while this was in flight: the list may
    # predate the film that was just added, and would hide it for the next minute.
    snapshots.put(app_id, by_tmdb, since=seen)
    return by_tmdb


MEDIA_SERVER_BACKOFF_KEY = "media-server"
# The background refresh of that snapshot: one at a time, however many pages ask.
MEDIA_SERVER_REFRESH_KEY = "media-server-refresh"


async def load_media_server_snapshot(request: Request) -> MediaServerSnapshot | None:
    """What the media server holds, for annotating one page. None when unconfigured or
    not known yet.

    Never waits on the server. Inside the TTL the disk cache answers. Past it, the stale
    snapshot still answers and a refresh starts behind the response — fifteen-minute-old
    truth about a library decorates a card better than a page held for a full re-read,
    measured at 1.3s for 2,991 films. A brand-new install has nothing to fall back on, so
    its very first page renders without the hints and the next one has them; the Settings
    Refresh button stays a synchronous read for "I just added a film".

    The backoff still applies, so a dead server is not asked again on every page.
    """
    app = request.app
    if app.state.media_server.load() is None:
        return None
    cached = app.state.media_server_cache.load()
    if cached is not None:
        snapshot, fetched_at = cached
        if time.time() - fetched_at < LIBRARY_CACHE_TTL_SECONDS:
            return snapshot
    if not app.state.media_server_backoff.should_skip(MEDIA_SERVER_BACKOFF_KEY):
        app.state.background.start(
            MEDIA_SERVER_REFRESH_KEY, lambda: refresh_media_server_snapshot(app)
        )
    return cached[0] if cached is not None else None


async def refresh_media_server_snapshot(app: FastAPI) -> bool:
    """Re-read the media server into the cache. True when it did.

    The half of the above nobody waits for, and what the Settings Refresh button waits for,
    so the two cannot disagree about what a refresh replaces. A read that fails part-way
    raises before anything is saved, so what was known stays known.

    Takes the app rather than the request: it runs after the response has gone. Bounded by
    the client's own per-request timeout, so a server that hangs ends the refresh rather
    than holding it open.
    """
    backoff = app.state.media_server_backoff
    try:
        client = app.state.media_server.build_client(**app.state.settings.outbound_tls())
        # Only walk the TV library when there is a Sonarr to compare it against.
        # Otherwise it is a full library read every fifteen minutes to answer a question
        # nobody on this install is asking.
        include_series = bool(app.state.apps.list_apps(KIND_SONARR))
        fetch = await client.list_library(include_series=include_series)
    except MediaServerError:
        backoff.note_failure(MEDIA_SERVER_BACKOFF_KEY)
        return False
    backoff.note_success(MEDIA_SERVER_BACKOFF_KEY)
    await asyncio.to_thread(app.state.media_server_cache.save, fetch)
    return True


async def load_radarr_options(request: Request, app_id: str | None = None) -> RadarrOptions:
    """Live profiles/folders from one Radarr, falling back to that connection's cache.

    Defaults to the primary. Best-effort and bounded — a slow or down Radarr yields the
    last-known options (or empty, which the templates render as plain text fields).
    """
    app_id = app_id or request.app.state.apps.primary_id()
    cache = request.app.state.radarr_options
    if app_id is None:
        return RadarrOptions()
    if radarr_backoff(request).should_skip(app_id):
        return cache.load(app_id)  # the same fallback the failure path returns
    try:
        client = radarr_client_for(request, app_id, timeout=RADARR_OPTIONS_TIMEOUT_SECONDS)
        options = await asyncio.wait_for(
            fetch_options(client), timeout=RADARR_OPTIONS_TIMEOUT_SECONDS
        )
    except (RadarrError, TimeoutError, KeyError):
        radarr_backoff(request).note_failure(app_id)
        return cache.load(app_id)
    radarr_backoff(request).note_success(app_id)
    # Only rewrite the cache when the options actually changed — otherwise every page
    # view churns radarr_options.yml under the global filestore write lock for nothing.
    if options != cache.load(app_id):
        await asyncio.to_thread(cache.save, app_id, options)
    return options


async def load_sonarr_options(request: Request, app_id: str) -> RadarrOptions:
    """Live profiles/folders from one Sonarr, falling back to that connection's cache.

    The Radarr twin above, sharing its backoff — connection ids are unique across kinds,
    so one failure map covers both and a Sonarr that is down costs the same one probe.
    Same shape because a profile and a folder are the same concept on both servers; see
    `sonarr_options.py` for why they still get their own file.
    """
    cache = request.app.state.sonarr_options
    if radarr_backoff(request).should_skip(app_id):
        return cache.load(app_id)  # the same fallback the failure path returns
    try:
        client = sonarr_client_for(request, app_id, timeout=RADARR_OPTIONS_TIMEOUT_SECONDS)
        options = await asyncio.wait_for(
            fetch_options(client), timeout=RADARR_OPTIONS_TIMEOUT_SECONDS
        )
    except (SonarrError, TimeoutError, KeyError, InvalidAppError):
        radarr_backoff(request).note_failure(app_id)
        return cache.load(app_id)
    radarr_backoff(request).note_success(app_id)
    # Only rewrite the cache when the options actually changed — otherwise every page
    # view churns sonarr_options.yml under the global filestore write lock for nothing.
    if options != cache.load(app_id):
        await asyncio.to_thread(cache.save, app_id, options)
    return options


async def refresh_series_library(request: Request, app_id: str) -> bool:
    """One Sonarr's library, re-read into the snapshot. True when it answered."""
    return await request.app.state.refresher.series_library(app_id)


async def refresh_stale_series_libraries(request: Request) -> None:
    """Top up whichever Sonarr snapshots have aged out, all at once."""
    await request.app.state.refresher.stale_series_libraries()


# One refresh at a time of each, however many pages ask while it runs.
SERIES_REFRESH_KEY = "series-libraries-refresh"
CALENDAR_REFRESH_KEY = "calendar-refresh"


async def top_up_series_libraries(request: Request) -> None:
    """Bring the Sonarr snapshots up to date without making a page wait for them.

    A page used to wait for every stale connection to be read again, though it already
    held that connection's series and one slow server held up all of it. A snapshot that
    exists is shown as it is and refreshed behind the response. Only a connection that has
    never been read is waited for, since there is nothing of it to show, and that wait is
    bounded by the refresher's own timeout.
    """
    cache = request.app.state.series_cache
    apps = request.app.state.apps.list_apps(KIND_SONARR)
    never_read = any(cache.last_read_at(app.id) is None for app in apps)
    if never_read:
        await refresh_stale_series_libraries(request)
        return
    worth_asking = any(
        cache.is_stale(app.id) and not radarr_backoff(request).should_skip(app.id)
        for app in apps
    )
    if worth_asking:
        request.app.state.background.start(
            SERIES_REFRESH_KEY, lambda: _refresh_series_behind_the_page(request.app)
        )


async def _refresh_series_behind_the_page(app: FastAPI) -> None:
    await app.state.refresher.stale_series_libraries()
    # A connection removed while its library was being read would be saved back by that
    # read, and go on decorating cards for a server that is no longer configured.
    configured = {held.id for held in app.state.apps.list_apps(KIND_SONARR)}
    for app_id in app.state.series_cache.load_all():
        if app_id not in configured:
            app.state.series_cache.forget(app_id)


async def top_up_calendar(request: Request) -> None:
    """The same for the calendar: what is cached is shown, and refreshed behind the page
    once it has aged out. Only an install that has never fetched it waits."""
    cache = request.app.state.calendar_cache
    if not cache.is_stale():
        return
    if cache.fetched_at() is None:
        await refresh_calendar(request)
        return
    request.app.state.background.start(
        CALENDAR_REFRESH_KEY, lambda: _refresh_calendar_behind_the_page(request.app)
    )


async def _refresh_calendar_behind_the_page(app: FastAPI) -> None:
    await app.state.refresher.calendar()


async def refresh_calendar(request: Request) -> bool:
    """This install's merged calendar, re-read. True when every connection answered.

    An adapter, not an implementation: the morning job needs exactly this work done and
    has no request to hang it off, so the work itself lives in `ServerRefresher`.
    """
    return await request.app.state.refresher.calendar()


async def load_all_sonarr_options(request: Request) -> dict[str, RadarrOptions]:
    """Every Sonarr connection's options, fetched concurrently.

    Its own gather rather than joining the Radarr one: the two build different clients,
    and one slow server should cost the timeout, not the sum.
    """
    apps = request.app.state.apps.list_apps(KIND_SONARR)
    if not apps:
        return {}
    results = await asyncio.gather(*[load_sonarr_options(request, app.id) for app in apps])
    return dict(zip([app.id for app in apps], results, strict=True))


async def load_all_radarr_options(request: Request) -> dict[str, RadarrOptions]:
    """Every connection's options, fetched concurrently.

    One slow instance costs the timeout, not the sum of them: the Settings page and the
    per-title target menu both need all of them at once.
    """
    apps = request.app.state.apps.list_apps()
    if not apps:
        return {}
    results = await asyncio.gather(
        *[load_radarr_options(request, app.id) for app in apps]
    )
    # Whoever asked, Settings included, the stored copy is as fresh as it can be made.
    request.app.state.radarr_options.note_refreshed()
    return dict(zip([app.id for app in apps], results, strict=True))


def cached_radarr_options(request: Request) -> dict[str, RadarrOptions]:
    """Every connection's last-known options, from disk, without asking any Radarr.

    For pages that need the Add menu but must not pay for it. `load_all_radarr_options`
    costs two requests per connection; the movie modal already spends a library lookup per
    connection plus a metadata call, and it is the fast-open path — a film the user is
    only reading about should not queue four more requests.

    Safe because the live answer is not load-bearing here. `effective_defaults` reads
    options only to reject a stored id against a NON-EMPTY list or to pick a first entry
    when nothing is stored, and a configured connection has both stored and vetted at save
    time. `ready` is a UI hint either way: `add_movie` fetches live options and resolves
    the pair again before it sends anything. An entry with nothing cached fails closed —
    disabled, saying to set a quality and folder — which is advice, not a wrong claim.
    """
    return request.app.state.radarr_options.load_all()


def radarr_options_for_display(request: Request) -> dict[str, RadarrOptions]:
    """`cached_radarr_options`, topped up behind the response when it is missing or old.

    For the weekly view and the search results, which used to ask every Radarr for its
    profiles and folders on every view: two requests per connection to draw a menu. They
    now draw it from disk. A connection with nothing stored yet shows as not ready until
    the refresh lands, and Add and Upgrade still ask the server itself before sending.
    """
    cache = request.app.state.radarr_options
    cached = cache.load_all()
    apps = request.app.state.apps.list_apps()
    nothing_stored = any(app.id not in cached or cached[app.id].is_empty() for app in apps)
    if apps and (nothing_stored or cache.is_older_than(RADARR_OPTIONS_MAX_AGE_SECONDS)):
        request.app.state.background.start(
            RADARR_OPTIONS_REFRESH_KEY, lambda: _refresh_radarr_options(request)
        )
    return cached


async def _refresh_radarr_options(request: Request) -> None:
    """Ask every Radarr for its options; `load_radarr_options` stores what changed."""
    await load_all_radarr_options(request)


async def load_all_radarr_libraries(
    request: Request,
) -> dict[str, dict[int, RadarrMovie] | None]:
    """Every connection's library, concurrently. None for one that could not be read —
    the same "could not look" vs "not there" distinction the movie modal makes."""
    apps = request.app.state.apps.list_apps()
    if not apps:
        return {}
    results = await asyncio.gather(
        *[load_radarr_library(request, app.id) for app in apps]
    )
    return dict(zip([app.id for app in apps], results, strict=True))


async def load_radarr_queue(
    request: Request, app_id: str | None = None, *, probing: bool = False
) -> dict[int, float] | None:
    """One Radarr's download progress by movie id, or None when it could not be read.

    Deliberately the same shape as `load_radarr_library`: the same 4s bound, the same
    backoff, and None rather than an empty dict for a connection that did not answer. A
    page that cannot read the queue must render exactly as it did before there was one —
    an empty dict would mean "nothing is downloading", which is a different claim.
    """
    app_id = app_id or request.app.state.apps.primary_id()
    if app_id is None:
        return None
    if not probing and radarr_backoff(request).should_skip(app_id):
        return None
    try:
        client = radarr_client_for(request, app_id, timeout=RADARR_LIBRARY_TIMEOUT_SECONDS)
        queue = await asyncio.wait_for(
            client.queue(), timeout=RADARR_LIBRARY_TIMEOUT_SECONDS
        )
    except (RadarrError, TimeoutError, KeyError):
        radarr_backoff(request).note_failure(app_id)
        return None
    if probing:
        radarr_backoff(request).note_success(app_id)
    return queue


async def load_all_radarr_queues(
    request: Request, *, probing: bool = False
) -> dict[str, dict[int, float] | None]:
    """Every connection's queue, concurrently — the libraries' counterpart.

    Note what this does NOT do for a page: it never calls `note_success`. The library read
    beside it already answers "is this box up", and a queue that failed on its own should not
    clear a backoff the library set.

    `probing` is for the progress poller. It asks whether a down server is back, nobody is
    waiting on the answer, and the script already asks less often while one is down, so the
    backoff that protects pages is not for it. A server answering clears that backoff.
    """
    apps = request.app.state.apps.list_apps()
    if not apps:
        return {}
    results = await asyncio.gather(
        *[load_radarr_queue(request, app.id, probing=probing) for app in apps]
    )
    return dict(zip([app.id for app in apps], results, strict=True))


# The only schemes a link out of BoxMedia may carry.
ALLOWED_LINK_SCHEMES = ("http://", "https://")
# Browsers strip these from a URL before parsing it, so anything containing them is not
# the URL we validated.
_URL_CONTROL_CHARACTERS = ("\n", "\r", "\t", "\x00")


def safe_external_url(url: str | None) -> str | None:
    """A link only if it is plainly http(s), else nothing.

    Two values reach a template as an href from outside this app: the `website` a
    Radarr reports for a film, and the address of a Radarr connection itself.

    `website` is handed straight through from upstream metadata
    (`RadarrClient.movie_detail` reads Radarr's `website` field verbatim); the IMDb and
    trailer links are built server-side around a hardcoded `https://`, so their scheme
    cannot be influenced. The CSP already stops a `javascript:` href from executing —
    this is the layer that stops it being rendered as a link in the first place.

    Compared case-insensitively because URL schemes are, and stripped first, so a stray
    space in upstream data drops a legitimate link. Embedded control characters are
    refused outright: no real URL carries them, browsers strip them before parsing, and
    that gap between what we checked and what the browser sees is where smuggling lives.
    """
    if not url:
        return None
    candidate = url.strip()
    if any(character in candidate for character in _URL_CONTROL_CHARACTERS):
        return None
    return candidate if candidate.lower().startswith(ALLOWED_LINK_SCHEMES) else None


def radarr_url_for(app: ExternalApp, movie: RadarrMovie) -> str | None:
    """That film's page on that Radarr, or None when it cannot be addressed.

    `titleSlug` is what Radarr's own UI routes on, so this is the address the instance
    itself uses rather than a shape guessed at from the outside. A response without one —
    an older Radarr, or a movie record that arrived some other way — yields no link, and
    the chip stays the plain text it has always been.

    The base is the admin-configured connection address, never anything request-derived,
    and it goes through the same guard the film's `website` does before it becomes an
    href: `normalize_url` prepends http:// to anything without a scheme, so no stored
    value can be a `javascript:` URL, but it does let an embedded tab or newline through,
    and a browser strips those before parsing.
    """
    if not movie.title_slug:
        return None
    base = safe_external_url(app.url)
    return f"{base}/movie/{quote(movie.title_slug, safe='')}" if base else None


def sonarr_url_for(app: ExternalApp, series: CachedSeries) -> str | None:
    """That series' page on that Sonarr, or None when it cannot be addressed.

    `radarr_url_for`'s twin, and the same reasoning: `titleSlug` is what Sonarr's own UI
    routes on, the base is the admin-configured address rather than anything
    request-derived, and a record without a slug yields no link instead of a guessed one.
    """
    if not series.title_slug:
        return None
    base = safe_external_url(app.url)
    return f"{base}/series/{quote(series.title_slug, safe='')}" if base else None


def series_holder(request: Request, held: SeriesMatch | None) -> dict[str, str | None]:
    """The connection a match is on, for naming it and linking to it.

    Empty for a connection the cache remembers and Settings no longer has: the cache is
    derived, and an entry can briefly outlive the connection that filled it.
    """
    if held is None:
        return {"holder_name": None, "holder_url": None}
    try:
        app = request.app.state.apps.get(held.app_id)
    except AppNotFoundError:
        return {"holder_name": None, "holder_url": None}
    return {"holder_name": app.name, "holder_url": sonarr_url_for(app, held.series)}


def _queued_percent(
    queues: dict[str, dict[int, float] | None] | None, app_id: str, movie: RadarrMovie
) -> float | None:
    """How far along this film's download is on this box, or None when there is no answer.

    None covers every case that is not a live percentage — no queue was fetched, that
    connection did not answer, or the film simply is not queued — because the chip renders
    identically for all of them, exactly as it did before there was a queue. A film that
    already has its file is never queued for that file, so it is not asked about.
    """
    if queues is None or movie.has_file or movie.radarr_id is None:
        return None
    queue = queues.get(app_id)
    return queue.get(movie.radarr_id) if queue else None


# How coarsely a download's progress is drawn. Ten steps, because a per-film percentage
# would have to be an inline `style` and the CSP is `style-src 'self'` — so the fill is one
# of eleven literal classes. Coarse enough for "is this nearly here", and the exact figure
# is still on the chip as a tooltip.
PROGRESS_STEP_PERCENT = 10


def progress_step(percent: float | None) -> int | None:
    """`42.0` -> `40`: the fill class this percentage draws as, or None for no fill."""
    if percent is None:
        return None
    return round(percent / PROGRESS_STEP_PERCENT) * PROGRESS_STEP_PERCENT


def progress_key(app_id: str, radarr_id: int | None) -> str | None:
    """How a progress indicator names itself to the poller, or None when it cannot.

    A film's download belongs to one connection AND one Radarr id — a Radarr id means
    nothing on a box that did not issue it — so both are in the key. The page carries it in
    a data attribute and `/progress` answers with the same shape, which is what lets one
    updater drive a chip, a card line and the modal without knowing which it is looking at.
    """
    return f"{app_id}:{radarr_id}" if radarr_id is not None else None


def radarr_locations(
    tmdb: int | None,
    libraries: dict[str, dict[int, RadarrMovie] | None],
    apps: dict[str, ExternalApp],
    queues: dict[str, dict[int, float] | None] | None = None,
) -> list[dict[str, object]]:
    """Where one film sits across the connections, and whether the file is really there.

    `has_file` is the whole point: a title queued on the 4K box is not "in library" on it,
    it is on its way. Both the dashboard chips and the weekly card's badge read this, so
    the two pages cannot disagree about one film.

    `radarr_url` is what turns naming the box into reaching it: for the one job BoxMedia
    deliberately leaves to Radarr — queue, files, history — the chip is the way there.

    `app_id`, `radarr_id` and `quality_profile_id` are what let an action target the
    connection that actually holds the film rather than the primary. All three are
    per-instance: a Radarr id means nothing on a box that did not issue it, and profile
    ids are per database — which is why the options cache is keyed by connection.
    """
    if tmdb is None:
        return []
    found: list[dict[str, object]] = []
    for app_id, library in libraries.items():
        movie = library.get(tmdb) if library is not None else None
        if movie is None:
            continue
        percent = _queued_percent(queues, app_id, movie)
        found.append(
            {"name": apps[app_id].name, "has_file": movie.has_file,
             "file_quality": movie.file_quality,
             "radarr_url": radarr_url_for(apps[app_id], movie),
             "app_id": app_id, "radarr_id": movie.radarr_id,
             "quality_profile_id": movie.quality_profile_id,
             "progress": percent, "progress_step": progress_step(percent),
             "progress_key": progress_key(app_id, movie.radarr_id)}
        )
    return found


def target_views(
    request: Request, options_by_app: dict[str, object]
) -> list[dict[str, object]]:
    """The Add menu: every connection, by the name the user gave it, primary first.

    `ready` is what decides whether an entry can be clicked — a connection with no
    resolvable quality or folder would only fail at the far end.
    """
    filters = request.app.state.filters.load()
    primary_id = request.app.state.apps.primary_id()
    targets: list[dict[str, object]] = []
    for app in request.app.state.apps.list_apps():
        options = options_by_app.get(app.id)
        profile_id, profile_name, folder = effective_defaults(app, options, filters)
        targets.append(
            {
                "id": app.id,
                "name": app.name,
                "primary": app.id == primary_id,
                "profile_id": profile_id,
                "profile_name": profile_name,
                "root_folder": folder,
                "ready": profile_id is not None and bool(folder),
            }
        )
    # The plain button adds to the primary, so the primary heads the menu it opens.
    targets.sort(key=lambda entry: not entry["primary"])
    return targets


def effective_defaults(
    app: object, options: object, filters: object
) -> tuple[int | None, str | None, str | None]:
    """What this connection adds as: its own setting, else the global Radarr Defaults.

    The global fallback keeps every pre-existing single-connection install working
    untouched — those users never set a per-connection default and should not have to.

    Both membership checks only reject against a NON-EMPTY list. An empty one means the
    live fetch failed and nothing was cached, not that the connection offers nothing —
    and a stored id was already vetted against this connection's own Radarr when it was
    saved. Discarding it during a blip turned a momentarily unreachable Radarr into
    "set a quality profile in Settings first" on a connection that already had one.
    """
    profiles = getattr(options, "profiles", []) or []
    folders = getattr(options, "root_folders", []) or []
    profile_id = app.quality_profile_id
    if profile_id is None or (
        profiles and all(profile.id != profile_id for profile in profiles)
    ):
        # Legacy fallback: the global pair predates per-connection defaults and is no
        # longer editable. Kept readable so an install that only ever set the old global
        # values keeps working until each connection is saved with its own.
        profile_id = filters.quality_profile_id
    if profile_id is not None and profiles and all(
        profile.id != profile_id for profile in profiles
    ):
        # The stored id belongs to a different instance's database; do not send it.
        profile_id = None
    if profile_id is None and profiles:
        profile_id = profiles[0].id
    name = next((profile.name for profile in profiles if profile.id == profile_id), None)

    folder = app.root_folder or filters.default_root_folder
    if folders and folder not in folders:
        folder = folders[0]
    return profile_id, name, folder
