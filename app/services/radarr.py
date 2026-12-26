"""Async Radarr v3 REST client (Step 9) — the app's reason to exist.

Every outbound call validates TLS by default. A self-signed home Radarr is
handled by pointing `BM_TLS_CA_FILE` at its CA, never by disabling verification;
`verify=False` is available only via the explicit `BM_OUTBOUND_TLS_VERIFY=false`
escape hatch and is discouraged. Failures map to typed errors so callers (the
pipeline, the Settings "Test Connection" button) can react precisely.
"""

from __future__ import annotations

import ssl
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from app.core.values import QueueProgress, queue_is_complete, readable_rows

API_PREFIX = "/api/v3"
REQUEST_TIMEOUT_SECONDS = 15.0
API_KEY_HEADER = "X-Api-Key"


class RadarrError(Exception):
    """Base class for all Radarr client failures."""


class RadarrAuthError(RadarrError):
    """Radarr rejected the API key (HTTP 401/403)."""


class RadarrConnectionError(RadarrError):
    """Could not reach Radarr, or its TLS certificate failed validation."""


@dataclass(frozen=True)
class RadarrMovie:
    tmdb_id: int
    title: str
    year: int | None
    has_file: bool
    imdb_id: str | None = None
    radarr_id: int | None = None  # Radarr's internal movie id (for upgrade/search)
    file_quality: str | None = None  # quality name of the downloaded file, if any
    quality_profile_id: int | None = None  # the profile Radarr currently targets
    # Radarr carries artwork on every library entry, which is what lets a title the
    # weekly chart never covered still render as a poster rather than a grey box.
    poster_url: str | None = None
    # What Radarr's own UI routes a film on — `/movie/{titleSlug}`, e.g.
    # "dune-part-two-693134". Read rather than composed, so a deep link into an instance
    # is the address that instance actually uses. Optional: a response without it simply
    # yields no link, which is what the chip did before there was one.
    title_slug: str | None = None


@dataclass(frozen=True)
class CreditPerson:
    """One cast or crew member. `role` is the character for cast, the job for crew."""

    name: str
    role: str | None
    headshot_url: str | None


@dataclass(frozen=True)
class MovieDetail:
    """Everything Radarr knows about one film, for the detail view.

    Cast and crew are absent unless the movie is in the library — Radarr only answers
    /credit for a movie it has added (its tmdbId filter is silently ignored).
    """

    tmdb_id: int
    title: str
    year: int | None
    overview: str | None
    poster_url: str | None
    backdrop_url: str | None
    genres: tuple[str, ...]
    imdb_id: str | None
    runtime_minutes: int | None
    certification: str | None
    studio: str | None
    original_language: str | None
    status: str | None
    website: str | None
    trailer_id: str | None
    ratings: tuple[tuple[str, str], ...]  # (source label, formatted score)
    cast: tuple[CreditPerson, ...] = ()
    crew: tuple[CreditPerson, ...] = ()


# A film's three possible release moments, in the order they normally happen. Kept as
# separate entries rather than one "release date" because they are different events a
# person plans around differently — and Radarr grabs on the digital one.
RELEASE_IN_CINEMAS = "inCinemas"
RELEASE_PHYSICAL = "physicalRelease"
RELEASE_DIGITAL = "digitalRelease"
RELEASE_KINDS = (RELEASE_IN_CINEMAS, RELEASE_PHYSICAL, RELEASE_DIGITAL)
# What each is called where a person reads it.
RELEASE_NAMES = {
    RELEASE_IN_CINEMAS: "In cinemas",
    RELEASE_PHYSICAL: "Physical release",
    RELEASE_DIGITAL: "Digital release",
}


@dataclass(frozen=True)
class RadarrRelease:
    """One film's one release moment, as the calendar shows it.

    A film with a cinema date, a physical date and a digital date inside the window
    produces THREE of these. That is correct: they are three different things to know
    about, and collapsing them would silently pick one and hide the others.
    """

    radarr_id: int
    tmdb_id: int | None
    title: str
    year: int | None
    release_kind: str
    when: datetime
    has_file: bool
    monitored: bool

    @property
    def release_name(self) -> str:
        return RELEASE_NAMES.get(self.release_kind, self.release_kind)


