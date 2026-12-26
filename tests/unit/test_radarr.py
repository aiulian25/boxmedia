"""Step 9 test: API behavior via respx + real TLS validation via trustme."""

from __future__ import annotations

import asyncio
import json
import ssl
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest
import respx
import trustme

from app.services.radarr import (
    CONNECT_TIMEOUT_SECONDS,
    QUEUE_PAGE_SIZE,
    LibrarySnapshots,
    RadarrAuthError,
    RadarrClient,
    RadarrConnectionError,
    RadarrError,
    RadarrMovie,
    _image_from,
    build_verify,
    home_server_timeout,
)

BASE_URL = "http://radarr.local:7878"
API = f"{BASE_URL}/api/v3"


# --- API behavior (respx) ---


@respx.mock
async def test_system_status_returns_json() -> None:
    respx.get(f"{API}/system/status").mock(
        return_value=httpx.Response(200, json={"version": "5.2.0"})
    )
    client = RadarrClient(BASE_URL, "apikey")
    assert (await client.system_status())["version"] == "5.2.0"


@respx.mock
async def test_list_movies_maps_fields() -> None:
    respx.get(f"{API}/movie").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"tmdbId": 693134, "title": "Dune: Part Two", "year": 2024, "hasFile": True},
                {"tmdbId": 872585, "title": "Oppenheimer", "year": 2023, "hasFile": False},
            ],
        )
    )
    movies = await RadarrClient(BASE_URL, "apikey").list_movies()
    assert movies[0].tmdb_id == 693134
    assert movies[0].has_file is True
    assert movies[1].has_file is False


@respx.mock
async def test_lookup_extracts_poster_and_genres() -> None:
    respx.get(f"{API}/movie/lookup").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "tmdbId": 12345,
                    "title": "Neon Rain",
                    "year": 2025,
                    "overview": "A city that never sleeps.",
                    "genres": ["Action", "Sci-Fi"],
                    "images": [
                        {"coverType": "fanart", "remoteUrl": "http://x/fan.jpg"},
                        {"coverType": "poster", "remoteUrl": "http://x/poster.jpg"},
                    ],
                    "imdbId": "tt9999999",
                }
            ],
        )
    )
    results = await RadarrClient(BASE_URL, "apikey").lookup("Neon Rain")
    assert results[0].poster_url == "http://x/poster.jpg"
    assert results[0].genres == ("Action", "Sci-Fi")


@respx.mock
async def test_add_movie_posts_payload() -> None:
    route = respx.post(f"{API}/movie").mock(
        return_value=httpx.Response(201, json={"tmdbId": 12345, "title": "Neon Rain", "year": 2025})
    )
    added = await RadarrClient(BASE_URL, "apikey").add_movie(
        tmdb_id=12345,
        title="Neon Rain",
        year=2025,
        quality_profile_id=4,
        root_folder_path="/movies",
    )
    assert added.tmdb_id == 12345
    sent = json.loads(route.calls.last.request.content)
    assert sent["qualityProfileId"] == 4
    assert sent["addOptions"]["searchForMovie"] is True


@respx.mock
async def test_upgrade_ignores_failed_search_command() -> None:
    # The profile PUT is the real state change; a failed search kick must not raise.
    respx.get(f"{API}/movie/7").mock(
        return_value=httpx.Response(200, json={"id": 7, "qualityProfileId": 4, "monitored": True})
    )
    put = respx.put(f"{API}/movie/7").mock(return_value=httpx.Response(200, json={"id": 7}))
    command = respx.post(f"{API}/command").mock(return_value=httpx.Response(500))
    await RadarrClient(BASE_URL, "apikey").upgrade_movie(7, 5)  # does not raise
    assert put.called and command.called
    assert json.loads(put.calls.last.request.content)["qualityProfileId"] == 5


