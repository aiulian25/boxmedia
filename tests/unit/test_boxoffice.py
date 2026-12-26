"""Step 11 test: parse the fixture, fail loud on layout change + snapshot."""

from __future__ import annotations

import multiprocessing
from datetime import date
from pathlib import Path

import httpx
import pytest
import respx
from bs4.builder import ParserRejectedMarkup

from app.services import boxoffice
from app.services.boxoffice import (
    BOM_WEEKLY_URL,
    DOMESTIC_REGION,
    MAX_CHART_SIZE,
    MAX_RELEASE_LOOKUPS_PER_RUN,
    MAX_SNAPSHOTS,
    MIN_CHART_SIZE,
    MIN_EXPECTED_ROWS,
    REGIONS,
    RELEASE_IMDB_RE,
    SNAPSHOT_PREFIX,
    SNAPSHOT_SUFFIX,
    TOP_N,
    ChartScope,
    MalformedChartError,
    ScrapeError,
    WeekNotPublishedError,
    _clean_percent,
    _currency_prefix,
    _snapshot_failure,
    bom_week_id,
    clear_snapshots,
    fetch_release_imdb_id,
    fetch_weekly_chart,
    find_latest_week,
    format_gross,
    is_week_id,
    last_finished_week,
    list_snapshots,
    next_week_id,
    parse_chart,
    previous_week_id,
    snapshot_path,
    spans_multiple_years,
    validated_region,
    week_chart_url,
    week_chip_label,
)

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "bom_weekly.html"


def _fixture_html() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def test_parses_top_ten_from_fixture() -> None:
    entries = parse_chart(_fixture_html())
    assert len(entries) == 10  # 11 rows in fixture, capped at TOP_N
    top = entries[0]
    assert top.rank == 1
    assert top.title == "Dune: Part Two"
    # The weekly "Gross" column is used, not "Total Gross".
    assert top.gross_amount == 81_514_000
    assert top.weeks_in_release == 1


def test_the_supported_depth_range_is_one_to_thirty() -> None:
    """The one place these are written out rather than imported.

    Every other test derives its expectations from these constants, which makes them
    consistent at ANY value and therefore silent about which value is right — moving the
    bounds moves the code and the assertions together. This is the anchor: 1 because
    tracking only the chart-topper is a real way to use this, 30 because that is the
    deepest weekly chart Box Office Mojo publishes, and the ceiling is scrape politeness
    rather than a parser limit.
    """
    assert (MIN_CHART_SIZE, MAX_CHART_SIZE) == (1, 30)
    # The default sits inside the range and is unchanged by widening it.
    assert MIN_CHART_SIZE <= TOP_N <= MAX_CHART_SIZE


def test_the_page_completeness_check_is_independent_of_the_depth() -> None:
    """`MIN_EXPECTED_ROWS` asks whether the PAGE looks like a chart, not whether the slice
    is full — so it must not be softened by a shallow depth."""
    assert MIN_EXPECTED_ROWS == 5
    assert MIN_EXPECTED_ROWS > MIN_CHART_SIZE  # ...which is only meaningful if it can bite


def test_parse_chart_honours_the_requested_depth() -> None:
    assert len(parse_chart(_fixture_html(), top_n=MIN_CHART_SIZE)) == MIN_CHART_SIZE
    # Asking for more than the chart holds yields everything it has, not an error. The
    # fixture has 11 rows and the ceiling is 30, so this is that guarantee at the top end.
    assert len(parse_chart(_fixture_html(), top_n=MAX_CHART_SIZE)) == 11
    # A literal depth, not the floor: this is about ORDER, and it should keep asserting
    # five ranks whatever the floor happens to be.
    ranks = [entry.rank for entry in parse_chart(_fixture_html(), top_n=5)]
    assert ranks == [1, 2, 3, 4, 5]  # depth cuts the tail, never reorders


def test_the_shallowest_depth_records_only_the_chart_topper() -> None:
    """A depth of one is a real way to use this: only the week's #1. It takes the top of
    the chart, never an arbitrary row."""
    entries = parse_chart(_fixture_html(), top_n=1)

    assert len(entries) == 1
    assert entries[0].rank == 1
    assert entries[0].title == "Dune: Part Two"


def test_a_thin_page_still_fails_however_shallow_the_depth() -> None:
    """The completeness check asks about the PAGE, not the slice. A week Box Office Mojo
    has barely started reporting must not be quietly recorded as a one-row success just
    because the operator only asked for one row.
    """
    thin = _fixture_html().split("<tr>")
    # Header plus two data rows — a real in-progress week, well under MIN_EXPECTED_ROWS.
    truncated = "<tr>".join(thin[:3]) + "</table></body></html>"

    with pytest.raises(ScrapeError):
        parse_chart(truncated, top_n=MIN_CHART_SIZE)


@respx.mock
async def test_fetch_threads_depth_into_the_parse(tmp_path: Path) -> None:
    respx.get(BOM_WEEKLY_URL).mock(return_value=httpx.Response(200, text=_fixture_html()))
    _, entries = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf", top_n=7)
    assert len(entries) == 7


def test_gross_formatting() -> None:
    assert format_gross(81_514_000) == "$81.5M"


def test_bom_week_id() -> None:
    """Mojo's weeks run Friday to Thursday. Expected values are Mojo's own, read off its
    /weekly/ index — 2026W01 is "Jan 2-8", 2026W32 is "Aug 7-13" — not derived here."""
    assert bom_week_id(date(2026, 1, 5)) == "2026W01"  # a Monday: still the week of Jan 2
    assert bom_week_id(date(2026, 8, 12)) == "2026W32"  # a Wednesday: the week of Aug 7


@pytest.mark.parametrize(
    ("day", "week"),
    [
        (date(2026, 9, 18), "2026W38"),  # Friday: the day Mojo's week 38 begins
        (date(2026, 9, 21), "2026W38"),  # Monday: ISO says 39, Mojo says 38
        (date(2026, 9, 24), "2026W38"),  # Thursday: the last day of week 38
        (date(2026, 9, 25), "2026W39"),  # Friday: week 39 begins
        (date(2026, 1, 1), "2025W52"),   # New Year's Day belongs to the last 2025 week
        (date(2026, 1, 2), "2026W01"),   # and 2026W01 begins the day after
    ],
)
def test_a_monday_to_thursday_date_belongs_to_the_week_before(day: date, week: str) -> None:
    """The bug this pins: taking the ISO week of the date itself put every Monday to
    Thursday in the NEXT Mojo week, so picking 21 September asked Mojo for a week that
    had not been published."""
    assert bom_week_id(day) == week


@pytest.mark.parametrize(
    ("today", "region", "finished"),
    [
        (date(2026, 11, 15), "GB", "2026W45"),  # Sunday: weekend 13-15/11 not over yet
        (date(2026, 11, 16), "GB", "2026W46"),  # Monday: it is
        (date(2026, 11, 19), "GB", "2026W46"),  # Thursday
        (date(2026, 11, 20), "GB", "2026W46"),  # Friday: the next weekend has only begun
        (date(2026, 11, 19), DOMESTIC_REGION, "2026W45"),  # weekly: W46 runs to Thursday
        (date(2026, 11, 20), DOMESTIC_REGION, "2026W46"),  # and is over on Friday
    ],
)
def test_a_weekend_chart_is_finished_once_its_sunday_is_over(
    today: date, region: str, finished: str
) -> None:
    """Applying the weekly rule to a regional weekend refused a weekend the schedule had
    already fetched on Monday until the Friday after."""
    assert last_finished_week(today, region=region) == finished


def test_week_chart_url() -> None:
    base = "https://www.boxofficemojo.com/weekly"
    assert week_chart_url(base, None) == "https://www.boxofficemojo.com/weekly/"
    assert week_chart_url(base, "current") == "https://www.boxofficemojo.com/weekly/"
    assert week_chart_url(base, "2026W02") == "https://www.boxofficemojo.com/weekly/2026W02/"


def test_missing_table_raises() -> None:
    with pytest.raises(ScrapeError):
        parse_chart("<html><body><p>no table here</p></body></html>")


def test_renamed_headers_raise() -> None:
    # Simulate a BOM redesign that renames the Release column.
    broken = _fixture_html().replace(">Release<", ">Movie<")
    with pytest.raises(ScrapeError):
        parse_chart(broken)


def test_truncated_chart_raises() -> None:
    # Header + only two data rows -> below MIN_EXPECTED_ROWS. A parseable-but-sparse
    # week reports "not fully reported yet", not a layout change.
    html = _fixture_html()
    head, _, _ = html.partition('<td class="mojo-field-type-rank">3</td>')
    with pytest.raises(ScrapeError, match="not be fully reported"):
        parse_chart(head + "</table></body></html>")