@dataclass(frozen=True)
class RadarrLookupResult:
    tmdb_id: int
    title: str
    year: int | None
    overview: str | None
    poster_url: str | None
    genres: tuple[str, ...]
    imdb_id: str | None
    rating: float | None = None


# Connecting to a server on your own network takes milliseconds; READING a large library
# can legitimately take seconds. One number for both meant a box that was not there cost
# the whole read budget to discover — measured at 3.1s for a LAN address with nothing
# behind it, the kernel giving up on its own, on every page that asked. Connect gets a
# short limit of its own, with headroom for HTTPS to a box that is not on the LAN;
# reading keeps the caller's.
CONNECT_TIMEOUT_SECONDS = 1.5


def home_server_timeout(total: float) -> httpx.Timeout:
    """The timeout for a client talking to one of the user's own servers: `total` for
    the request, and never more than `CONNECT_TIMEOUT_SECONDS` to find it is there.
    Shared by Radarr, Sonarr and the media servers, like `build_verify` beside it."""
    return httpx.Timeout(total, connect=min(total, CONNECT_TIMEOUT_SECONDS))


def build_verify(*, tls_verify: bool, ca_file: str | None) -> bool | str:
    """Translate config into httpx's `verify` argument."""
    if not tls_verify:
        return False
    if ca_file:
        return ca_file
    return True


def _image_from(images: list[dict], cover_type: str) -> str | None:
    for image in images:
        if image.get("coverType") == cover_type:
            return image.get("remoteUrl") or image.get("url")
    return None


# How each rating source is labelled and scaled in the detail view. Radarr carries all
# of these; showing them together is the point (one screen instead of four tabs).
_RATING_SOURCES = (
    ("imdb", "IMDb", "{:.1f}"),
    ("tmdb", "TMDB", "{:.1f}"),
    ("rottenTomatoes", "Rotten Tomatoes", "{:.0f}%"),
    ("metacritic", "Metacritic", "{:.0f}"),
)


def _ratings_from(ratings: dict) -> tuple[tuple[str, str], ...]:
    """Every source that actually reported a score, in a fixed order."""
    scored: list[tuple[str, str]] = []
    for key, label, template in _RATING_SOURCES:
        entry = ratings.get(key)
        if not isinstance(entry, dict) or entry.get("value") in (None, 0):
            continue
        scored.append((label, template.format(float(entry["value"]))))
    return tuple(scored)


# One page of the download queue. It decorates a grid of at most 100 cards; a queue
# deeper than this has a tail nobody is looking at, and an unbounded page is a request
# whose size Radarr decides. A longer queue says so: see `QueueProgress`.
QUEUE_PAGE_SIZE = 200


def _release_date(value: object) -> datetime | None:
    """Radarr's ISO date, or None.

    A film with no date for a given release kind is the common case, not an error — most
    have no physical date until long after release. Unparseable is also None: one bad
    field must not blank a week of calendar.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    # Radarr sends some dates without a timezone. Treating a naive one as UTC keeps every
    # comparison in this module against one clock rather than crashing on the mix.
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _library_movie(item: dict) -> RadarrMovie:
    """One `/movie` entry -> RadarrMovie. Shared by the full list and the by-tmdb lookup
    so the two can never drift in what they read."""
    return RadarrMovie(
        tmdb_id=item.get("tmdbId", 0),
        title=item.get("title", ""),
        year=item.get("year"),
        has_file=bool(item.get("hasFile", False)),
        imdb_id=item.get("imdbId"),
        radarr_id=item.get("id"),
        file_quality=_file_quality(item),
        quality_profile_id=item.get("qualityProfileId"),
        poster_url=_image_from(item.get("images", []), "poster"),
        title_slug=item.get("titleSlug"),
    )


def _lookup_result(item: dict) -> RadarrLookupResult:
    return RadarrLookupResult(
        tmdb_id=item.get("tmdbId", 0),
        title=item.get("title", ""),
        year=item.get("year"),
        overview=item.get("overview"),
        poster_url=_image_from(item.get("images", []), "poster"),
        genres=tuple(item.get("genres", [])),
        imdb_id=item.get("imdbId"),
        rating=_rating_from(item.get("ratings", {})),
    )


def _file_quality(item: dict) -> str | None:
    """The downloaded file's quality name, e.g. 'Bluray-1080p', if the movie has one."""
    movie_file = item.get("movieFile") or {}
    quality = movie_file.get("quality") or {}
    inner = quality.get("quality") or {}
    return inner.get("name")