@respx.mock
async def test_upgrade_propagates_profile_put_failure() -> None:
    # A failure of the meaningful state change (the PUT) must still surface.
    respx.get(f"{API}/movie/7").mock(return_value=httpx.Response(200, json={"id": 7}))
    respx.put(f"{API}/movie/7").mock(return_value=httpx.Response(500))
    with pytest.raises(RadarrError):
        await RadarrClient(BASE_URL, "apikey").upgrade_movie(7, 5)


@respx.mock
async def test_401_maps_to_auth_error() -> None:
    respx.get(f"{API}/system/status").mock(return_value=httpx.Response(401))
    with pytest.raises(RadarrAuthError):
        await RadarrClient(BASE_URL, "wrong-key").system_status()


@respx.mock
async def test_connect_failure_maps_to_connection_error() -> None:
    respx.get(f"{API}/system/status").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(RadarrConnectionError):
        await RadarrClient(BASE_URL, "apikey").system_status()


def test_build_verify_translations() -> None:
    assert build_verify(tls_verify=True, ca_file=None) is True
    assert build_verify(tls_verify=True, ca_file="/ca.pem") == "/ca.pem"
    assert build_verify(tls_verify=False, ca_file=None) is False


async def test_bad_ca_path_degrades_to_connection_error() -> None:
    # verify pointing at a directory (e.g. an empty BM_TLS_CA_FILE that became ".")
    # must surface as RadarrConnectionError, not a bare IsADirectoryError/500.
    client = RadarrClient(BASE_URL, "apikey", verify="/")
    with pytest.raises(RadarrConnectionError):
        await client.system_status()


# --- Real TLS validation (trustme + a throwaway HTTPS server) ---