@respx.mock
async def test_fetch_snapshots_raw_html_on_parse_failure(tmp_path: Path) -> None:
    broken_html = "<html><body><p>redesigned, no table</p></body></html>"
    respx.get(BOM_WEEKLY_URL).mock(return_value=httpx.Response(200, text=broken_html))
    snapshot_dir = tmp_path / "scrape-failures"
    with pytest.raises(ScrapeError):
        await fetch_weekly_chart(snapshot_dir=snapshot_dir)
    snapshots = list(snapshot_dir.glob("scrape-failure-*.html"))
    assert len(snapshots) == 1
    assert "redesigned" in snapshots[0].read_text(encoding="utf-8")


@respx.mock
async def test_fetch_parses_live_fixture(tmp_path: Path) -> None:
    respx.get(BOM_WEEKLY_URL).mock(return_value=httpx.Response(200, text=_fixture_html()))
    resolved, entries = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf")
    assert resolved == "current"  # bare page (no week links) -> "current"
    assert len(entries) == 10
    assert entries[0].title == "Dune: Part Two"


def test_find_latest_week() -> None:
    index = (
        '<a href="/weekly/2026W29/">x</a><a href="/weekly/2026W31/">y</a>'
        '<a href="/weekly/2026W30/">z</a>'
    )
    assert find_latest_week(index) == "2026W31"
    assert find_latest_week("no week links here") is None


@respx.mock
async def test_current_resolves_to_latest_indexed_week(tmp_path: Path) -> None:
    # The bare /weekly/ is an index listing weeks; "current" must fetch the latest one.
    index_html = '<a href="/weekly/2026W30/">a</a><a href="/weekly/2026W31/">b</a>'
    respx.get(BOM_WEEKLY_URL).mock(return_value=httpx.Response(200, text=index_html))
    week_route = respx.get(f"{BOM_WEEKLY_URL}2026W31/").mock(
        return_value=httpx.Response(200, text=_fixture_html())
    )
    resolved, entries = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf")
    assert resolved == "2026W31"  # the week actually fetched
    assert len(entries) == 10
    assert week_route.called  # fetched the latest week's chart, not the bare index


def test_previous_week_id() -> None:
    assert previous_week_id("2026W32") == "2026W31"
    assert previous_week_id("2026W02") == "2026W01"
    assert previous_week_id("2026W01") == "2025W52"  # year boundary
    assert previous_week_id("not-a-week") is None


def _thin_chart_html() -> str:
    # The fixture truncated to header + a single data row (rank 1) — an in-progress
    # week with too few rows to clear MIN_EXPECTED_ROWS.
    head, _, _ = _fixture_html().partition('<td class="mojo-field-type-rank">2</td>')
    return head + "</table></body></html>"


@respx.mock
async def test_current_falls_back_over_in_progress_week(tmp_path: Path) -> None:
    # Newest listed week (2026W32) is the running week with 1 row; "current" must step
    # back to the last complete week (2026W31).
    index_html = '<a href="/weekly/2026W31/">a</a><a href="/weekly/2026W32/">b</a>'
    respx.get(BOM_WEEKLY_URL).mock(return_value=httpx.Response(200, text=index_html))
    thin_route = respx.get(f"{BOM_WEEKLY_URL}2026W32/").mock(
        return_value=httpx.Response(200, text=_thin_chart_html())
    )
    full_route = respx.get(f"{BOM_WEEKLY_URL}2026W31/").mock(
        return_value=httpx.Response(200, text=_fixture_html())
    )
    resolved, entries = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf")
    assert resolved == "2026W31"  # stepped back to the last complete week
    assert len(entries) == 10
    assert thin_route.called and full_route.called  # tried W32, fell back to W31


def _chart_with_rows(rows: int) -> str:
    """The fixture cut off after `rows` films — a week still filling in."""
    head, _, _ = _fixture_html().partition(f'<td class="mojo-field-type-rank">{rows + 1}</td>')
    return head + "</table></body></html>"


HALF_REPORTED_ROWS = 5  # what the newest GB weekend listed on Monday 30/11/2026, 23:58 UTC


def _two_week_index() -> str:
    return '<a href="/weekly/2026W47/">a</a><a href="/weekly/2026W48/">b</a>'


@respx.mock
async def test_current_steps_back_over_a_week_shorter_than_the_depth(tmp_path: Path) -> None:
    """Five rows cleared the completeness check, so a half-reported weekend was stored as
    that weekend's chart. The week before is whole, and is what a check should record."""
    respx.get(BOM_WEEKLY_URL).mock(return_value=httpx.Response(200, text=_two_week_index()))
    respx.get(f"{BOM_WEEKLY_URL}2026W48/").mock(
        return_value=httpx.Response(200, text=_chart_with_rows(HALF_REPORTED_ROWS))
    )
    respx.get(f"{BOM_WEEKLY_URL}2026W47/").mock(
        return_value=httpx.Response(200, text=_fixture_html())
    )

    resolved, entries = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf", top_n=TOP_N)

    assert (resolved, len(entries)) == ("2026W47", TOP_N)


@respx.mock
async def test_a_chart_that_is_simply_short_still_records_its_newest_week(tmp_path: Path) -> None:
    """Two short weeks running is a short chart, not a half-reported week: the newest is
    kept, and it costs one extra page, not the whole lookback."""
    respx.get(BOM_WEEKLY_URL).mock(return_value=httpx.Response(200, text=_two_week_index()))
    respx.get(f"{BOM_WEEKLY_URL}2026W48/").mock(
        return_value=httpx.Response(200, text=_chart_with_rows(HALF_REPORTED_ROWS))
    )
    respx.get(f"{BOM_WEEKLY_URL}2026W47/").mock(
        return_value=httpx.Response(200, text=_chart_with_rows(HALF_REPORTED_ROWS + 1))
    )
    older = respx.get(f"{BOM_WEEKLY_URL}2026W46/").mock(
        return_value=httpx.Response(200, text=_fixture_html())
    )

    resolved, entries = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf", top_n=TOP_N)

    assert (resolved, len(entries)) == ("2026W48", HALF_REPORTED_ROWS)
    assert not older.called


@respx.mock
async def test_a_short_week_beats_an_older_week_with_no_chart(tmp_path: Path) -> None:
    respx.get(BOM_WEEKLY_URL).mock(return_value=httpx.Response(200, text=_two_week_index()))
    respx.get(f"{BOM_WEEKLY_URL}2026W48/").mock(
        return_value=httpx.Response(200, text=_chart_with_rows(HALF_REPORTED_ROWS))
    )
    respx.get(f"{BOM_WEEKLY_URL}2026W47/").mock(
        return_value=httpx.Response(200, text="<html><body>no table</body></html>")
    )

    resolved, entries = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf", top_n=TOP_N)

    assert (resolved, len(entries)) == ("2026W48", HALF_REPORTED_ROWS)


def _index_html(latest: str) -> str:
    """Mojo's /weekly/ index as `find_latest_week` reads it: links named by week id."""
    return f'<html><body><a href="/weekly/{latest}/">latest</a></body></html>'


LONG_AFTER_W39 = date(2026, 12, 1)
DAY_AFTER_W39 = date(2026, 10, 2)  # Friday: W39 (25/9-1/10) ended yesterday


@respx.mock
async def test_specific_week_with_no_data_errors_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A picked/re-run week with no chart must error honestly, NOT fall back to another week.
    Long over, it is a real gap — stored as one, not mistaken for a week not out yet."""
    monkeypatch.setattr(boxoffice, "_today", lambda: LONG_AFTER_W39)
    thin = respx.get(f"{BOM_WEEKLY_URL}2026W28/").mock(
        return_value=httpx.Response(200, text=_thin_chart_html())
    )
    prev = respx.get(f"{BOM_WEEKLY_URL}2026W27/").mock(
        return_value=httpx.Response(200, text=_fixture_html())
    )
    with pytest.raises(ScrapeError, match="No box-office data available for week 2026W28") as err:
        await fetch_weekly_chart(snapshot_dir=tmp_path / "sf", week="2026W28")
    assert not isinstance(err.value, WeekNotPublishedError)
    assert thin.called
    assert not prev.called  # no silent fallback to the previous week


@respx.mock
async def test_a_week_mojo_has_not_published_is_not_a_scrape_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A week that ended yesterday is not out yet. It must come back as its own error — the
    pipeline stores nothing for it, so the week stays free to be fetched once Mojo has it —
    and it is not a layout problem, so no failure snapshot. Mojo's index is not asked: it
    links weeks that have not even begun, which is what stored such a week as a failure."""
    monkeypatch.setattr(boxoffice, "_today", lambda: DAY_AFTER_W39)
    respx.get(f"{BOM_WEEKLY_URL}2026W39/").mock(
        return_value=httpx.Response(200, text="<html><body><h1>No data</h1></body></html>")
    )
    snapshots = tmp_path / "sf"
    with pytest.raises(WeekNotPublishedError, match="has not published week 2026W39"):
        await fetch_weekly_chart(snapshot_dir=snapshots, week="2026W39")
    assert not snapshots.exists() or not any(snapshots.iterdir())


