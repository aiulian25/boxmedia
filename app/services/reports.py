"""Weekly run reports — the JSON records the pipeline writes and the UI reads.

One file per run under `/data/history/report-<ts>.json`. The format is stable
(schema-versioned) so backups and the reports UI (Step 17) never need to change
when the pipeline internals do.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote

from pydantic import BaseModel, Field

from app.core import filestore
from app.services.boxoffice import CURRENT_WEEK, ChartScope, previous_week_id, week_start

REPORT_SCHEMA_VERSION = 1
REPORT_FILENAME_PREFIX = "report-"
REPORT_FILENAME_SUFFIX = ".json"
# Default retention for run reports, and the bounds the Settings field allows.
#
# The cap exists because /data/history is read WHOLE on every dashboard and reports view,
# so retention is a page-load setting as much as a storage one: measured at 4ms for 50
# reports, 17ms for 260 and 76ms for 1000. The ceiling is five years of weekly reports —
# past that a page pays for history nobody is reading.
#
# The floor keeps the features built on that history meaningful: the month leaderboard,
# the trend lines and the dashboard's "weeks tracked" all read it.
MAX_REPORTS = 50
MIN_REPORT_RETENTION = 10
MAX_REPORT_RETENTION = 260
# How many holes one backfill offers to fill. Scrape politeness, the same kind of ceiling
# as MAX_CHART_SIZE: every week is another page fetched from Box Office Mojo and another
# round of Radarr lookups. A history with more holes than this takes a second click.
MAX_BACKFILL_WEEKS = 12
IMDB_TITLE_URL = "https://www.imdb.com/title/{imdb_id}/"
YOUTUBE_WATCH_URL = "https://www.youtube.com/watch?v={video_id}"
WIKI_SEARCH_URL = "https://en.wikipedia.org/wiki/Special:Search?search={query}"
_REPORT_ID_RE = re.compile(r"report-[0-9A-Za-z\-]+")


def is_report_id(value: str) -> bool:
    """Whether `value` could name a stored report. The one rule for it: the store builds a
    file path from an id and the pages build a URL from one, and both take ids from forms."""
    return _REPORT_ID_RE.fullmatch(value) is not None


class MovieStatus:
    IN_LIBRARY = "in_library"
    WANTED = "wanted"
    MISSING = "missing"


class MovieAction:
    NONE = "none"
    ADDED = "added"
    NO_MATCH = "no_match"
    IGNORED = "ignored"
    ERROR = "error"


# Radarr answered the lookup but nothing it returned actually matched the chart title, so
# the run took its first suggestion. A `detail` value rather than a MovieAction: an action
# drives what the card offers to DO, and this only changes what the card admits.
MATCHED_BY_GUESS = "matched_by_guess"
# Radarr returned several films with exactly this title and nothing settled which. Kept apart
# from the above because it can be wrong while looking right: the namesake it picked may be
# one the library holds, so unlike a first suggestion it still needs saying on an owned card.
MATCHED_AMBIGUOUS = "matched_ambiguous"
# How a row's film was settled (MovieResult.confirmed_by).
CONFIRMED_BY_TITLE = "title"  # one film with exactly this title, and nothing contradicting it
CONFIRMED_BY_IMDB = "imdb"  # the source's own IMDb id for this release named it
CONFIRMED_BY_CORRECTION = "correction"  # an admin chose it


class RunStatus:
    OK = "ok"
    SCRAPE_FAILED = "scrape_failed"
    NO_APP = "no_app"
    RADARR_FAILED = "radarr_failed"


class RunTrigger:
    SCHEDULED = "scheduled"
    MANUAL = "manual"


class MovieResult(BaseModel):
    rank: int
    title: str
    normalized_title: str
    gross_amount: int
    gross_display: str
    # The film's running box-office total, as Mojo reports it beside the weekly figure.
    # Optional and additive, so REPORT_SCHEMA_VERSION does not move: an older build reads
    # a newer file by ignoring it, and a newer build reads an older file as None. Reports
    # written before this existed simply have no total to show.
    total_gross: int | None = None
    # What Radarr's own lookup already reported for the matched film, kept so the weekly
    # card can be decided on more than rank and gross. Additive with defaults, exactly as
    # total_gross above: REPORT_SCHEMA_VERSION does not move, an older build ignores them
    # and a newer build reads an older report as unrated and un-genred.
    #
    # The overview is deliberately NOT stored. The movie modal fetches it live, no card
    # has room for it, and a few hundred characters per title would roughly double every
    # report file — which every page parses whole.
    rating: float | None = Field(default=None, ge=0)
    genres: list[str] = Field(default_factory=list)
    # What Mojo says about the film's week beyond its take: how many screens, and how that
    # take moved against the previous week. Additive with defaults exactly as the fields
    # above are, so REPORT_SCHEMA_VERSION does not move and a report written before they
    # existed simply has neither.
    theaters: int | None = Field(default=None, ge=0)
    gross_change_pct: int | None = None
    # Which film the SOURCE says this row is, as far as it has said: Mojo's page for this
    # release, and the IMDb id that page names when it has been read. A title cannot tell
    # two Nosferatus apart; these can, which is what lets a correction reach this film's
    # other weeks and leave a namesake's alone. Additive, so REPORT_SCHEMA_VERSION does not
    # move; a report written before them has neither, and that is treated as "not known".
    release_path: str | None = None
    source_imdb_id: str | None = None
    # None when the chart itself did not say. Every report written before that was possible
    # holds a number, so old files still read, and an older build reading a None is the only
    # thing this widens.
    weeks_in_release: int | None
    status: str
    action: str
    tmdb_id: int | None = None
    year: int | None = None
    poster_url: str | None = None
    imdb_url: str | None = None
    wiki_url: str | None = None
    detail: str | None = None
    # How this row's film was settled, and when: one of the CONFIRMED_BY values, with an ISO
    # timestamp. Set only for an answer that is not a guess. A later fetch of the same week
    # uses it to keep the film without searching again, while it is recent. Additive with
    # defaults, as above: a row written before these existed has neither and is searched.
    confirmed_by: str | None = None
    confirmed_at: str | None = None


def wiki_url(title: str) -> str:
    """A Wikipedia search for a film title.

    Beside `imdb_url` and for the same reason: it is derived from the title, so the
    pipeline and the manual match fixer must build it the same way. Living in the
    pipeline is what let a corrected match keep pointing at the old film's article.
    """
    return WIKI_SEARCH_URL.format(query=quote(title))


def imdb_url(imdb_id: str | None) -> str | None:
    """The IMDb page for a Radarr lookup result, or None when it has no IMDb id.
    Lives here beside MovieResult so the pipeline and the manual match fixer agree."""
    return IMDB_TITLE_URL.format(imdb_id=imdb_id) if imdb_id else None


def youtube_url(video_id: str | None) -> str | None:
    """The trailer page for a TMDB video key, or None when there is no trailer.
    Beside `imdb_url` for the same reason: the reader that finds the key and the page
    that renders the link must not each carry their own copy of the address."""
    return YOUTUBE_WATCH_URL.format(video_id=video_id) if video_id else None


class ReportTotals(BaseModel):
    movies: int
    matched: int


class Report(BaseModel):
    id: str
    run_at: str
    trigger: str
    status: str
    totals: ReportTotals
    week: str = "current"  # BOM week id (e.g. "2026W03") or "current"
    # Which chart this week came from, and the symbol its own page printed. Additive with
    # defaults so REPORT_SCHEMA_VERSION does not move: a report written before regions
    # existed reads back as domestic dollars, which is exactly what it was. A stored week
    # keeps what it was fetched with — changing the region changes future fetches, and
    # Re-run is how an old week is brought over.
    region: str = ""
    currency: str = "$"
    movies: list[MovieResult] = Field(default_factory=list)
    error: str | None = None
    # Set when the current check showed this week because a NEWER week's chart was there
    # and could not be read. Additive with a default, like the two above.
    source_note: str | None = None

    @property
    def chart_scope(self) -> ChartScope:
        return ChartScope(self.region, self.currency)


# Where a stored row stands relative to a correction with the same chart title.
SCOPE_SAME = "same"  # the source says it is this film
SCOPE_UNVERIFIED = "unverified"  # nothing recorded says either way
SCOPE_OTHER = "other"  # the source says it is a different release or film


def _scope_of(movie: MovieResult, release_path: str | None, imdb_id: str | None) -> str:
    if imdb_id and movie.source_imdb_id:
        return SCOPE_SAME if movie.source_imdb_id == imdb_id else SCOPE_OTHER
    if release_path and movie.release_path:
        return SCOPE_SAME if movie.release_path == release_path else SCOPE_OTHER
    return SCOPE_UNVERIFIED


def _freshest_per_week(reports: list[Report]) -> dict[str, Report]:
    """The first report seen for each week label — the freshest, given newest run first."""
    freshest: dict[str, Report] = {}
    for report in reports:
        freshest.setdefault(report.week, report)
    return freshest


def _older_than(week: str, oldest_kept: str | None) -> bool:
    """Whether a real week falls before the oldest week retention keeps. A label that is not a
    week ("current") and a history with no kept week have nothing to fall before."""
    if oldest_kept is None or week_start(week) is None:
        return False
    return week < oldest_kept


class ReportsStore:
    def __init__(self, history_dir: Path) -> None:
        self._dir = history_dir
        # Files already reported as unreadable. `list_reports` runs on every page view,
        # so without this one bad file prints on every request and rotates the real
        # diagnostics out of `docker logs` — the same flooding `app.core.audit` bounds
        # `actor` to avoid. Only ever grows with DISTINCT broken files.
        self._warned_unreadable: set[str] = set()

    def _path(self, report_id: str) -> Path:
        if not is_report_id(report_id):
            raise ValueError(f"invalid report id: {report_id!r}")
        return self._dir / f"{report_id}{REPORT_FILENAME_SUFFIX}"

    def save(self, report: Report) -> None:
        filestore.write_json(
            self._path(report.id), report.model_dump(), schema_version=REPORT_SCHEMA_VERSION
        )

    def list_reports(self) -> list[Report]:
        """Every stored report, newest first. One unreadable file is skipped, not fatal.

        This feeds the dashboard, the reports list, the trend histories and the
        poster-prune keep-set, so a single corrupt or future-versioned file used to take
        all of them down together. A skipped file is left on disk for diagnosis rather
        than deleted — it is the evidence.
        """
        if not self._dir.exists():
            return []
        reports: list[Report] = []
        for path in self._dir.glob(f"{REPORT_FILENAME_PREFIX}*{REPORT_FILENAME_SUFFIX}"):
            try:
                document = filestore.read_json(
                    path, expected_version=REPORT_SCHEMA_VERSION
                )
                document.pop(filestore.SCHEMA_VERSION_KEY, None)
                reports.append(Report.model_validate(document))
            except FileNotFoundError:
                # `prune` deleted it between the glob and the read. The sync routes run
                # in the threadpool while a scheduled run prunes, so this races for real
                # — and a file that is simply gone leaves nothing to diagnose.
                continue
            except (ValueError, filestore.SchemaVersionError) as exc:
                # pydantic's ValidationError and json's JSONDecodeError are both
                # ValueError; SchemaVersionError is too, named for the reader.
                self._warn_unreadable(path.name, exc)
        # Newest first (ids are timestamp-prefixed).
        reports.sort(key=lambda report: report.run_at, reverse=True)
        return reports

    def _warn_unreadable(self, name: str, exc: Exception) -> None:
        """Say it once per file per process: loud enough to find, quiet enough to keep."""
        if name in self._warned_unreadable:
            return
        self._warned_unreadable.add(name)
        print(f"skipping unreadable report {name}: {exc}", flush=True)

    def version(self) -> tuple[int, int] | None:
        """A cheap answer to "has the stored history changed?", for a caller holding a view.

        Every write here is a rename into this directory, a delete or, on a restore, a new
        directory altogether. Each of them changes what this returns, so two equal answers
        mean the list read between them is still the history. None while nothing is stored.
        """
        try:
            status = self._dir.stat()
        except FileNotFoundError:
            return None
        return (status.st_ino, status.st_mtime_ns)

    def store_week(self, report: Report, *, keep: int, history: list[Report]) -> list[Report]:
        """`replace_week` and `prune` in one pass over a history the caller already read.

        Each of those scans the whole directory, and a run had scanned it three times before
        it got here. `history` must be current (see `version`). Returns the history as it now
        stands, newest run first, so the caller need not read it back either.
        """
        self.save(report)
        view = [report, *(held for held in history if held.id != report.id)]
        view.sort(key=lambda held: held.run_at, reverse=True)
        return self._without_expired(self._without_duplicate_weeks(view), keep)

    def replace_week(self, report: Report) -> None:
        """Store a completed week's report as THE report for that week.

        A week is one thing however often it is fetched. Box Office Mojo revises its
        figures for days after publication, so re-fetching is how a week gets *better* —
        it is not a second week. Anything else stored for it is removed, which also
        collapses duplicates left by earlier versions of this app.
        """
        self.save(report)
        self.collapse_duplicate_weeks()

    def collapse_duplicate_weeks(self) -> int:
        """Leave one completed report per week — the freshest. Returns how many went.

        Failed runs are left alone. A failure records an attempt that did not happen,
        not a chart, so it neither replaces a week's data nor is replaced by it; deleting
        one would hide that a run failed.
        """
        reports = self.list_reports()
        return len(reports) - len(self._without_duplicate_weeks(reports))

    def _without_duplicate_weeks(self, reports: list[Report]) -> list[Report]:
        """`reports`, newest run first, less every completed report an earlier one in the
        list already covers. Those are deleted."""
        seen: set[str] = set()
        kept: list[Report] = []
        for report in reports:  # newest run first, so the keeper comes first
            is_duplicate = report.status == RunStatus.OK and report.week in seen
            if is_duplicate:
                self.delete(report.id)
                continue
            if report.status == RunStatus.OK:
                seen.add(report.week)
            kept.append(report)
        return kept

    def latest_for_week(self, week: str, reports: list[Report] | None = None) -> Report | None:
        """The freshest completed report for one week, or None if there is not one.

        Only OK runs count: a week whose last attempt failed has nothing worth comparing
        against, and must not stop the next attempt from writing a report. `reports` is a
        history already read, newest run first, for a caller asking more than one question.
        """
        for report in reports if reports is not None else self.list_reports():
            if report.week == week and report.status == RunStatus.OK:
                return report
        return None

    def missing_weeks(self, reports: list[Report] | None = None) -> list[str]:
        """Weeks inside the stored range that have no report at all, oldest first.

        "Missing" means never attempted, not "has no usable chart". A week that WAS fetched
        and failed keeps its failed report and its card, and is not a hole: counting it here
        would make a week Box Office Mojo genuinely has no data for come back on every visit
        and be re-fetched on every backfill, forever. Those are `failed_weeks`, which the
        schedule retries on a bounded, recorded backoff instead.

        Bounded by the range actually held, so this never proposes fetching backwards into
        weeks that predate the install. Capped for the same reason the chart depth is.
        """
        attempted = {
            report.week
            for report in (reports if reports is not None else self.list_reports())
            if report.week != CURRENT_WEEK and week_start(report.week) is not None
        }
        if len(attempted) < 2:
            return []  # a single week has no inside to have holes in
        newest, oldest = max(attempted), min(attempted)
        holes: list[str] = []
        week = previous_week_id(newest)
        while week is not None and week > oldest:
            if week not in attempted:
                holes.append(week)
            week = previous_week_id(week)
        holes.sort()
        # The OLDEST gaps first: filling from the far end makes the history contiguous
        # from a fixed point rather than leaving a moving frontier, and a second click
        # takes the next twelve.
        return holes[:MAX_BACKFILL_WEEKS]


    def failed_weeks(self, reports: list[Report] | None = None) -> dict[str, Report]:
        """Each real week whose only record is a failure, with its latest failed report."""
        held = reports if reports is not None else self.list_reports()
        completed = {report.week for report in held if report.status == RunStatus.OK}
        failed: dict[str, Report] = {}
        for report in held:  # newest run first, so the first seen for a week is its latest
            if report.status == RunStatus.OK or report.week in completed:
                continue
            if week_start(report.week) is not None:
                failed.setdefault(report.week, report)
        return failed

    def completed_weeks(self, reports: list[Report] | None = None) -> list[Report]:
        """One report per real week that finished, newest week first.

        Three things every "which weeks did this title chart in" question needs, and all
        three are easy to get subtly wrong: failed runs carry no usable movies, the
        unresolved "current" label is not a week anyone can be sent to, and a re-run
        writes a second report for a week that must not be counted twice.

        Ordered by WEEK rather than by when the report was written — re-running an old
        week today makes its report the newest, and it still belongs at the end of the run.
        """
        seen_weeks: set[str] = set()
        weeks: list[Report] = []
        for report in reports if reports is not None else self.list_reports():
            if report.status != RunStatus.OK or report.week == CURRENT_WEEK:
                continue
            if report.week in seen_weeks:
                continue  # reports arrive newest-run first, so the freshest one wins
            seen_weeks.add(report.week)
            weeks.append(report)
        weeks.sort(key=lambda report: report.week, reverse=True)
        return weeks

    def histories(
        self, reports: list[Report] | None = None
    ) -> dict[str, list[tuple[str, int, int, ChartScope]]]:
        """Every title's week-by-week `(week, rank, gross, scope)`, oldest first.

        The scope travels WITH the figure because a history can legitimately mix them: the
        region is a setting, and a week keeps whatever it was fetched with. A gross or a
        rank without its chart cannot be added to or compared with anything safely.

        Built for ALL titles in a single pass — a page showing ten movies must not scan
        the history ten times. Callers that already hold the report list pass it in so the
        directory is read once per request. Only completed runs count; a re-run of a week
        is deduplicated (reports arrive newest-first, so the freshest wins), and the
        unresolved "current" label is skipped since it isn't a real week.
        """
        reports = self.list_reports() if reports is None else reports
        seen_weeks: set[str] = set()
        per_title: dict[str, list[tuple[str, int, int, ChartScope]]] = {}
        for report in reports:
            if report.status != RunStatus.OK or report.week == CURRENT_WEEK:
                continue
            if report.week in seen_weeks:
                continue
            seen_weeks.add(report.week)
            for movie in report.movies:
                per_title.setdefault(movie.normalized_title, []).append(
                    (report.week, movie.rank, movie.gross_amount, report.chart_scope)
                )
        for entries in per_title.values():
            # By chart week: reports arrive by when they ran, and re-running an old week puts
            # it at the front of that order without moving it in time.
            entries.sort(key=lambda entry: entry[0])
        return per_title

    def get(self, report_id: str) -> Report:
        document = filestore.read_json(
            self._path(report_id), expected_version=REPORT_SCHEMA_VERSION
        )
        document.pop(filestore.SCHEMA_VERSION_KEY, None)
        return Report.model_validate(document)

    def row_at(self, report_id: str, rank: int) -> MovieResult:
        """One row, by the stable per-report key.

        Chart ranks are unique within a run. Read rather than accepted from the browser,
        because its title and source are what a correction is filed under and everything
        else keys off that in turn.
        """
        for movie in self.get(report_id).movies:
            if movie.rank == rank:
                return movie
        raise KeyError(f"no movie ranked {rank} in {report_id}")

    def correction_scope(
        self, normalized_title: str, release_path: str | None, imdb_id: str | None
    ) -> dict[str, list[str]]:
        """Which stored weeks a correction would reach, for showing before it is made."""
        weeks: dict[str, list[str]] = {SCOPE_SAME: [], SCOPE_UNVERIFIED: [], SCOPE_OTHER: []}
        for report in self.list_reports():
            for movie in report.movies:
                if movie.normalized_title == normalized_title:
                    weeks[_scope_of(movie, release_path, imdb_id)].append(report.week)
        return weeks

    def apply_correction(
        self,
        normalized_title: str,
        correction: object,
        *,
        include_unverified: bool = True,
        always: tuple[str, int] | None = None,
        rating: float | None = None,
        genres: list[str] | None = None,
    ) -> int:
        """Re-point every row that is this film at the confirmed one. Returns how many weeks.

        Every stored week, not one row: the same film charts for weeks at a time, and a
        correction that reached only the week the admin happened to be looking at left the
        others showing the wrong poster — and the dashboard showing the film twice. A row
        whose source says it is a different release is another film with this title, and
        stays as it is. A row with no source record is included unless the admin said not
        to; `always` is the (report id, rank) they were actually looking at.

        The film's rating and genres go with its identity, so they are what the caller just
        looked up or nothing. The stored status goes too: it only answers while Radarr is
        unreachable, and it described the film this row used to be.

        `normalized_title` is deliberately NOT rewritten to follow the new title. It is the
        identity of the CHART ROW, not of the film: the week's dedupe fingerprint, the
        ignore key and the cross-week grouping that draws the trend line all read it. When
        it followed the display title, one correction made the week look changed to the
        next automatic check, which then overwrote the correction with a fresh guess — and
        split the film's history in two on the way. `wiki_url` does follow the title,
        because it is a link about the film.

        `detail` is cleared: a human compared two posters and chose, which is a stronger
        answer than any marker this app puts on a guess.
        """
        changed = 0
        for report in self.list_reports():
            touched = False
            for index, movie in enumerate(report.movies):
                if movie.normalized_title != normalized_title:
                    continue
                scope = _scope_of(movie, correction.release_path, correction.imdb_id)
                wanted = scope == SCOPE_SAME or (scope == SCOPE_UNVERIFIED and include_unverified)
                if not wanted and always != (report.id, movie.rank):
                    continue
                same_film = movie.tmdb_id == correction.tmdb_id
                report.movies[index] = movie.model_copy(
                    update={
                        "tmdb_id": correction.tmdb_id,
                        "title": correction.title,
                        "year": correction.year,
                        "poster_url": correction.poster_url,
                        "imdb_url": correction.imdb_url,
                        "wiki_url": wiki_url(correction.title),
                        "action": MovieAction.NONE,
                        "detail": None,
                        "rating": movie.rating if same_film and rating is None else rating,
                        "genres": movie.genres if same_film and genres is None else (genres or []),
                        "status": movie.status if same_film else MovieStatus.MISSING,
                    }
                )
                touched = True
            if touched:
                self.save(report)
                changed += 1
        return changed

    def delete(self, report_id: str) -> bool:
        """Remove one report. True if it was there, False if it already wasn't.

        Still raises ValueError for an id that fails `is_report_id` — that check is what
        keeps a crafted id from naming a path outside the history directory, so it stays
        a hard failure rather than a quiet False.
        """
        path = self._path(report_id)
        existed = path.exists()
        path.unlink(missing_ok=True)
        return existed

    def prune(self, keep: int = MAX_REPORTS, reports: list[Report] | None = None) -> None:
        """Keep the newest `keep` WEEKS of charts, and only the failures still worth showing.

        By week, never by when a report was written. A re-run or a backfilled week is written
        last without being the newest week, so pruning by write time deleted a week from the
        MIDDLE of the history — a hole the gap filler then fetched again, which pushed out the
        next one, for ever.

        A failure never takes a week's place. Each label keeps its latest failure only, and a
        week's failure goes once the history has moved past that week. Counted against
        retention, an outage that wrote one failure per check deleted a real week each time.

        `reports` is a current history already read, newest run first, to save reading it again.
        """
        self._without_expired(reports if reports is not None else self.list_reports(), keep)

    def _without_expired(self, reports: list[Report], keep: int) -> list[Report]:
        """`reports`, newest run first, less what retention drops. Those are deleted."""
        charts = _freshest_per_week([report for report in reports if report.status == RunStatus.OK])
        failures = _freshest_per_week(
            [report for report in reports if report.status != RunStatus.OK]
        )
        kept_weeks = sorted(charts, reverse=True)[:keep]
        real_weeks = [week for week in kept_weeks if week_start(week) is not None]
        oldest_kept = min(real_weeks, default=None)
        kept_ids = {charts[week].id for week in kept_weeks}
        kept_ids.update(
            failure.id
            for week, failure in failures.items()
            if not _older_than(week, oldest_kept)
        )
        for report in reports:
            if report.id not in kept_ids:
                self.delete(report.id)
        return [report for report in reports if report.id in kept_ids]

    def latest(self) -> Report | None:
        reports = self.list_reports()
        return reports[0] if reports else None