class _StatusHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        body = json.dumps({"version": "tls-test"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:  # silence test-server logging
        pass


@pytest.fixture
def tls_radarr(tmp_path: Path) -> Iterator[tuple[str, str]]:
    ca = trustme.CA()
    server_cert = ca.issue_cert("127.0.0.1")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_cert.configure_cert(context)

    httpd = HTTPServer(("127.0.0.1", 0), _StatusHandler)
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    ca_path = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(str(ca_path))
    try:
        yield f"https://127.0.0.1:{port}", str(ca_path)
    finally:
        httpd.shutdown()


async def test_self_signed_rejected_by_default(tls_radarr: tuple[str, str]) -> None:
    base_url, _ = tls_radarr
    client = RadarrClient(base_url, "apikey", verify=True)
    with pytest.raises(RadarrConnectionError):
        await client.system_status()


async def test_self_signed_accepted_with_ca_file(tls_radarr: tuple[str, str]) -> None:
    base_url, ca_path = tls_radarr
    client = RadarrClient(base_url, "apikey", verify=ca_path)
    assert (await client.system_status())["version"] == "tls-test"


@respx.mock
async def test_movie_by_tmdb_returns_the_single_match() -> None:
    respx.get(f"{API}/movie").mock(
        return_value=httpx.Response(200, json=[
            {"tmdbId": 693134, "title": "Dune: Part Two", "year": 2024,
             "hasFile": True, "id": 42, "qualityProfileId": 7}
        ])
    )
    movie = await RadarrClient(BASE_URL, "apikey").movie_by_tmdb(693134)
    assert movie is not None
    assert (movie.tmdb_id, movie.radarr_id, movie.has_file) == (693134, 42, True)
    assert movie.quality_profile_id == 7  # the credits call needs radarr_id; the UI the rest


@respx.mock
async def test_movie_by_tmdb_returns_none_when_radarr_does_not_have_it() -> None:
    # An empty list is a definite answer: "I looked, it is not here."
    respx.get(f"{API}/movie").mock(return_value=httpx.Response(200, json=[]))
    assert await RadarrClient(BASE_URL, "apikey").movie_by_tmdb(693134) is None


@respx.mock
async def test_movie_by_tmdb_raises_rather_than_reporting_absence() -> None:
    # A failure must never look like "not in the library" — that distinction is what
    # keeps the movie modal from lying about the user's own collection.
    respx.get(f"{API}/movie").mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(RadarrConnectionError):
        await RadarrClient(BASE_URL, "apikey").movie_by_tmdb(693134)


@pytest.mark.parametrize(
    ("images", "expected"),
    [
        ([], None),
        ([{"coverType": "poster", "remoteUrl": "http://r/p.jpg", "url": "/local.jpg"}],
         "http://r/p.jpg"),                                   # remoteUrl wins
        ([{"coverType": "poster", "url": "/local.jpg"}], "/local.jpg"),   # falls back
        ([{"coverType": "poster", "remoteUrl": None, "url": "/local.jpg"}], "/local.jpg"),
        ([{"coverType": "fanart", "remoteUrl": "http://r/b.jpg"}], None),  # wrong type
        ([{"coverType": "fanart", "remoteUrl": "http://r/b.jpg"},
          {"coverType": "poster", "remoteUrl": "http://r/p.jpg"}], "http://r/p.jpg"),
        ([{"coverType": "poster"}], None),
        ([{}], None),
    ],
)
def test_image_from_picks_the_requested_cover_type(
    images: list[dict], expected: str | None
) -> None:
    """Pins the behaviour that _poster_from_images used to duplicate.

    Every cover type — poster, fanart, headshot — now resolves through this one function,
    so a future fallback added here reaches all three instead of one.
    """
    assert _image_from(images, "poster") == expected


@respx.mock
async def test_movie_detail_parses_the_documented_object_shape() -> None:
    respx.get(f"{API}/movie/lookup/tmdb").mock(
        return_value=httpx.Response(200, json={"tmdbId": 693134, "title": "Dune: Part Two"})
    )
    detail = await RadarrClient(BASE_URL, "apikey").movie_detail(693134)
    assert (detail.tmdb_id, detail.title) == (693134, "Dune: Part Two")


@respx.mock
async def test_movie_detail_accepts_a_single_element_list() -> None:
    # A version that wraps the answer in a list is handled rather than crashing on .get.
    respx.get(f"{API}/movie/lookup/tmdb").mock(
        return_value=httpx.Response(200, json=[{"tmdbId": 693134, "title": "Dune: Part Two"}])
    )
    detail = await RadarrClient(BASE_URL, "apikey").movie_detail(693134)
    assert detail.title == "Dune: Part Two"


@pytest.mark.parametrize("body", [[], "a string", 42, True])
@respx.mock
async def test_movie_detail_raises_radarr_error_on_any_other_shape(body: object) -> None:
    """Must be RadarrError specifically: the caller catches that and renders "details
    unavailable", while an AttributeError would escape as a 500 page.

    An empty list raises rather than becoming a blank record — "no film" is a failure to
    answer, and a card with no title claiming to be a film is worse than saying so.
    """
    respx.get(f"{API}/movie/lookup/tmdb").mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(RadarrError):
        await RadarrClient(BASE_URL, "apikey").movie_detail(693134)


@respx.mock
async def test_movie_detail_raises_radarr_error_on_a_json_null() -> None:
    respx.get(f"{API}/movie/lookup/tmdb").mock(
        return_value=httpx.Response(
            200, content=b"null", headers={"content-type": "application/json"}
        )
    )
    with pytest.raises(RadarrError):
        await RadarrClient(BASE_URL, "apikey").movie_detail(693134)


@pytest.mark.parametrize("body", [b"", b"<html>gateway error</html>"])
@respx.mock
async def test_movie_detail_raises_radarr_error_on_a_non_json_body(body: bytes) -> None:
    """A 200 with an empty or HTML body — a proxy in front of Radarr, or a truncated
    response. JSONDecodeError is a ValueError, which the caller does not catch either."""
    respx.get(f"{API}/movie/lookup/tmdb").mock(return_value=httpx.Response(200, content=body))
    with pytest.raises(RadarrError):
        await RadarrClient(BASE_URL, "apikey").movie_detail(693134)


# --- a 200 that isn't JSON (Step 1) ---

# What a reverse proxy or captive portal in front of Radarr actually answers with.
PROXY_LOGIN_PAGE = "<html><body><h1>Sign in to continue</h1></body></html>"


@respx.mock
@pytest.mark.parametrize(
    ("path", "call"),
    [
        ("/system/status", lambda client: client.system_status()),
        ("/movie", lambda client: client.list_movies()),
        ("/movie", lambda client: client.movie_by_tmdb(693134)),
        ("/movie/lookup", lambda client: client.lookup("Dune")),
        ("/movie/lookup/tmdb", lambda client: client.movie_detail(693134)),
        ("/credit", lambda client: client.credits(7)),
        ("/qualityprofile", lambda client: client.quality_profiles()),
        ("/rootfolder", lambda client: client.root_folders()),
    ],
)
async def test_a_non_json_200_is_a_radarr_error(path: str, call) -> None:  # noqa: ANN001
    """Every read endpoint, not just /movie/lookup/tmdb.

    JSONDecodeError is not a RadarrError, so it escapes every caller: the dashboard
    500s and a scheduled run dies with no report written.
    """
    respx.get(f"{API}{path}").mock(return_value=httpx.Response(200, text=PROXY_LOGIN_PAGE))
    with pytest.raises(RadarrError):
        await call(RadarrClient(BASE_URL, "apikey"))


@respx.mock
async def test_a_non_json_200_on_add_is_a_radarr_error() -> None:
    respx.get(f"{API}/movie").mock(return_value=httpx.Response(200, json=[]))
    respx.post(f"{API}/movie").mock(return_value=httpx.Response(201, text=PROXY_LOGIN_PAGE))
    with pytest.raises(RadarrError):
        await RadarrClient(BASE_URL, "apikey").add_movie(
            tmdb_id=1, title="X", year=2026, quality_profile_id=4, root_folder_path="/movies"
        )


@respx.mock
async def test_a_non_json_200_on_upgrade_is_a_radarr_error() -> None:
    respx.get(f"{API}/movie/7").mock(return_value=httpx.Response(200, text=PROXY_LOGIN_PAGE))
    put = respx.put(f"{API}/movie/7").mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(RadarrError):
        await RadarrClient(BASE_URL, "apikey").upgrade_movie(7, 5)
    assert not put.called  # nothing was written back to Radarr


@respx.mock
@pytest.mark.parametrize(
    ("path", "call"),
    [
        ("/movie", lambda client: client.list_movies()),
        ("/movie/lookup", lambda client: client.lookup("Dune")),
        ("/credit", lambda client: client.credits(7)),
        ("/qualityprofile", lambda client: client.quality_profiles()),
        ("/rootfolder", lambda client: client.root_folders()),
    ],
)
async def test_an_object_where_a_list_belongs_is_refused(path: str, call) -> None:  # noqa: ANN001
    """Iterating a dict yields its KEYS — a shape surprise would become wrong data
    (e.g. a library of zero movies read as "Radarr has nothing") rather than an error."""
    respx.get(f"{API}{path}").mock(
        return_value=httpx.Response(200, json={"error": "not authorised"})
    )
    with pytest.raises(RadarrError):
        await call(RadarrClient(BASE_URL, "apikey"))


@respx.mock
async def test_a_profile_without_a_name_is_refused() -> None:
    # These feed the Settings "Adds as" dropdown; a half-formed entry is unusable.
    respx.get(f"{API}/qualityprofile").mock(
        return_value=httpx.Response(200, json=[{"id": 4}])
    )
    with pytest.raises(RadarrError):
        await RadarrClient(BASE_URL, "apikey").quality_profiles()


@respx.mock
async def test_a_json_list_where_the_movie_record_belongs_is_refused() -> None:
    """Valid JSON, wrong shape — the case `_json` alone cannot catch.

    upgrade_movie mutates this object and PUTs it straight back, so a list would
    either crash with TypeError or overwrite the Radarr record with a bad shape.
    """
    respx.get(f"{API}/movie/7").mock(return_value=httpx.Response(200, json=[]))
    put = respx.put(f"{API}/movie/7").mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(RadarrError):
        await RadarrClient(BASE_URL, "apikey").upgrade_movie(7, 5)
    assert not put.called


@respx.mock
async def test_a_json_list_from_add_movie_is_refused() -> None:
    respx.post(f"{API}/movie").mock(return_value=httpx.Response(201, json=[]))
    with pytest.raises(RadarrError):
        await RadarrClient(BASE_URL, "apikey").add_movie(
            tmdb_id=1, title="X", year=2026, quality_profile_id=4, root_folder_path="/movies"
        )


# --- the download queue (F13) ---


def _client() -> RadarrClient:
    return RadarrClient(BASE_URL, "apikey")


@respx.mock
async def test_the_queue_reports_progress_per_movie() -> None:
    """580MB left of 1GB is 42% done. The client returns the percentage rather than the
    byte counts: every caller wants the same derived figure, and deriving it twice is how
    two pages come to disagree."""
    respx.get(f"{API}/queue").mock(return_value=httpx.Response(200, json={"records": [
        {"movieId": 7, "size": 1_000_000_000, "sizeleft": 580_000_000},
        {"movieId": 9, "size": 2_000_000_000, "sizeleft": 0},
    ]}))

    progress = await _client().queue()

    assert round(progress[7]) == 42
    assert progress[9] == 100.0


@respx.mock
async def test_a_record_radarr_has_not_sized_is_zero_not_a_crash() -> None:
    """Radarr reports size 0 between grabbing a release and learning how big it is."""
    respx.get(f"{API}/queue").mock(return_value=httpx.Response(200, json={"records": [
        {"movieId": 7, "size": 0, "sizeleft": 0},
    ]}))

    assert await _client().queue() == {7: 0.0}


@respx.mock
async def test_progress_is_clamped_to_the_possible() -> None:
    """Radarr briefly reports sizeleft above size while it revises an estimate, and a
    negative percentage would draw a negative fill."""
    respx.get(f"{API}/queue").mock(return_value=httpx.Response(200, json={"records": [
        {"movieId": 7, "size": 100, "sizeleft": 150},
        {"movieId": 8, "size": 100, "sizeleft": -10},
    ]}))

    progress = await _client().queue()

    assert progress[7] == 0.0
    assert progress[8] == 100.0


@respx.mock
async def test_two_records_for_one_film_take_the_slower() -> None:
    """A film is no nearer than its slowest part."""
    respx.get(f"{API}/queue").mock(return_value=httpx.Response(200, json={"records": [
        {"movieId": 7, "size": 100, "sizeleft": 70},   # 30% — listed FIRST, so a
        {"movieId": 7, "size": 100, "sizeleft": 10},   # 90%   last-wins fold would say 90
    ]}))

    assert round((await _client().queue())[7]) == 30


@respx.mock
async def test_unusable_queue_records_are_skipped_not_guessed() -> None:
    """The queue is scraped-shaped data like any other Radarr answer: a record missing its
    ids is dropped, and the rest of the page still gets its progress."""
    respx.get(f"{API}/queue").mock(return_value=httpx.Response(200, json={"records": [
        {"size": 100, "sizeleft": 50},                      # no movieId
        {"movieId": "7", "size": 100, "sizeleft": 50},       # id as a string
        {"movieId": 8, "sizeleft": 50},                      # no size
        "not a record",
        {"movieId": 9, "size": 100, "sizeleft": 25},         # the only usable one
    ]}))

    assert await _client().queue() == {9: 75.0}


@respx.mock
async def test_a_queue_that_is_not_a_queue_raises_rather_than_returning_nothing() -> None:
    """A proxy can answer this path with anything. An empty dict would mean "nothing is
    downloading", which is a different claim from "we could not look" — so the shape
    surprise is raised, exactly as the list endpoints raise theirs."""
    for body in ([], {"items": []}, {"records": "no"}):
        respx.get(f"{API}/queue").mock(return_value=httpx.Response(200, json=body))
        with pytest.raises(RadarrError):
            await _client().queue()


@respx.mock
async def test_the_queue_is_asked_for_one_bounded_page() -> None:
    """An unbounded page is a request whose size Radarr decides."""
    route = respx.get(f"{API}/queue").mock(
        return_value=httpx.Response(200, json={"records": []})
    )

    await _client().queue()

    assert route.calls.last.request.url.params["pageSize"] == str(QUEUE_PAGE_SIZE)


# --- a dead home server is found out fast, and read time is left alone ---


@pytest.mark.parametrize(
    "client",
    [
        pytest.param(lambda: RadarrClient("http://r.local", "k", timeout=4.0), id="radarr"),
        pytest.param(lambda: __import__("app.services.sonarr", fromlist=["SonarrClient"])
                     .SonarrClient("http://s.local", "k", timeout=4.0), id="sonarr"),
        pytest.param(lambda: __import__("app.services.mediaserver", fromlist=["PlexClient"])
                     .PlexClient("http://p.local", "t", timeout=4.0), id="plex"),
        pytest.param(lambda: __import__("app.services.mediaserver", fromlist=["JellyfinClient"])
                     .JellyfinClient("http://j.local", "t", timeout=4.0), id="jellyfin"),
    ],
)
def test_every_home_server_client_connects_fast_and_reads_patiently(client) -> None:
    """One number for both made a box that was not there cost the whole read budget to
    discover — measured at 3.1s for a LAN address with nothing behind it, on every page."""
    timeout = client()._client().timeout

    assert timeout.connect == CONNECT_TIMEOUT_SECONDS
    assert timeout.read == 4.0


def test_the_connect_limit_never_exceeds_the_whole_request() -> None:
    assert home_server_timeout(1.0).connect == 1.0


# --- a page reuses a library it just read, and forgets it the moment it changes ---


def _films(*tmdb_ids: int) -> dict:
    return {tmdb: RadarrMovie(tmdb_id=tmdb, title=f"Film {tmdb}", year=2026, has_file=False)
            for tmdb in tmdb_ids}


def test_a_library_read_is_reused_until_it_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr("app.services.radarr.time.monotonic", lambda: clock[0])
    snapshots = LibrarySnapshots(ttl_seconds=60.0)
    snapshots.put("app-1", _films(1, 2))

    clock[0] += 59
    assert set(snapshots.get("app-1")) == {1, 2}
    clock[0] += 2
    assert snapshots.get("app-1") is None


def test_forgetting_a_connection_drops_only_that_one() -> None:
    snapshots = LibrarySnapshots()
    snapshots.put("app-1", _films(1))
    snapshots.put("app-2", _films(2))

    snapshots.forget("app-1")

    assert snapshots.get("app-1") is None
    assert set(snapshots.get("app-2")) == {2}


def test_a_page_editing_what_it_was_handed_cannot_change_the_next_page() -> None:
    snapshots = LibrarySnapshots()
    snapshots.put("app-1", _films(1))

    snapshots.get("app-1").clear()

    assert set(snapshots.get("app-1")) == {1}


# --- whether the queue answered in full ---


@pytest.mark.parametrize(
    ("payload", "complete"),
    [
        ({"totalRecords": 1, "records": [{"movieId": 7, "size": 10, "sizeleft": 5}]}, True),
        ({"totalRecords": 0, "records": []}, True),
        ({"totalRecords": 250, "records": [{"movieId": 7, "size": 10, "sizeleft": 5}]}, False),
        ({"records": [{"movieId": 7, "size": 10, "sizeleft": 5}]}, True),
        ({"records": [{"movieId": n, "size": 1, "sizeleft": 0} for n in range(QUEUE_PAGE_SIZE)]},
         False),
        ({"totalRecords": "lots", "records": []}, True),
    ],
    ids=["whole", "empty", "truncated", "no-total-short", "no-total-full-page", "bad-total"],
)
@respx.mock
async def test_the_queue_says_whether_it_is_whole(payload: dict, complete: bool) -> None:
    respx.get(f"{API}/queue").mock(return_value=httpx.Response(200, json=payload))

    progress = await _client().queue()

    assert progress.complete is complete


# --- rows that cannot be read ---


@respx.mock
async def test_one_odd_library_row_costs_only_that_row() -> None:
    respx.get(f"{API}/movie").mock(return_value=httpx.Response(200, json=[
        {"tmdbId": 5, "title": "Good", "hasFile": True},
        7,
        {"tmdbId": 6, "title": "Odd", "images": 3},
    ]))

    assert [movie.tmdb_id for movie in await _client().list_movies()] == [5]


@pytest.mark.parametrize("body", [[1, "x", None], [{"tmdbId": 6, "images": 3}]], ids=repr)
@respx.mock
async def test_a_library_with_no_readable_row_is_a_failure_not_an_empty_library(
    body: list,
) -> None:
    respx.get(f"{API}/movie").mock(return_value=httpx.Response(200, json=body))

    with pytest.raises(RadarrError):
        await _client().list_movies()


@respx.mock
async def test_an_empty_library_is_still_empty_and_fine() -> None:
    respx.get(f"{API}/movie").mock(return_value=httpx.Response(200, json=[]))

    assert await _client().list_movies() == []


@respx.mock
async def test_a_surprising_answer_about_one_film_is_not_radarr_saying_it_lacks_it() -> None:
    """None means "it answered, and does not have it", which a card reads as Missing."""
    respx.get(f"{API}/movie").mock(return_value=httpx.Response(200, json={"oops": 1}))

    with pytest.raises(RadarrError):
        await _client().movie_by_tmdb(5)


@respx.mock
async def test_an_odd_lookup_row_costs_only_that_row() -> None:
    respx.get(f"{API}/movie/lookup").mock(return_value=httpx.Response(200, json=[
        {"tmdbId": 5, "title": "Good"}, {"tmdbId": 6, "genres": 3},
    ]))

    assert [result.tmdb_id for result in await _client().lookup("x")] == [5]



# --- one HTTP client per session ---


@pytest.fixture
def clients_made(monkeypatch: pytest.MonkeyPatch) -> list[httpx.AsyncClient]:
    """Every HTTP client the Radarr wrapper builds, counted apart from the requests it sends."""
    made: list[httpx.AsyncClient] = []

    class _Counted(httpx.AsyncClient):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr("app.services.radarr.httpx.AsyncClient", _Counted)
    return made


def _mock_library_and_lookup() -> tuple[respx.Route, respx.Route]:
    library = respx.get(f"{API}/movie").mock(return_value=httpx.Response(200, json=[]))
    lookup = respx.get(f"{API}/movie/lookup").mock(return_value=httpx.Response(200, json=[]))
    return library, lookup


@respx.mock
async def test_calls_outside_a_session_each_use_and_close_their_own_client(clients_made) -> None:
    """What every page does today, and must go on doing: one call, one client, closed."""
    _mock_library_and_lookup()
    client = RadarrClient(BASE_URL, "apikey")

    await client.list_movies()
    await client.lookup("Neon Rain")

    assert len(clients_made) == 2
    assert all(made.is_closed for made in clients_made)


@respx.mock
async def test_a_session_shares_one_client_between_all_its_calls(clients_made) -> None:
    """A run reads the library, then looks its titles up six at a time. Each call used to
    build and tear down a client of its own: eleven for a ten-film chart."""
    library, lookup = _mock_library_and_lookup()
    client = RadarrClient(BASE_URL, "apikey")

    async with client.session():
        await client.list_movies()
        await asyncio.gather(*[client.lookup(f"Film {number}") for number in range(10)])
        assert len(clients_made) == 1
        assert not clients_made[0].is_closed

    assert library.call_count == 1
    assert lookup.call_count == 10
    assert len(clients_made) == 1
    assert clients_made[0].is_closed


@respx.mock
async def test_a_session_closes_its_client_when_a_call_inside_it_fails(clients_made) -> None:
    respx.get(f"{API}/movie").mock(return_value=httpx.Response(500))
    client = RadarrClient(BASE_URL, "apikey")

    with pytest.raises(RadarrError):
        async with client.session():
            await client.list_movies()

    assert [made.is_closed for made in clients_made] == [True]


@respx.mock
async def test_a_session_closes_its_client_when_it_is_cancelled(clients_made) -> None:
    """A restore or a shutdown cancels a run in the middle of a lookup."""
    started = asyncio.Event()

    async def never_answers(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.Event().wait()
        return httpx.Response(200, json=[])

    respx.get(f"{API}/movie").mock(side_effect=never_answers)
    client = RadarrClient(BASE_URL, "apikey")

    async def run() -> None:
        async with client.session():
            await client.list_movies()

    task = asyncio.create_task(run())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert [made.is_closed for made in clients_made] == [True]


@respx.mock
async def test_a_session_that_made_no_call_builds_no_client(clients_made) -> None:
    async with RadarrClient(BASE_URL, "apikey").session():
        pass

    assert clients_made == []


@respx.mock
async def test_after_a_session_a_call_is_on_its_own_again(clients_made) -> None:
    _mock_library_and_lookup()
    client = RadarrClient(BASE_URL, "apikey")
    async with client.session():
        await client.list_movies()

    await client.list_movies()

    assert len(clients_made) == 2
    assert all(made.is_closed for made in clients_made)


async def test_a_bad_ca_path_inside_a_session_is_still_a_connection_error(tmp_path: Path) -> None:
    """The client is built by the first call, so failing to build it reads as it always did."""
    client = RadarrClient(BASE_URL, "apikey", verify=str(tmp_path / "missing-ca.pem"))

    with pytest.raises(RadarrConnectionError):
        async with client.session():
            await client.list_movies()


# --- a library read is not published over a change made while it was in flight ---


def _film(tmdb_id: int) -> RadarrMovie:
    return RadarrMovie(tmdb_id=tmdb_id, title=f"Film {tmdb_id}", year=2026, has_file=True)


def test_a_read_is_kept_when_nothing_changed_meanwhile() -> None:
    snapshots = LibrarySnapshots()
    seen = snapshots.version("app-1")

    assert snapshots.put("app-1", {1: _film(1)}, since=seen) is True
    assert snapshots.get("app-1") == {1: _film(1)}


@pytest.mark.parametrize("change", ["forget", "clear"])
def test_a_read_begun_before_a_write_is_not_published_after_it(change: str) -> None:
    """An Add, an edit or a restore drops the read. A download that began before it would
    otherwise arrive late and say, for the next minute, that the film is not there."""
    snapshots = LibrarySnapshots()
    seen = snapshots.version("app-1")
    getattr(snapshots, change)(*(["app-1"] if change == "forget" else []))

    assert snapshots.put("app-1", {1: _film(1)}, since=seen) is False
    assert snapshots.get("app-1") is None


def test_a_write_to_one_connection_does_not_block_another() -> None:
    snapshots = LibrarySnapshots()
    seen = snapshots.version("app-2")
    snapshots.forget("app-1")

    assert snapshots.put("app-2", {2: _film(2)}, since=seen) is True
    assert snapshots.get("app-1") is None  # one connection's read never answers for another