@pytest.mark.parametrize(
    ("area", "today", "may_be_coming"),
    [
        (DOMESTIC_REGION, date(2026, 10, 8), True),  # a week after Thursday 1/10
        (DOMESTIC_REGION, date(2026, 10, 9), False),
        ("GB", date(2026, 10, 4), True),  # a week after Sunday 27/9
        ("GB", date(2026, 10, 5), False),
        (DOMESTIC_REGION, date(2026, 9, 20), True),  # before it has even begun
    ],
)
def test_a_week_with_no_chart_is_awaited_for_a_week_after_its_last_day(
    area: str, today: date, may_be_coming: bool
) -> None:
    assert boxoffice._may_still_be_published("2026W39", area, today) is may_be_coming


def test_next_week_id() -> None:
    assert next_week_id("2026W31") == "2026W32"
    assert next_week_id("2026W01") == "2026W02"
    assert next_week_id("2025W52") == "2026W01"  # year boundary
    assert next_week_id("not-a-week") is None


def test_clear_snapshots_removes_only_scrape_failures(tmp_path: Path) -> None:
    snapshot_dir = tmp_path / "scrape-failures"
    snapshot_dir.mkdir()
    (snapshot_dir / f"{SNAPSHOT_PREFIX}1234{SNAPSHOT_SUFFIX}").write_text("a", encoding="utf-8")
    (snapshot_dir / f"{SNAPSHOT_PREFIX}5678{SNAPSHOT_SUFFIX}").write_text("b", encoding="utf-8")
    unrelated = snapshot_dir / "operator-notes.txt"
    unrelated.write_text("keep me", encoding="utf-8")

    assert clear_snapshots(snapshot_dir) == 2
    assert list(snapshot_dir.glob(f"{SNAPSHOT_PREFIX}*")) == []
    assert unrelated.exists()


def test_clear_snapshots_on_a_missing_directory_is_a_noop(tmp_path: Path) -> None:
    assert clear_snapshots(tmp_path / "never-written") == 0


@respx.mock
async def test_a_failed_scrape_writes_a_snapshot_this_module_can_clear(tmp_path: Path) -> None:
    # Guards the writer/cleaner filename agreement: a snapshot the scraper writes must be
    # one clear_snapshots() matches.
    respx.get(BOM_WEEKLY_URL).mock(return_value=httpx.Response(200, text="<p>no table</p>"))
    snapshot_dir = tmp_path / "scrape-failures"
    with pytest.raises(ScrapeError):
        await fetch_weekly_chart(snapshot_dir=snapshot_dir)
    assert clear_snapshots(snapshot_dir) == 1


@pytest.mark.parametrize(
    ("week", "expected"),
    [
        ("2026W31", True),
        ("2026W01", True),
        ("2026W53", True),   # 2026 really does have 53 ISO weeks
        ("2025W53", False),  # 2025 does not — shape alone would wrongly accept it
        ("2026W99", False),
        ("2026W00", False),
        ("2026W1", False),
        ("26W31", False),
        ("current", False),
        ("", False),
        ("../../../robots.txt", False),
        ("2026W31/../../x", False),
    ],
)
def test_is_week_id(week: str, expected: bool) -> None:
    assert is_week_id(week) is expected


def test_two_failures_of_equal_length_no_longer_overwrite_each_other(
    tmp_path: Path,
) -> None:
    """The bug: named by length alone, a second failing page of the same size destroyed
    the first — exactly the evidence the snapshot exists to preserve."""
    first = "<html>" + "A" * 100 + "</html>"
    second = "<html>" + "B" * 100 + "</html>"
    assert len(first) == len(second)

    _snapshot_failure(tmp_path, first)
    _snapshot_failure(tmp_path, second)

    written = sorted(path.read_text(encoding="utf-8") for path in tmp_path.glob("*.html"))
    assert written == sorted([first, second])


def test_the_same_failure_recurring_does_not_pile_up_copies(tmp_path: Path) -> None:
    """Named by content, so a scraper broken for months reuses one file per failure mode
    instead of writing an identical copy every run."""
    html = "<html>redesigned, no table</html>"
    for _ in range(5):
        _snapshot_failure(tmp_path, html)

    snapshots = list(tmp_path.glob("*.html"))
    assert len(snapshots) == 1
    assert snapshots[0].read_text(encoding="utf-8") == html


def test_snapshots_are_capped(tmp_path: Path) -> None:
    """A page carrying a timestamp hashes differently every run; the cap is what stops
    /data/logs growing without bound now that overwriting no longer bounds it."""
    for index in range(MAX_SNAPSHOTS + 15):
        _snapshot_failure(tmp_path, f"<html>failure {index}</html>")

    assert len(list(tmp_path.glob("*.html"))) == MAX_SNAPSHOTS


def test_the_cap_keeps_the_newest(tmp_path: Path) -> None:
    for index in range(MAX_SNAPSHOTS + 5):
        _snapshot_failure(tmp_path, f"<html>failure {index}</html>")

    kept = {path.read_text(encoding="utf-8") for path in tmp_path.glob("*.html")}
    assert "<html>failure 24</html>" in kept  # the last one written
    assert "<html>failure 0</html>" not in kept  # the oldest, pruned


def test_clear_snapshots_still_matches_the_new_names(tmp_path: Path) -> None:
    # Writer and cleaner must agree on the filename shape or the maintenance button
    # silently stops working.
    _snapshot_failure(tmp_path, "<html>a</html>")
    _snapshot_failure(tmp_path, "<html>bb</html>")
    unrelated = tmp_path / "operator-notes.txt"
    unrelated.write_text("keep me", encoding="utf-8")

    assert clear_snapshots(tmp_path) == 2
    assert list(tmp_path.glob("*.html")) == []
    assert unrelated.exists()


def test_an_empty_page_writes_nothing(tmp_path: Path) -> None:
    _snapshot_failure(tmp_path, "")
    assert list(tmp_path.glob("*.html")) == []


# --- the running total, read beside the weekly take (option C) ---

_TOTAL_GROSS_HEADER = (
    '<tr><th>Rank</th><th>Release</th><th>Gross</th>'
    '<th>Total Gross</th><th>Weeks</th></tr>'
)


def _chart(header: str, rows: str) -> str:
    return f"<html><body><table>{header}{rows}</table></body></html>"


def _rows(count: int, *, cells: str) -> str:
    return "".join(cells.format(rank=rank) for rank in range(1, count + 1))


def test_total_gross_is_read_from_its_own_column() -> None:
    """Mojo prints both: "Gross" is that week's take, "Total Gross" is the film's running
    box office. Confusing them was the whole reason a $715M film read as $205M."""
    html = _chart(_TOTAL_GROSS_HEADER, _rows(
        6, cells='<tr><td>{rank}</td><td>Film {rank}</td><td>$205,743,142</td>'
                 '<td>$715,831,670</td><td>2</td></tr>'))

    entries = parse_chart(html)

    assert entries[0].gross_amount == 205_743_142
    assert entries[0].total_gross == 715_831_670


def test_the_weekly_column_is_still_the_one_ranked_on() -> None:
    # "Gross" must not accidentally bind to "Total Gross" because it contains the word.
    html = _chart(
        '<tr><th>Rank</th><th>Release</th><th>Total Gross</th>'
        '<th>Gross</th><th>Weeks</th></tr>',
        _rows(6, cells='<tr><td>{rank}</td><td>Film {rank}</td><td>$900,000,000</td>'
                       '<td>$1,000,000</td><td>2</td></tr>'))

    entries = parse_chart(html)

    assert entries[0].gross_amount == 1_000_000     # the weekly column, whatever its order
    assert entries[0].total_gross == 900_000_000


def test_a_chart_without_the_total_column_still_parses() -> None:
    """The column is optional. Treating it as required would turn a layout change into
    no chart at all, which is exactly what the scraper is written to avoid."""
    html = _chart(
        '<tr><th>Rank</th><th>Release</th><th>Gross</th><th>Weeks</th></tr>',
        _rows(6, cells='<tr><td>{rank}</td><td>Film {rank}</td><td>$5,000,000</td>'
                       '<td>3</td></tr>'))

    entries = parse_chart(html)

    assert len(entries) == 6
    assert entries[0].total_gross is None