def _rating_from(ratings: dict) -> float | None:
    # Radarr v3 ratings look like {"tmdb": {"value": 7.5}, "imdb": {"value": 8.1}} or
    # an older flat {"value": 7.5}. Prefer TMDB, then IMDb, then any generic value.
    for source in ("tmdb", "imdb"):
        entry = ratings.get(source)
        if isinstance(entry, dict) and entry.get("value") is not None:
            return float(entry["value"])
    if ratings.get("value") is not None:
        return float(ratings["value"])
    return None


class RadarrClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        verify: bool | str = True,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._verify = verify
        self._timeout = timeout
        self._in_session = False
        self._session_client: httpx.AsyncClient | None = None

    @asynccontextmanager
    async def session(self) -> AsyncIterator[None]:
        """Share one HTTP client between every call made inside the block.

        A run reads the library and then looks up each charted title, and each call used to
        build and tear down a client of its own: eleven for a ten-film chart. The client is
        made by the first call that needs one, so a failure to build it is reported exactly
        as it is for a single call, and it is closed on the way out however the block ends.
        Outside a session nothing changes: one call, one client.
        """
        if self._in_session:
            yield  # already inside one: the outer block owns the client
            return
        self._in_session = True
        try:
            yield
        finally:
            self._in_session = False
            client, self._session_client = self._session_client, None
            if client is not None:
                await client.aclose()

    async def _send(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        if not self._in_session:
            async with self._client() as client:
                return await client.request(method, path, **kwargs)
        # No await between the check and the assignment, so overlapping lookups share one.
        if self._session_client is None:
            self._session_client = self._client()
        return await self._session_client.request(method, path, **kwargs)

    def _httpx_verify(self) -> bool | ssl.SSLContext:
        # A CA-file path is turned into an SSLContext (httpx deprecates str paths).
        if isinstance(self._verify, str):
            return ssl.create_default_context(cafile=self._verify)
        return self._verify

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=f"{self._base_url}{API_PREFIX}",
            headers={API_KEY_HEADER: self._api_key},
            timeout=home_server_timeout(self._timeout),
            verify=self._httpx_verify(),
        )

    async def _request(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        try:
            response = await self._send(method, path, **kwargs)
        except (httpx.ConnectError, OSError) as exc:
            # OSError covers ssl.SSLError and a misconfigured CA path (a directory or a
            # missing file) raised while building the SSL context — degrade to
            # "unreachable" rather than 500-ing every page that touches Radarr.
            raise RadarrConnectionError(f"cannot reach Radarr at {self._base_url}: {exc}") from exc
        except httpx.HTTPError as exc:
            raise RadarrConnectionError(f"request to Radarr failed: {exc}") from exc

        if response.status_code in (401, 403):
            raise RadarrAuthError("Radarr rejected the API key")
        if response.status_code >= 400:
            raise RadarrError(f"Radarr returned HTTP {response.status_code}")
        return response

    @staticmethod
    def _json(response: httpx.Response) -> object:
        """Parse a Radarr response body, mapping a non-JSON 200 to RadarrError.

        A proxy in front of Radarr can answer any path with an HTML login or error
        page; every caller catches RadarrError, while JSONDecodeError escapes to a
        500 (web) or an unrecorded crash (scheduler).
        """
        try:
            return response.json()
        except ValueError as exc:
            raise RadarrError("Radarr returned a non-JSON response") from exc

    @staticmethod
    def _json_list(response: httpx.Response) -> list:
        """Same, for the endpoints whose answer is iterated straight away.

        A bare `for item in ...` over a dict silently yields its KEYS, so a shape
        surprise would become wrong data rather than a caught error.
        """
        items = RadarrClient._json(response)
        if not isinstance(items, list):
            raise RadarrError("unexpected Radarr response shape")
        return items

    async def system_status(self) -> dict:
        """Used by the Settings 'Test Connection' button to prove reachability + key."""
        response = await self._request("GET", "/system/status")
        return self._json(response)

    async def queue(self) -> dict[int, float]:
        """How far along each queued download is, as a percentage, keyed by Radarr's own
        movie id.

        Keyed that way because it is what the queue reports and what a card already holds
        for the box it is on — the queue does not carry a TMDB id. Bounded by one page:
        this decorates a grid, and a queue longer than the page is a queue whose tail is
        not what anyone is looking at.

        Defensive in the same way the list endpoints are, and for the same reason — a
        proxy can answer this path with anything. A record Radarr has not sized yet is 0%,
        not a division by zero; several records for one film take the LOWEST, since a film
        is no nearer than its slowest part.
        """
        response = await self._request(
            "GET", "/queue", params={"pageSize": QUEUE_PAGE_SIZE}
        )
        payload = self._json(response)
        if not isinstance(payload, dict) or not isinstance(payload.get("records"), list):
            raise RadarrError("unexpected Radarr queue response shape")
        progress = QueueProgress()
        progress.complete = queue_is_complete(
            payload, len(payload["records"]), QUEUE_PAGE_SIZE
        )
        for record in payload["records"]:
            if not isinstance(record, dict):
                continue
            movie_id = record.get("movieId")
            size, left = record.get("size"), record.get("sizeleft")
            if not isinstance(movie_id, int) or isinstance(movie_id, bool):
                continue
            if not isinstance(size, int | float) or not isinstance(left, int | float):
                continue
            # max(0, ...) because Radarr reports sizeleft > size briefly while it revises
            # an estimate, and a negative percentage would render as a negative fill.
            percent = 0.0 if size <= 0 else max(0.0, min(100.0, 100 * (1 - left / size)))
            progress[movie_id] = min(progress.get(movie_id, percent), percent)
        return progress

    async def list_movies(self) -> list[RadarrMovie]:
        response = await self._request("GET", "/movie")
        return readable_rows(_library_movie, self._json_list(response), RadarrError)

    async def movie_by_tmdb(self, tmdb_id: int) -> RadarrMovie | None:
        """One library entry by TMDB id, or None when Radarr does not have it.

        `GET /movie?tmdbId=` instead of pulling the whole library to answer a question
        about a single film. Verified against a live Radarr before being adopted: the
        filter returns exactly the requested film, an empty list for one it does not
        hold, and an unrecognised parameter still returns everything — the control that
        distinguishes a real filter from `/credit`'s silently ignored one.

        None means "Radarr answered, and does not have it". A failure to reach Radarr
        raises, so the caller can tell "not in the library" from "could not look".
        """
        response = await self._request("GET", "/movie", params={"tmdbId": tmdb_id})
        matches = readable_rows(_library_movie, self._json_list(response), RadarrError)
        return matches[0] if matches else None

    async def upgrade_movie(self, radarr_id: int, quality_profile_id: int) -> None:
        """Point an existing movie at a new quality profile and trigger a search.

        Used to fetch a different quality of a title already in the library — never
        to create a duplicate.
        """
        movie = self._json(await self._request("GET", f"/movie/{radarr_id}"))
        if not isinstance(movie, dict):
            # PUT below sends this back to Radarr; a non-object would rewrite the
            # movie record with whatever shape arrived.
            raise RadarrError("unexpected Radarr response shape")
        movie["qualityProfileId"] = quality_profile_id
        movie["monitored"] = True
        await self._request("PUT", f"/movie/{radarr_id}", json=movie)
        # The profile change above is the meaningful state change; kicking off the search
        # is best-effort — Radarr will pick the movie up on its own schedule anyway — so a
        # failed command must not report the (successful) upgrade as failed.
        try:
            await self._request(
                "POST", "/command", json={"name": "MoviesSearch", "movieIds": [radarr_id]}
            )
        except RadarrError:
            pass

    async def lookup(self, term: str) -> list[RadarrLookupResult]:
        response = await self._request("GET", "/movie/lookup", params={"term": term})
        return readable_rows(_lookup_result, self._json_list(response), RadarrError)

    async def movie_detail(self, tmdb_id: int) -> MovieDetail:
        """One film by TMDB id — a direct lookup, not a title search."""
        response = await self._request(
            "GET", "/movie/lookup/tmdb", params={"tmdbId": tmdb_id}
        )
        # Everything below turns a surprising response into RadarrError. The caller
        # catches that and renders "details unavailable"; AttributeError or
        # JSONDecodeError would escape it and become a 500 page instead.
        item = self._json(response)
        # Radarr v3 answers this with an object (verified live), but the shape is not
        # contractual across versions. An empty list raises rather than becoming a blank
        # record: "no film" is a failure to answer, not an answer.
        if isinstance(item, list):
            item = item[0] if item else None
        if not isinstance(item, dict):
            raise RadarrError("unexpected /movie/lookup/tmdb response shape")
        images = item.get("images", [])
        language = item.get("originalLanguage") or {}
        return MovieDetail(
            tmdb_id=item.get("tmdbId", tmdb_id),
            title=item.get("title", ""),
            year=item.get("year"),
            overview=item.get("overview"),
            poster_url=_image_from(images, "poster"),
            backdrop_url=_image_from(images, "fanart"),
            genres=tuple(item.get("genres", [])),
            imdb_id=item.get("imdbId"),
            runtime_minutes=item.get("runtime") or None,
            certification=item.get("certification") or None,
            studio=item.get("studio") or None,
            original_language=language.get("name"),
            status=item.get("status"),
            website=item.get("website") or None,
            trailer_id=item.get("youTubeTrailerId") or None,
            ratings=_ratings_from(item.get("ratings", {})),
        )

    async def credits(self, radarr_id: int) -> tuple[tuple[CreditPerson, ...], ...]:
        """(cast, crew) for a movie in the library, ordered as Radarr returns them.

        Radarr only answers this for an added movie: passing tmdbId instead of movieId
        returns every credit in the database rather than an error, so the caller must
        already hold a real Radarr id.
        """
        response = await self._request("GET", "/credit", params={"movieId": radarr_id})
        cast: list[CreditPerson] = []
        crew: list[CreditPerson] = []
        for entry in self._json_list(response):
            person = CreditPerson(
                name=entry.get("personName", ""),
                role=entry.get("character") or entry.get("job") or None,
                headshot_url=_image_from(entry.get("images", []), "headshot"),
            )
            if not person.name:
                continue
            (cast if entry.get("type") == "cast" else crew).append(person)
        return tuple(cast), tuple(crew)

    async def add_movie(
        self,
        *,
        tmdb_id: int,
        title: str,
        year: int | None,
        quality_profile_id: int,
        root_folder_path: str,
        monitored: bool = True,
        search_on_add: bool = True,
        minimum_availability: str = "released",
    ) -> RadarrMovie:
        payload = {
            "tmdbId": tmdb_id,
            "title": title,
            "year": year,
            "qualityProfileId": quality_profile_id,
            "rootFolderPath": root_folder_path,
            "monitored": monitored,
            "minimumAvailability": minimum_availability,
            "addOptions": {"searchForMovie": search_on_add},
        }
        response = await self._request("POST", "/movie", json=payload)
        item = self._json(response)
        if not isinstance(item, dict):
            # The add may well have succeeded, but we cannot describe what was created.
            raise RadarrError("unexpected Radarr response shape")
        return RadarrMovie(
            tmdb_id=item.get("tmdbId", tmdb_id),
            title=item.get("title", title),
            year=item.get("year", year),
            has_file=bool(item.get("hasFile", False)),
            imdb_id=item.get("imdbId"),
        )

    async def calendar(self, start: datetime, end: datetime) -> list[RadarrRelease]:
        """Films with a release date between two instants.

        `unmonitored=false` so the calendar shows what this Radarr is actually working
        towards. One film can yield several entries — see RadarrRelease.
        """
        response = await self._request(
            "GET",
            "/calendar",
            params={
                "start": start.isoformat(),
                "end": end.isoformat(),
                "unmonitored": "false",
            },
        )
        releases: list[RadarrRelease] = []
        for item in self._json_list(response):
            if not isinstance(item, dict):
                continue
            radarr_id = item.get("id")
            if not isinstance(radarr_id, int) or isinstance(radarr_id, bool):
                continue
            for release_kind in RELEASE_KINDS:
                when = _release_date(item.get(release_kind))
                if when is None or not (start <= when <= end):
                    # Radarr answers on whichever date matched; the others may sit
                    # outside the window entirely and are not this week's news.
                    continue
                releases.append(
                    RadarrRelease(
                        radarr_id=radarr_id,
                        tmdb_id=item.get("tmdbId") if isinstance(item.get("tmdbId"), int) else None,
                        title=item.get("title") or "",
                        year=item.get("year") if isinstance(item.get("year"), int) else None,
                        release_kind=release_kind,
                        when=when,
                        has_file=bool(item.get("hasFile", False)),
                        monitored=bool(item.get("monitored", False)),
                    )
                )
        return releases

    async def quality_profiles(self) -> list[tuple[int, str]]:
        response = await self._request("GET", "/qualityprofile")
        try:
            return [(item["id"], item["name"]) for item in self._json_list(response)]
        except (KeyError, TypeError) as exc:
            # An entry without id/name is as unusable as no answer at all, and this
            # feeds the Settings dropdowns rather than a page that can shrug it off.
            raise RadarrError("unexpected Radarr quality-profile shape") from exc

    async def root_folders(self) -> list[str]:
        response = await self._request("GET", "/rootfolder")
        try:
            return [item["path"] for item in self._json_list(response)]
        except (KeyError, TypeError) as exc:
            raise RadarrError("unexpected Radarr root-folder shape") from exc


# How long a page may reuse a Radarr library it just read. Every Library, report and search
# view used to download every film the server holds — the whole of GET /movie, every time,
# which grows with the library. A minute keeps a film's "in Radarr" state close to live, and
# every add or upgrade made from this app clears its connection at once, so nothing the user
# just did waits out the minute. The download queue is never cached; progress stays live.
LIBRARY_SNAPSHOT_SECONDS = 60.0


class LibrarySnapshots:
    """Recent full-library reads, per connection, for the pages that decorate with them.

    Deliberately NOT read by the weekly run: deciding whether a film is in the library is
    that run's whole job, and it reads the library fresh. The run does hand that read over
    afterwards, so the page it redirects to need not download the same list again. Only
    successful reads are kept — a connection that failed is the backoff's business, not
    this cache's.

    A read takes time, and an Add, an edit or a restore can land while it is in flight.
    `version` before the read and `put(..., since=...)` after it keep a read that began
    before such a change from being published over it.

    Built once per app on `app.state`. `forget` is called from the sync Settings routes in
    FastAPI's threadpool; a single dict pop is atomic, so that needs no lock.
    """

    def __init__(self, ttl_seconds: float = LIBRARY_SNAPSHOT_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._entries: dict[str, tuple[float, dict[int, RadarrMovie]]] = {}
        self._read_at: dict[str, float] = {}
        # How many times each connection's read was dropped, and how many times all were.
        self._forgotten: dict[str, int] = {}
        self._cleared = 0

    def get(self, app_id: str) -> dict[int, RadarrMovie] | None:
        """A fresh copy of the last read, or None once it is older than the TTL.

        A copy, so a caller that edits what it was handed cannot change what the next
        page is told. The films themselves are frozen, so a shallow copy is enough.
        """
        entry = self._entries.get(app_id)
        if entry is None or time.monotonic() - entry[0] >= self._ttl:
            return None
        return dict(entry[1])

    def version(self, app_id: str) -> tuple[int, int]:
        """What to take before reading a library and hand back to `put` as `since`."""
        return (self._cleared, self._forgotten.get(app_id, 0))

    def put(
        self,
        app_id: str,
        library: dict[int, RadarrMovie],
        *,
        since: tuple[int, int] | None = None,
    ) -> bool:
        """Keep a read. False, keeping nothing, when the connection was written to, edited
        or restored after `since` was taken: the read may predate that change."""
        if since is not None and since != self.version(app_id):
            return False
        self._entries[app_id] = (time.monotonic(), dict(library))
        self._read_at[app_id] = time.time()
        return True

    def last_read(self, app_id: str) -> tuple[dict[int, RadarrMovie], float] | None:
        """The last read and when it happened, however old. For a page that may not ask Radarr
        and says how old its answer is. Gone at a restart, since these live in memory."""
        entry = self._entries.get(app_id)
        return (dict(entry[1]), self._read_at[app_id]) if entry is not None else None

    def forget(self, app_id: str) -> None:
        """Drop one connection's read — it was just written to, edited, or removed."""
        self._entries.pop(app_id, None)
        self._forgotten[app_id] = self._forgotten.get(app_id, 0) + 1

    def clear(self) -> None:
        """Drop every read — a restore may have replaced every connection."""
        self._entries.clear()
        self._cleared += 1