def test_a_row_missing_only_the_total_cell_is_still_kept() -> None:
    """The row-length guard counts the required columns only; counting the optional one
    would drop rows this parser accepts today."""
    short_row = ('<tr><td>1</td><td>Film 1</td><td>$5,000,000</td>'
                 '<td>3</td></tr>')  # no Total Gross cell, and Weeks lands before it
    html = _chart(
        '<tr><th>Rank</th><th>Release</th><th>Gross</th><th>Weeks</th>'
        '<th>Total Gross</th></tr>',
        short_row + "".join(
            f'<tr><td>{rank}</td><td>Film {rank}</td><td>$4,000,000</td>'
            '<td>2</td><td>$40,000,000</td></tr>'
            for rank in range(2, 7)
        ))

    entries = parse_chart(html)

    assert len(entries) == 6
    assert entries[0].total_gross is None        # absent for the short row
    assert entries[1].total_gross == 40_000_000  # present for the rest


def test_an_unparseable_total_is_none_not_zero() -> None:
    # "-" appears for a film with no reported total; zero would be a claim.
    html = _chart(_TOTAL_GROSS_HEADER, _rows(
        6, cells='<tr><td>{rank}</td><td>Film {rank}</td><td>$5,000,000</td>'
                 '<td>-</td><td>1</td></tr>'))

    assert parse_chart(html)[0].total_gross is None


def test_a_running_total_past_a_billion_reads_in_billions() -> None:
    """Weekly takes never get near a billion, but the cumulative totals now shown beside
    them pass it routinely — and "$1205.0M" is wider and harder to read than "$1.21B"."""
    assert format_gross(1_205_000_000) == "$1.21B"
    assert format_gross(2_923_710_000) == "$2.92B"


def test_the_billion_boundary_is_tested_after_rounding() -> None:
    # 999,999,999 rounds to 1000.0 in millions: without this it prints "$1000.0M", the
    # one string wider than anything the card layout was measured against.
    assert format_gross(999_949_999) == "$999.9M"
    assert format_gross(999_999_999) == "$1.00B"
    assert format_gross(1_000_000_000) == "$1.00B"


# --- how a week reads on a chip or a trend line ---


def test_a_week_label_carries_the_year_only_when_it_is_needed() -> None:
    """Redundant in the usual case, and these sit in narrow places — a poster card and a
    table cell. Once two Januaries are stored, "W02" alone names two different weeks."""
    assert week_chip_label("2026W02", with_year=False) == "W02"
    assert week_chip_label("2026W02", with_year=True) == "W02 ’26"
    assert week_chip_label("2025W52", with_year=True) == "W52 ’25"


def test_a_label_never_slices_something_that_is_not_a_week() -> None:
    """Every caller builds these from stored report weeks, and a label is not the place to
    discover that changed — "current"[5:] would read as "nt"."""
    for value in ("current", "", "2026", "2026W99", "not-a-week"):
        assert week_chip_label(value, with_year=True) == value


def test_a_run_spanning_new_year_needs_the_year() -> None:
    assert spans_multiple_years(["2025W52", "2026W01"]) is True
    assert spans_multiple_years(["2026W02", "2026W31"]) is False
    assert spans_multiple_years(["2026W02"]) is False
    assert spans_multiple_years([]) is False


# --- who may read a snapshot, and by what name (F15) ---


def _snapshots(tmp_path: Path) -> Path:
    directory = tmp_path / "scrape-failures"
    directory.mkdir()
    (directory / f"{SNAPSHOT_PREFIX}1024-a1b2c3d4{SNAPSHOT_SUFFIX}").write_text("evidence")
    (tmp_path / "audit.jsonl").write_text("secret")
    return directory


def test_only_a_name_this_module_writes_resolves_to_a_path(tmp_path: Path) -> None:
    """Tested here rather than only through the route, because the HTTP layer normalises
    `../` away before a handler ever sees it — every crafted URL 404s whether or not this
    guard exists, so a route test proves nothing about it. This is the function's own
    contract, and the one that holds if a future caller hands it a raw name.

    Each crafted name is WRITTEN to disk first. Without that the existence check answers
    for the allow-list, and a regex that had lost its anchors would still look correct:
    the name would match and the file simply would not be there.
    """
    directory = _snapshots(tmp_path)
    good = f"{SNAPSHOT_PREFIX}1024-a1b2c3d4{SNAPSHOT_SUFFIX}"

    assert snapshot_path(directory, good) == directory / good

    crafted_names = (
        f"{SNAPSHOT_PREFIX}1024-a1b2c3d4{SNAPSHOT_SUFFIX}.evil",   # anchored at the end
        f"evil{SNAPSHOT_PREFIX}1024-a1b2c3d4{SNAPSHOT_SUFFIX}",     # ...and at the start
        f"{SNAPSHOT_PREFIX}1024-A1B2C3D4{SNAPSHOT_SUFFIX}",         # digest is lowercase
        f"{SNAPSHOT_PREFIX}1024-a1b2c3d{SNAPSHOT_SUFFIX}",          # ...and 8 characters
        f"{SNAPSHOT_PREFIX}1024-a1b2c3d4e{SNAPSHOT_SUFFIX}",
        f"{SNAPSHOT_PREFIX}-a1b2c3d4{SNAPSHOT_SUFFIX}",             # length is required
        f"{SNAPSHOT_PREFIX}abc-a1b2c3d4{SNAPSHOT_SUFFIX}",          # ...and is digits
    )
    for name in crafted_names:
        (directory / name).write_text("hostile", encoding="utf-8")

    traversals = (
        "../audit.jsonl",
        "../../etc/passwd",
        f"../{SNAPSHOT_PREFIX}1024-a1b2c3d4{SNAPSHOT_SUFFIX}",
        f"{SNAPSHOT_PREFIX}1024-a1b2c3d4{SNAPSHOT_SUFFIX}/../../audit.jsonl",
        "",
    )
    for crafted in crafted_names + traversals:
        assert snapshot_path(directory, crafted) is None, crafted


def test_a_name_that_matches_but_is_not_there_is_not_a_path(tmp_path: Path) -> None:
    """Cleared in another tab between the page render and the click."""
    directory = _snapshots(tmp_path)

    assert snapshot_path(directory, f"{SNAPSHOT_PREFIX}99-ffffffff{SNAPSHOT_SUFFIX}") is None


def test_the_listing_and_the_allow_list_agree(tmp_path: Path) -> None:
    """A listed row that 404s on click would be worse than no row, so the list is filtered
    through the same rule that serves it — not just the glob that clears it."""
    directory = _snapshots(tmp_path)
    (directory / f"{SNAPSHOT_PREFIX}42{SNAPSHOT_SUFFIX}").write_text("pre-digest")
    (directory / "notes.txt").write_text("not ours")

    listed = [name for name, _, _ in list_snapshots(directory)]

    assert listed == [f"{SNAPSHOT_PREFIX}1024-a1b2c3d4{SNAPSHOT_SUFFIX}"]
    for name in listed:
        assert snapshot_path(directory, name) is not None


def test_listing_a_directory_that_does_not_exist_is_empty_not_an_error(
    tmp_path: Path,
) -> None:
    assert list_snapshots(tmp_path / "nothing-here") == []


# --- the columns the parser used to download and throw away (M3) ---


def test_the_fixture_yields_its_real_screen_counts_and_moves() -> None:
    """Every run has been fetching these and discarding them at parse time."""
    entries = parse_chart(_fixture_html(), top_n=3)

    assert [(e.theaters, e.gross_change_pct) for e in entries] == [
        (4071, None),   # rank 1 is in its first week — Mojo prints "-", not 0%
        (3850, -38),
        (3600, -25),
    ]


def test_no_previous_week_is_not_a_flat_week() -> None:
    """"-" means there was nothing to compare against. Reading it as 0% would put a
    "▲ 0% vs LW" on every new release, which is a claim Mojo never made."""
    assert parse_chart(_fixture_html(), top_n=1)[0].gross_change_pct is None


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        ("-38%", -38), ("+12%", 12), ("12%", 12), ("0%", 0),
        ("−38%", -38),      # U+2212 minus — the page is not pure ASCII
        ("–38%", -38),      # en dash, the other typographic minus
        ("+1,200%", 1200),       # an awards bump or a re-release
        ("-0.5%", 0), ("<0.1%", 0),
        ("-", None), ("", None), ("n/a", None),
    ],
)
def test_a_percentage_cell_keeps_its_sign_and_its_magnitude(
    cell: str, expected: int | None
) -> None:
    """`_clean_int` cannot serve here: it strips the sign, and the sign IS the fact — a
    film at -38% and one at +38% are opposite stories.

    The decimal cases are the ones a digit-sweeping shortcut gets wrong: it reads "<0.1%"
    as 1% and "-0.5%" as -5%, inventing a move an order of magnitude larger than reported.
    """
    assert _clean_percent(cell) == expected


def test_a_layout_without_the_new_columns_still_yields_a_chart() -> None:
    """Both are optional, exactly as Total Gross is: the four required columns are the
    only ones whose absence is a broken page."""
    html = _fixture_html().replace("Theaters", "Screens").replace("%± LW", "Delta")

    entries = parse_chart(html, top_n=3)

    assert len(entries) == 3
    assert all(e.theaters is None and e.gross_change_pct is None for e in entries)
    assert entries[0].gross_amount == 81_514_000  # ...and the rest still parses


# --- which chart a run fetches, and in whose money (M1) ---


def test_a_region_fetches_the_weekend_chart_with_its_area_code() -> None:
    """Mojo publishes a weekly chart for Domestic only; per region it publishes the
    weekend one. Same week ids and the same headers, so only the path segment differs."""
    assert (
        week_chart_url(BOM_WEEKLY_URL, "2026W33", area="GB")
        == "https://www.boxofficemojo.com/weekend/2026W33/?area=GB"
    )
    assert (
        week_chart_url(BOM_WEEKLY_URL, None, area="GB")
        == "https://www.boxofficemojo.com/weekend/?area=GB"
    )


def test_domestic_urls_are_byte_identical_to_before() -> None:
    """The default path must not move at all: every existing install is on it."""
    assert week_chart_url(BOM_WEEKLY_URL, "2026W33") == (
        "https://www.boxofficemojo.com/weekly/2026W33/"
    )
    assert week_chart_url(BOM_WEEKLY_URL, None) == "https://www.boxofficemojo.com/weekly/"
    assert week_chart_url(BOM_WEEKLY_URL, "2026W33", area=DOMESTIC_REGION) == (
        "https://www.boxofficemojo.com/weekly/2026W33/"
    )


def test_a_custom_base_url_keeps_whatever_was_configured() -> None:
    """Only a trailing `weekly` segment is rewritten, so an operator pointing
    BM_BOXOFFICE_URL at a fixture server keeps their path and simply gains the query."""
    assert week_chart_url("http://fixture.test/chart", "2026W33", area="DE") == (
        "http://fixture.test/chart/2026W33/?area=DE"
    )


def test_the_area_code_is_encoded_not_pasted() -> None:
    """It comes from a closed table today, but it lands in a URL — and a value that
    reaches a URL unencoded is one query parameter away from being two."""
    assert week_chart_url(BOM_WEEKLY_URL, None, area="A&b=c") == (
        "https://www.boxofficemojo.com/weekend/?area=A%26b%3Dc"
    )


def test_the_week_index_is_read_from_either_chart() -> None:
    """`find_latest_week` scans whichever index it was handed; the regional one links
    /weekend/ paths, and matching only /weekly/ would make every regional run fall back
    to the bare page."""
    assert find_latest_week('<a href="/weekend/2026W31/?area=GB">wk</a>') == "2026W31"
    assert find_latest_week('<a href="/weekly/2026W31/">wk</a>') == "2026W31"


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        ("$81,514,000", "$"), ("£4,209,000", "£"), ("€4.209.000", "€"),
        ("¥1,200,000", "¥"), ("A$3,000,000", "A$"), ("R$9,000,000", "R$"),
        ("-", None), ("1,000", None), ("", None),
    ],
)
def test_the_currency_is_read_off_the_page_not_assumed(
    cell: str, expected: str | None
) -> None:
    """The one fact about a regional chart this app cannot know at build time is what
    currency it prints. A table saying "GB means £" would be a guess, and a wrong guess
    puts the wrong symbol in front of real money — so the symbol is read from the cell.
    """
    assert _currency_prefix(cell) == expected


def test_the_domestic_fixture_reports_its_own_dollars() -> None:
    """Nothing special-cases Domestic: it renders `$` because its page prints `$`."""
    entry = parse_chart(_fixture_html(), top_n=1)[0]

    assert entry.currency_symbol == "$"
    assert format_gross(entry.gross_amount, entry.currency_symbol) == "$81.5M"


def test_a_chart_in_another_currency_formats_in_it() -> None:
    html = _fixture_html().replace("$", "£")

    entry = parse_chart(html, top_n=1)[0]

    assert entry.currency_symbol == "£"
    assert format_gross(entry.gross_amount, entry.currency_symbol) == "£81.5M"
    assert entry.gross_amount == 81_514_000  # the digits parse the same either way


def test_a_european_thousands_separator_still_parses() -> None:
    """`_clean_int` keeps digits only, which is what makes "€4.209.000" work — the dot is
    a separator there, not a decimal point."""
    html = _fixture_html().replace("$81,514,000", "€81.514.000")

    entry = parse_chart(html, top_n=1)[0]

    assert entry.gross_amount == 81_514_000
    assert entry.currency_symbol == "€"


def test_an_unknown_region_reads_as_domestic() -> None:
    """Read-tolerant, so a hand-edited filters.yml naming a region this build dropped
    starts as Domestic instead of refusing to start at all."""
    assert validated_region("GB") == "GB"
    assert validated_region("XX") == DOMESTIC_REGION
    assert validated_region(None) == DOMESTIC_REGION
    assert validated_region(7) == DOMESTIC_REGION
    assert validated_region("") == DOMESTIC_REGION


# --- the release link the parser used to throw away (M5) ---

RELEASE_FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "bom_release.html"


def _chart_with_release_href(href: str) -> str:
    """The fixture with rank 1's release link pointed somewhere else."""
    return _fixture_html().replace('href="/release/rl1/"', f'href="{href}"')


def test_the_fixture_yields_the_release_page_each_row_links() -> None:
    """Present in every chart Mojo serves, and discarded at parse time until now."""
    entries = parse_chart(_fixture_html(), top_n=3)

    assert [entry.release_path for entry in entries] == [
        "/release/rl1/", "/release/rl2/", "/release/rl3/",
    ]


@pytest.mark.parametrize("href", [
    "/elsewhere/x/",                         # a path, but not a release page
    "https://www.boxofficemojo.com/release/rl1/",  # absolute, even to the right host
    "//evil.example/release/rl1/",           # protocol-relative
    "http://evil.example/release/rl1/",      # somewhere else entirely
    "/release/rl1/../../etc/passwd",         # traversal
    "/release/",                             # no id at all
    "javascript:alert(1)",                   # not a URL this app would ever follow
])
def test_only_a_release_path_on_mojos_own_host_survives(href: str) -> None:
    """An allow-list, because the value ends up in a URL this app then fetches. Nothing
    that is not `/release/<alphanumeric>/` may reach `urljoin` at all."""
    html = _chart_with_release_href(href)

    assert parse_chart(html, top_n=1)[0].release_path is None


@pytest.mark.parametrize("href", [
    "/release/rl1/?ref_=bo_we_table_1",
    "/release/rl1/#cast",
    "/release/rl1/?ref_=bo_wk#top",
])
def test_mojos_own_tracking_parameter_does_not_lose_the_link(href: str) -> None:
    """Mojo links its own chart rows with a `?ref_=` parameter. A rule that rejected
    those would leave this feature never firing against the real site — and the query is
    dropped rather than carried, so one film keeps one cache entry however it was linked.
    """
    assert parse_chart(_chart_with_release_href(href), top_n=1)[0].release_path == "/release/rl1/"


def test_a_row_that_links_nothing_is_not_an_error() -> None:
    html = _fixture_html().replace(
        '<a class="a-link-normal" href="/release/rl1/">Dune: Part Two</a>',
        "Dune: Part Two",
    )
    entries = parse_chart(html, top_n=1)

    assert entries[0].title == "Dune: Part Two"
    assert entries[0].release_path is None


def test_the_imdb_id_is_read_off_a_release_page() -> None:
    match = RELEASE_IMDB_RE.search(RELEASE_FIXTURE.read_text(encoding="utf-8"))

    assert match is not None
    assert match.group(1) == "tt15239678"


@pytest.mark.parametrize("body,expected", [
    ('<a href="/title/tt1234567/">x</a>', "tt1234567"),      # seven digits
    ('<a href="/title/tt12345678/">x</a>', "tt12345678"),    # eight
    ('<a href="/title/tt123456789/">x</a>', "tt123456789"),  # nine, room to grow
    ('<a href="/title/tt123456/">x</a>', None),              # too short to be an id
    ('<a href="/title/nm1234567/">x</a>', None),             # a person, not a title
    ("no link here at all", None),
])
def test_the_id_pattern_is_bounded_to_what_imdb_issues(body: str, expected: str | None) -> None:
    match = RELEASE_IMDB_RE.search(body)

    assert (match.group(1) if match else None) == expected


def test_an_id_longer_than_the_bound_is_no_id_rather_than_a_truncated_one() -> None:
    """A truncated id is not a near miss — it is a different film's id, which is the
    wrong-poster failure this whole feature exists to stop."""
    assert RELEASE_IMDB_RE.search('<a href="/title/tt1234567890/">x</a>') is None


@respx.mock
async def test_a_release_page_answers_with_its_imdb_id() -> None:
    respx.get("https://www.boxofficemojo.com/release/rl1/").mock(
        return_value=httpx.Response(200, text=RELEASE_FIXTURE.read_text(encoding="utf-8"))
    )
    async with httpx.AsyncClient() as client:
        found = await fetch_release_imdb_id(client, BOM_WEEKLY_URL, "/release/rl1/")

    assert found == "tt15239678"


@respx.mock
@pytest.mark.parametrize("response", [
    httpx.Response(404),
    httpx.Response(500),
    httpx.Response(200, text="<html><body>no id on this page</body></html>"),
])
async def test_a_page_that_cannot_answer_is_not_a_failure(response: httpx.Response) -> None:
    """This runs to make a guess better, so it must never make a run worse."""
    respx.get("https://www.boxofficemojo.com/release/rl1/").mock(return_value=response)
    async with httpx.AsyncClient() as client:
        assert await fetch_release_imdb_id(client, BOM_WEEKLY_URL, "/release/rl1/") is None


@respx.mock
async def test_an_unreachable_release_page_is_not_a_failure() -> None:
    respx.get("https://www.boxofficemojo.com/release/rl1/").mock(
        side_effect=httpx.ConnectError("down")
    )
    async with httpx.AsyncClient() as client:
        assert await fetch_release_imdb_id(client, BOM_WEEKLY_URL, "/release/rl1/") is None


@respx.mock
async def test_a_path_that_is_not_a_release_page_is_never_fetched() -> None:
    """The guard is re-checked at the fetch, not merely at the parse: this is the function
    that builds a URL and requests it."""
    route = respx.get(url__regex=r".*").mock(return_value=httpx.Response(200, text="tt1234567"))
    async with httpx.AsyncClient() as client:
        found = await fetch_release_imdb_id(client, BOM_WEEKLY_URL, "http://evil.example/x/")

    assert found is None
    assert route.call_count == 0, "an unvalidated path reached the network"


def test_the_release_lookup_budget_is_small() -> None:
    """Every lookup is another request at Box Office Mojo, and they only ever happen for
    titles Radarr could not recognise on a chart that changed."""
    assert MAX_RELEASE_LOOKUPS_PER_RUN == 5


# --- a chart that is not whole is refused, not patched up ---

_REQUIRED_HEADER = (
    "<tr><th>Rank</th><th>Release</th><th>Gross</th><th>Theaters</th><th>Weeks</th></tr>"
)


def _row(rank: object, *, title="Film", gross="$1,000", weeks="2", theaters="10") -> str:
    return (
        f"<tr><td>{rank}</td><td>{title}{rank}</td><td>{gross}</td>"
        f"<td>{theaters}</td><td>{weeks}</td></tr>"
    )


def _whole_chart(count: int = 6, **first_row: object) -> list[str]:
    rows = [_row(rank) for rank in range(1, count + 1)]
    if first_row:
        rows[0] = _row(1, **first_row)
    return rows


def _table(rows: list[str]) -> str:
    return _chart(_REQUIRED_HEADER, "".join(rows))


@pytest.mark.parametrize(
    "bad_cell",
    [
        {"gross": ""},
        {"gross": "-"},
        {"gross": "n/a"},
        {"gross": "$1.5M"},
        {"gross": "$1.5"},
        {"weeks": ""},
        {"weeks": "n/a"},
        {"weeks": "0"},
        {"weeks": "2.5"},
    ],
    ids=lambda cell: f"{next(iter(cell))}={next(iter(cell.values()))!r}",
)
def test_a_film_missing_a_required_figure_is_refused_not_invented(bad_cell: dict) -> None:
    """The audit's reproduction: six rows, the first with no gross or weeks, parsed as 0 and
    1. "$1.5M" used to read as 15, which is the same lie with more confidence."""
    # A dash in weeks is the one exception: see the test after this.
    with pytest.raises(ScrapeError, match="rank 1"):
        parse_chart(_table(_whole_chart(**bad_cell)))


@pytest.mark.parametrize("dash", ["-", "\u2212", "\u2013", "\u2014"])
def test_a_dash_in_weeks_is_mojo_saying_it_does_not_know(dash: str) -> None:
    """Real: New Zealand's 2026W41 prints it at rank 18, inside the deepest setting. Unknown
    is the truth: 1 would be invented, and refusing would cost the whole week."""
    entries = parse_chart(_table(_whole_chart(weeks=dash)))

    assert entries[0].weeks_in_release is None
    assert entries[1].weeks_in_release == 2


def test_a_film_with_no_title_is_refused() -> None:
    html = _table(_whole_chart()).replace("<td>Film1</td>", "<td></td>")
    with pytest.raises(ScrapeError, match="rank 1"):
        parse_chart(html)


def test_a_film_cut_short_is_refused_rather_than_skipped() -> None:
    """Skipping it leaves five survivors, which used to qualify as a chart."""
    rows = _whole_chart()
    rows[2] = "<tr><td>3</td><td>Film3</td></tr>"
    with pytest.raises(ScrapeError, match="rank 3"):
        parse_chart(_table(rows))


@pytest.mark.parametrize(
    "ranks",
    [[1, 2, 4, 5, 6, 7], [2, 3, 4, 5, 6, 7], [1, 1, 2, 3, 4, 5], [0, 1, 2, 3, 4, 5]],
    ids=["gap", "no-first", "duplicate", "zero"],
)
def test_ranks_that_do_not_run_from_one_are_refused(ranks: list[int]) -> None:
    with pytest.raises(ScrapeError, match="not continuous"):
        parse_chart(_table([_row(rank) for rank in ranks]))


def test_a_charts_period_follows_the_path_its_region_is_fetched_from() -> None:
    for region in REGIONS:
        scope = ChartScope(region, "$")
        assert scope.period in week_chart_url(BOM_WEEKLY_URL, "2026W28", area=region)


def test_a_region_this_build_does_not_ship_is_still_named() -> None:
    assert ChartScope("XX", "¤").label == "XX weekend · ¤"


async def test_a_broken_chart_for_a_picked_week_is_not_reported_as_no_data(
    tmp_path: Path,
) -> None:
    """Mojo has the week, so "no data" would misreport it, and the retry policy reads this."""
    page = _table([_row(rank) for rank in [1, 2, 4, 5, 6, 7]])
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, text=page))
    )

    with pytest.raises(MalformedChartError, match="not continuous"):
        await fetch_weekly_chart(snapshot_dir=tmp_path, week="2026W28", client=client)
    await client.aclose()


def test_a_rank_lost_just_past_the_shallow_depth_is_still_a_gap() -> None:
    """Depth 3 with ranks 1, 2, 4: the third film stored would be the wrong film."""
    with pytest.raises(ScrapeError, match="not continuous"):
        parse_chart(_table([_row(rank) for rank in (1, 2, 4, 5, 6, 7)]), top_n=3)


def test_an_explicit_zero_gross_is_a_figure() -> None:
    entries = parse_chart(_table(_whole_chart(gross="$0")))
    assert entries[0].gross_amount == 0


def test_separators_and_ads_are_not_films() -> None:
    rows = _whole_chart()
    rows.insert(2, '<tr><td colspan="5">Sponsored 300x250</td></tr>')
    rows.insert(4, "<tr><td>Ad</td><td>x</td><td>x</td><td>x</td><td>x</td></tr>")

    assert [entry.rank for entry in parse_chart(_table(rows))] == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize("cell", ["-", "", "n/a"])
def test_a_missing_optional_figure_stays_unknown(cell: str) -> None:
    entries = parse_chart(_table(_whole_chart(theaters=cell)))
    assert entries[0].theaters is None


def test_a_tail_row_below_the_depth_cannot_cost_a_week_its_chart() -> None:
    """Nothing below the depth is stored, so nothing below it is judged."""
    rows = [_row(rank) for rank in range(1, 11)]
    rows[9] = _row(10, gross="-")
    rows.append("<tr><td>11</td></tr>")
    rows.append(_row(11))

    entries = parse_chart(_table(rows), top_n=5)

    assert [entry.rank for entry in entries] == [1, 2, 3, 4, 5]


def test_the_same_tail_row_is_refused_once_the_depth_reaches_it() -> None:
    rows = [_row(rank) for rank in range(1, 11)]
    rows[9] = _row(10, gross="-")
    with pytest.raises(ScrapeError, match="rank 10"):
        parse_chart(_table(rows), top_n=10)


def test_a_week_count_past_a_thousand_is_a_number() -> None:
    """Real: Australia's chart lists re-releases at 1,327 weeks."""
    assert parse_chart(_table(_whole_chart(weeks="1,327")))[0].weeks_in_release == 1327


@pytest.mark.parametrize(
    "printed, amount",
    [
        ("$1,234,567", 1234567),
        ("1,234,567", 1234567),
        ("1.234.567", 1234567),
        ("1 234 567", 1234567),
        ("£81,514,000", 81514000),
        ("NZ$92,039", 92039),
        ("R$ 5,019", 5019),
        ("81514000", 81514000),
    ],
)
def test_real_ways_of_printing_a_figure_still_read(printed: str, amount: int) -> None:
    assert parse_chart(_table(_whole_chart(gross=printed)))[0].gross_amount == amount


def test_a_mangled_fixture_row_fails_and_is_snapshot_worthy() -> None:
    """The real page's markup, with one gross cell emptied."""
    html = _fixture_html()
    head, marker, tail = html.partition('<td class="mojo-field-type-money">')
    assert marker, "the fixture no longer marks its money cells"
    closing = tail.index("</td>")
    with pytest.raises(ScrapeError, match="rank 1"):
        parse_chart(head + marker + tail[closing:])



WEEK_URL = f"{BOM_WEEKLY_URL}2026W31/"
INTERNAL_URL = "http://169.254.169.254/latest/meta-data/"


def _endless_page(counter: dict[str, int]):  # noqa: ANN202
    """A body that never ends, so only the limit can stop the read."""

    async def stream():  # noqa: ANN202
        while True:
            counter["bytes"] += len(_PAGE_CHUNK)
            yield _PAGE_CHUNK

    return stream()


_PAGE_CHUNK = b"x" * (256 * 1024)


@respx.mock
async def test_a_chart_page_that_never_ends_is_cut_off_and_not_kept(tmp_path: Path) -> None:
    """The whole body used to be read into a 256 MiB container, then saved as a snapshot."""
    served = {"bytes": 0}
    respx.get(WEEK_URL).mock(
        side_effect=lambda request: httpx.Response(200, content=_endless_page(served))
    )

    with pytest.raises(ScrapeError, match="larger than"):
        await fetch_weekly_chart(snapshot_dir=tmp_path / "sf", week="2026W31")

    assert served["bytes"] <= boxoffice.MAX_PAGE_BYTES + 2 * len(_PAGE_CHUNK)
    assert list_snapshots(tmp_path / "sf") == []


@pytest.mark.parametrize("location", [
    INTERNAL_URL,
    "https://evil.example/weekly/2026W31/",
    WEEK_URL.replace("https://", "http://"),  # the same host, readable by anyone on the path
])
@respx.mock(assert_all_called=False)
async def test_a_redirect_off_the_chart_source_is_not_followed(
    respx_mock: respx.MockRouter, tmp_path: Path, location: str
) -> None:
    """The chart source chooses where a redirect points. Followed anywhere, it aimed a request
    at whatever this container can reach, and a snapshot kept the answer."""
    respx_mock.get(WEEK_URL).mock(
        return_value=httpx.Response(302, headers={"Location": location})
    )
    elsewhere = respx_mock.get(location).mock(
        return_value=httpx.Response(200, text="<html>secret</html>")
    )

    with pytest.raises(ScrapeError, match="redirected to another site"):
        await fetch_weekly_chart(snapshot_dir=tmp_path / "sf", week="2026W31")

    assert not elsewhere.called
    assert list_snapshots(tmp_path / "sf") == []


@respx.mock
async def test_a_redirect_on_the_chart_source_is_still_followed(tmp_path: Path) -> None:
    """Mojo answers a missing trailing slash with a redirect to the same page."""
    respx.get(WEEK_URL).mock(
        return_value=httpx.Response(301, headers={"Location": "/weekly/2026W31/moved/"})
    )
    respx.get(f"{WEEK_URL}moved/").mock(return_value=httpx.Response(200, text=_fixture_html()))

    resolved, entries = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf", week="2026W31")

    assert resolved == "2026W31"
    assert len(entries) == TOP_N


@respx.mock
async def test_a_redirect_loop_gives_up(tmp_path: Path) -> None:
    route = respx.get(WEEK_URL).mock(
        return_value=httpx.Response(302, headers={"Location": WEEK_URL})
    )

    with pytest.raises(ScrapeError, match="too many times"):
        await fetch_weekly_chart(snapshot_dir=tmp_path / "sf", week="2026W31")

    assert route.call_count == boxoffice.MAX_PAGE_REDIRECTS + 1


@respx.mock(assert_all_called=False)
async def test_a_release_page_is_read_under_the_same_rules(respx_mock: respx.MockRouter) -> None:
    """A client built to follow redirects does not get to: the rule is in the read itself."""
    release_url = "https://www.boxofficemojo.com/release/rl1/"
    respx_mock.get(release_url).mock(
        return_value=httpx.Response(302, headers={"Location": INTERNAL_URL})
    )
    elsewhere = respx_mock.get(INTERNAL_URL).mock(
        return_value=httpx.Response(200, text='<a href="/title/tt1234567/">x</a>')
    )

    async with httpx.AsyncClient(follow_redirects=True) as client:
        assert await fetch_release_imdb_id(client, BOM_WEEKLY_URL, "/release/rl1/") is None

    assert not elsewhere.called


def _refuse_every_page(*_: object, **__: object) -> None:
    raise ParserRejectedMarkup("unknown status keyword 'x' in marked section")


def test_a_page_the_parser_refuses_is_a_malformed_chart(monkeypatch: pytest.MonkeyPatch) -> None:
    """Python 3.11.2, the runtime up to 1.6.1, refused markup such as `<![x]` outright. Newer
    Pythons do not, so the refusal is forced here."""
    monkeypatch.setattr(boxoffice, "BeautifulSoup", _refuse_every_page)

    with pytest.raises(MalformedChartError, match="not HTML this app can read"):
        parse_chart("<![x]")


@respx.mock
async def test_a_refused_page_is_kept_as_a_snapshot_like_any_unreadable_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It used to escape the fetch as something that is not a ScrapeError: no snapshot, no
    stored failure, and an error page for whoever pressed Run."""
    async def refused(html: str, *, top_n: int) -> None:
        return parse_chart(html, top_n=top_n)  # here, where the stub below can reach it

    monkeypatch.setattr(boxoffice, "BeautifulSoup", _refuse_every_page)
    monkeypatch.setattr(boxoffice, "parse_chart_within_time_limit", refused)
    respx.get(WEEK_URL).mock(return_value=httpx.Response(200, text="<![x]"))

    with pytest.raises(ScrapeError):
        await fetch_weekly_chart(snapshot_dir=tmp_path / "sf", week="2026W31")

    assert len(list_snapshots(tmp_path / "sf")) == 1


async def test_a_real_chart_parses_the_same_in_its_own_process() -> None:
    html = _fixture_html()

    isolated = await boxoffice.parse_chart_within_time_limit(html, top_n=TOP_N)

    assert isolated == parse_chart(html, top_n=TOP_N)


@pytest.mark.parametrize(("html", "error", "message"), [
    ("<html><body><p>no chart here</p></body></html>", ScrapeError, None),
    (None, MalformedChartError, "rank 1"),
])
async def test_a_scrape_error_keeps_its_kind_and_words_across_the_process(
    html: str | None, error: type[ScrapeError], message: str | None
) -> None:
    """The fetch decides what to store from which error it was, so the child's error has to
    arrive as the same one."""
    if html is None:
        head, marker, tail = _fixture_html().partition('<td class="mojo-field-type-money">')
        html = head + marker + tail[tail.index("</td>"):]
    with pytest.raises(ScrapeError) as in_process:
        parse_chart(html)

    with pytest.raises(ScrapeError) as isolated:
        await boxoffice.parse_chart_within_time_limit(html)

    assert type(isolated.value) is type(in_process.value) is error
    assert str(isolated.value) == str(in_process.value)
    assert message is None or message in str(isolated.value)


async def test_a_page_that_takes_too_long_is_cut_off_and_its_process_killed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the image's Python the parser needs days for some pages of a size this app will
    download, and it used to spend them on the event loop. No page can beat a limit shorter
    than starting the process, which makes this certain on any Python."""
    monkeypatch.setattr(boxoffice, "PARSE_TIME_LIMIT_SECONDS", 0.001)

    with pytest.raises(MalformedChartError, match="took more than"):
        await boxoffice.parse_chart_within_time_limit(_fixture_html())

    assert multiprocessing.active_children() == []


@respx.mock
async def test_a_page_cut_off_for_time_is_kept_as_a_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(boxoffice, "PARSE_TIME_LIMIT_SECONDS", 0.001)
    respx.get(WEEK_URL).mock(return_value=httpx.Response(200, text=_fixture_html()))

    with pytest.raises(MalformedChartError, match="took more than"):
        await fetch_weekly_chart(snapshot_dir=tmp_path / "sf", week="2026W31")

    assert len(list_snapshots(tmp_path / "sf")) == 1


async def test_a_page_that_needs_too_much_memory_is_refused_not_left_to_the_kernel() -> None:
    """5 MiB of unclosed tags needed 265 MiB in a container allowed 256. The kernel then kills
    whichever process it likes, which before this ran in a process of its own was the app."""
    unclosed_tags = "<a " * (boxoffice.MAX_PAGE_BYTES // 3)

    with pytest.raises(MalformedChartError, match="too much memory"):
        await boxoffice.parse_chart_within_time_limit(unclosed_tags)

    assert multiprocessing.active_children() == []


# --- the current check: one request per page, only weeks that exist, fallback said aloud ---


def _index_linking(*weeks: str) -> str:
    links = "".join(f'<a href="/weekly/{week}/">{week}</a>' for week in weeks)
    return f"<html><body>{links}</body></html>"


def _malformed_chart_html() -> str:
    """The real page with one gross cell emptied: a chart that is there and broken."""
    head, marker, tail = _fixture_html().partition('<td class="mojo-field-type-money">')
    return head + marker + tail[tail.index("</td>"):]


def _week_route(week: str, response: httpx.Response) -> respx.Route:
    return respx.get(f"{BOM_WEEKLY_URL}{week}/").mock(return_value=response)


def _on(day: date, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(boxoffice, "_today", lambda: day)


@respx.mock
async def test_a_bare_index_that_is_a_chart_is_asked_for_once(tmp_path: Path) -> None:
    """It links no weeks, so the page itself is the chart. It used to be fetched to look for
    week links and then fetched again to be parsed."""
    index = respx.get(BOM_WEEKLY_URL).mock(
        return_value=httpx.Response(200, text=_fixture_html())
    )

    resolved, entries = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf")

    assert resolved == "current" and len(entries) == TOP_N
    assert index.call_count == 1


@pytest.mark.parametrize(("response", "said"), [
    (httpx.Response(500), "500"),
    (httpx.Response(429, headers={"Retry-After": "120"}), "asked to wait 120 seconds"),
    (httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}), "429"),
])
@respx.mock
async def test_an_index_that_fails_is_asked_once_and_says_so(
    tmp_path: Path, response: httpx.Response, said: str
) -> None:
    """The failure used to be swallowed and the same URL asked again, to fail the same way:
    two requests at a server already saying it was in trouble or rate-limiting."""
    index = respx.get(BOM_WEEKLY_URL).mock(return_value=response)

    with pytest.raises(ScrapeError, match="could not fetch") as failure:
        await fetch_weekly_chart(snapshot_dir=tmp_path / "sf")

    assert index.call_count == 1
    assert said in str(failure.value)
    assert list_snapshots(tmp_path / "sf") == []  # an outage is not a layout problem


@respx.mock(assert_all_called=False)
async def test_a_week_that_has_not_started_is_never_asked_for(
    respx_mock: respx.MockRouter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mojo's index links weeks that have not begun. The newest link used to be taken as it
    stood, its page was a 404, and the check failed before the real week was tried."""
    _on(date(2026, 11, 30), monkeypatch)  # Monday. 2026W49 starts Friday 4/12.
    respx_mock.get(BOM_WEEKLY_URL).mock(
        return_value=httpx.Response(200, text=_index_linking("2026W47", "2026W48", "2026W49"))
    )
    future = respx_mock.get(f"{BOM_WEEKLY_URL}2026W49/").mock(return_value=httpx.Response(404))
    respx_mock.get(f"{BOM_WEEKLY_URL}2026W48/").mock(
        return_value=httpx.Response(200, text=_fixture_html())
    )

    resolved, entries = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf")

    assert resolved == "2026W48" and len(entries) == TOP_N
    assert not future.called


@respx.mock
async def test_a_link_shaped_like_a_week_that_is_not_one_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on(date(2026, 8, 10), monkeypatch)
    respx.get(BOM_WEEKLY_URL).mock(
        return_value=httpx.Response(200, text=_index_linking("2026W31", "2026W99", "2026W00"))
    )
    _week_route("2026W31", httpx.Response(200, text=_fixture_html()))

    resolved, _ = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf")

    assert resolved == "2026W31"


@respx.mock
async def test_a_started_week_with_no_page_yet_steps_back_to_the_one_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inside its publication window a week can be linked and still answer 404."""
    _on(date(2026, 8, 7), monkeypatch)  # Friday: 2026W32 starts today
    respx.get(BOM_WEEKLY_URL).mock(
        return_value=httpx.Response(200, text=_index_linking("2026W31", "2026W32"))
    )
    not_yet = _week_route("2026W32", httpx.Response(404))
    _week_route("2026W31", httpx.Response(200, text=_fixture_html()))

    resolved, entries = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf")

    assert resolved == "2026W31" and len(entries) == TOP_N
    assert not_yet.call_count == 1


@respx.mock
async def test_new_year_picks_the_week_that_began_not_the_one_that_has_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Friday 1 January 2027 opens 2026W53. 2027W01 is a week away, whatever the index links."""
    _on(date(2027, 1, 1), monkeypatch)
    respx.get(BOM_WEEKLY_URL).mock(
        return_value=httpx.Response(200, text=_index_linking("2026W52", "2026W53", "2027W01"))
    )
    opening = _week_route("2026W53", httpx.Response(200, text=_thin_chart_html()))
    _week_route("2026W52", httpx.Response(200, text=_fixture_html()))

    resolved, _ = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf")

    assert resolved == "2026W52"
    assert opening.call_count == 1  # tried, found still filling in, stepped over


@respx.mock
async def test_a_broken_newer_chart_is_stepped_over_and_not_forgotten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The older chart used to come back with nothing to say that a newer one was there and
    could not be read, and the broken page was thrown away."""
    _on(date(2026, 8, 10), monkeypatch)
    respx.get(BOM_WEEKLY_URL).mock(
        return_value=httpx.Response(200, text=_index_linking("2026W30", "2026W31"))
    )
    _week_route("2026W31", httpx.Response(200, text=_malformed_chart_html()))
    _week_route("2026W30", httpx.Response(200, text=_fixture_html()))
    skipped: list[boxoffice.SkippedWeek] = []

    resolved, entries = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf", skipped=skipped)

    assert resolved == "2026W30" and len(entries) == TOP_N
    assert [(week, "rank 1" in reason) for week, reason in skipped] == [("2026W31", True)]
    assert len(list_snapshots(tmp_path / "sf")) == 1  # the broken page is kept


@respx.mock
async def test_a_week_that_is_simply_not_out_is_stepped_over_without_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every week does this for a few days. Saying so each time would be noise."""
    _on(date(2026, 8, 10), monkeypatch)
    respx.get(BOM_WEEKLY_URL).mock(
        return_value=httpx.Response(200, text=_index_linking("2026W30", "2026W31"))
    )
    _week_route("2026W31", httpx.Response(200, text=_thin_chart_html()))
    _week_route("2026W30", httpx.Response(200, text=_fixture_html()))
    skipped: list[boxoffice.SkippedWeek] = []

    await fetch_weekly_chart(snapshot_dir=tmp_path / "sf", skipped=skipped)

    assert skipped == []
    assert list_snapshots(tmp_path / "sf") == []


@respx.mock(assert_all_called=False)
async def test_a_picked_week_is_one_request_and_never_another_week(
    respx_mock: respx.MockRouter, tmp_path: Path
) -> None:
    index = respx_mock.get(BOM_WEEKLY_URL).mock(
        return_value=httpx.Response(200, text=_index_linking("2026W30", "2026W31"))
    )
    picked = respx_mock.get(f"{BOM_WEEKLY_URL}2026W20/").mock(
        return_value=httpx.Response(200, text=_fixture_html())
    )

    resolved, _ = await fetch_weekly_chart(snapshot_dir=tmp_path / "sf", week="2026W20")

    assert resolved == "2026W20"
    assert picked.call_count == 1 and not index.called


@respx.mock
async def test_an_empty_index_is_one_request_and_a_plain_failure(tmp_path: Path) -> None:
    index = respx.get(BOM_WEEKLY_URL).mock(return_value=httpx.Response(200, text=""))

    with pytest.raises(ScrapeError):
        await fetch_weekly_chart(snapshot_dir=tmp_path / "sf")

    assert index.call_count == 1
