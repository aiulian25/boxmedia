"""Weekly scheduler with live rescheduling (Step 15).

Wraps the pipeline in an APScheduler interval job so BoxMedia runs unattended —
the "zero user interaction" promise. Changing the interval in Settings reschedules
the running job in place (no container restart — the "hot-reload" behavior
`BoxMedia.md` describes). "Run now" is the manual trigger that explains the two
same-day reports in the weekly-view mockup.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import wraps

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from app.core.audit import AuditAction, AuditLog
from app.services.backfill import BackfillRunner
from app.services.backup import DEFAULT_KEEP, BackupError, BackupService
from app.services.filters import SCHEDULE_MODE_CADENCE
from app.services.ingestion_state import (
    FAILURE_TRANSIENT,
    OUTCOME_CHANGED,
    OUTCOME_FAILED,
    OUTCOME_UNCHANGED,
    IngestionStateStore,
    failure_class_of,
    retry_is_due,
)
from app.services.maintenance import MaintenanceGate
from app.services.pipeline import Pipeline, RunOutcome, awaiting_retry
from app.services.radarr import RadarrError
from app.services.refresh import ServerRefresher
from app.services.reports import MAX_BACKFILL_WEEKS, Report, ReportsStore, RunStatus, RunTrigger
from app.services.sonarr import SonarrError

JOB_ID = "weekly-box-office"
BACKUP_JOB_ID = "scheduled-backup"
SCHEDULED_BACKUP_REASON = "scheduled"
SECONDS_PER_HOUR = 3600
# Politeness / anti-fingerprinting for the Box Office Mojo scrape (improvement #3):
# spread each run by up to this many seconds, capped so short intervals stay sane.
MAX_JITTER_SECONDS = 3600
# How long after startup an overdue run may fire. Not immediately: a container that is
# restarting repeatedly would otherwise scrape Box Office Mojo on every boot, which is
# exactly the politeness the jitter above exists to protect.
STARTUP_GRACE_SECONDS = 120
# When the cadence fires. Box Office Mojo publishes a week in stages: early estimates on
# Sunday, actuals on Monday, revisions midweek, and the finished weekly chart by Friday —
# so four fetches catch a week's figures as they settle instead of freezing whichever
# stage a single fire happened to land on. Re-fetching an unchanged chart costs one page
# and writes nothing, which is what makes four affordable.
CADENCE_DAY_OF_WEEK = "sun,mon,wed,fri"
# Late enough in UTC to clear the US evening those Sunday estimates land in. Explicitly
# UTC rather than the scheduler's local default, so a container with TZ set cannot quietly
# fire at a different moment than the constant's name promises.
CADENCE_HOUR_UTC = 23
# A cadence catch-up fires once when the schedule has been silent this long — the one
# property `_first_run_at` gives interval mode that a cron trigger has no need of.
CADENCE_CATCHUP_AFTER_DAYS = 7
CATCHUP_JOB_ID = f"{JOB_ID}-catchup"
# The two morning jobs (TV step 15). Both re-read servers the user already connected —
# their own Radarr and Sonarr, on their own network — so the politeness that shapes the
# Mojo cadence above does not apply. What shapes these is when a person looks: the
# calendar and the "already in Sonarr" answers should be right when the day starts, not
# fifteen minutes after somebody opens the page and waits.
CALENDAR_JOB_ID = "calendar-refresh"
SERIES_JOB_ID = "series-refresh"
DAILY_REFRESH_HOUR_UTC = 6
# Jittered like everything else, and for a different reason here: two jobs firing on the
# same second would hit one Sonarr twice at once. An hour's spread also means a container
# started at 05:59 does not scrape its own servers within a minute of booting.
DAILY_REFRESH_JITTER_SECONDS = MAX_JITTER_SECONDS
# What an unattended refresh may fail with and survive. A server that does not answer
# never reaches here — the refresher records that itself — so what is left is the
# environment: a full disk out of the cache write, or a config file that cannot be read.
# Deliberately not `Exception`: a bug must still surface, exactly as it does for backups.
REFRESH_ERRORS = (RadarrError, SonarrError, OSError, ValueError)
# APScheduler drops a job that starts more than one second late by default, logs a warning
# and records nothing. A loop busy for a moment at the fire time — a slow disk, a backup
# thread holding the GIL — cost a whole check, and with it two or three days of a new week.
# Every job here is better late than never, and coalescing runs a long stall's backlog once.
JOB_DEFAULTS = {"misfire_grace_time": None, "coalesce": True}


def _jitter_for(interval_hours: int) -> int:
    return min(MAX_JITTER_SECONDS, interval_hours * SECONDS_PER_HOUR // 4)


def _skipped_during_maintenance(
    body: Callable[[BoxMediaScheduler], Awaitable[None]],
) -> Callable[[BoxMediaScheduler], Awaitable[None]]:
    """Run a job only if the gate admits it, and count it until it has really finished.

    Skipped rather than queued: a restore lasts seconds, and every job here fires again on
    its schedule. A job already running is waited for by the restore, never cancelled.
    """

    @wraps(body)
    async def run(self: BoxMediaScheduler) -> None:
        with self._maintenance.admitted() as admitted:
            if admitted:
                await body(self)

    return run


def _outcome_of(outcome: RunOutcome) -> str:
    """What a finished run came to, in the ingestion record's words. The run says whether it
    wrote anything; this used to be worked out from the report's timestamp."""
    if outcome.report.status != RunStatus.OK:
        return OUTCOME_FAILED
    return OUTCOME_CHANGED if outcome.changed else OUTCOME_UNCHANGED


class BoxMediaScheduler:
    def __init__(
        self,
        pipeline: Pipeline,
        *,
        interval_hours: int,
        schedule_mode: str = SCHEDULE_MODE_CADENCE,
        backups: BackupService | None = None,
        refresher: ServerRefresher | None = None,
        backup_interval_days: int = 0,
        backup_keep: int = DEFAULT_KEEP,
        audit: AuditLog | None = None,
        reports: ReportsStore | None = None,
        backfill: BackfillRunner | None = None,
        maintenance: MaintenanceGate | None = None,
        ingestion: IngestionStateStore | None = None,
    ) -> None:
        self._pipeline = pipeline
        self._maintenance = maintenance or MaintenanceGate()
        # What actually happened at each check. Optional so tests can build a scheduler
        # without one; the app always passes it.
        self._ingestion = ingestion
        self._interval_hours = interval_hours
        self._schedule_mode = schedule_mode
        # Optional: without a backup service (or with interval 0) the scheduler simply
        # runs the weekly chart job and nothing else.
        self._backups = backups
        # Optional, like the backup service: without one the scheduler runs the weekly
        # chart job and nothing else, which is what a bare unit test wants.
        self._refresher = refresher
        self._backup_interval_days = backup_interval_days
        self._backup_keep = backup_keep
        # Optional so tests can build a scheduler without one; the app always passes it.
        self._audit = audit
        # Used only to answer "when did a scheduled run last happen" — see _first_run_at.
        self._reports = reports
        # What makes the schedule headless: after a run, it fetches any week the
        # history skipped while the container was down, with nobody there to press
        # the button. Optional like the services above; the app always passes it.
        self._backfill = backfill
        self._scheduler = AsyncIOScheduler(job_defaults=JOB_DEFAULTS)

    def last_run_at(self, reports: list[Report] | None = None) -> datetime | None:
        """When a scheduled run last happened, or None if one never has.

        Public because the reports page shows it: the schedule's own record of whether it
        has ever fired belongs beside the promise of when it fires next.

        `reports` is the list the caller already holds, following the same convention
        ReportsStore.histories and completed_weeks use — the page would otherwise read the
        history directory a second time to answer a question it just loaded the data for.
        """
        return self._last_scheduled_run(reports)

    def last_outcome(self) -> str | None:
        """What the last check came to, or None when there is no record of it finishing."""
        return self._ingestion.load().outcome if self._ingestion else None

    def _last_scheduled_run(self, reports: list[Report] | None = None) -> datetime | None:
        """When a check last went to Mojo, or None.

        From the attempt record, which every check writes whatever it finds. Counting a
        failure keeps a broken scraper from being retried on every restart.

        The reports are what an install has before its first check with this record, and
        what is left if the record is damaged. They can only under-report: an unchanged
        check writes none, and a manual run takes over a week's.
        """
        recorded = self._ingestion.load().attempted_at if self._ingestion else None
        if recorded is not None:
            return recorded
        if reports is None:
            if self._reports is None:
                return None
            reports = self._reports.list_reports()
        for report in reports:  # newest first
            if report.trigger != RunTrigger.SCHEDULED:
                continue
            try:
                return datetime.fromisoformat(report.run_at)
            except ValueError:
                continue  # a hand-edited timestamp is not a reason to never run again
        return None

    def _first_run_at(self) -> datetime:
        """When the weekly job should next fire, anchored on the last run.

        An interval trigger on its own puts the first run a WHOLE interval away and
        every restart resets that clock — so an install restarted more often than its
        interval (a NAS applying updates, an image pull, a crash loop) never ran at all,
        silently, while the page kept showing a confident "next check" date that moved
        further away each time. Anchoring on the last scheduled run makes a restart
        resume the schedule instead of postponing it.
        """
        soon = datetime.now(UTC) + timedelta(seconds=STARTUP_GRACE_SECONDS)
        last = self._last_scheduled_run()
        if last is None:
            return soon  # never run: a fresh install should not wait a full interval
        due = last + timedelta(hours=self._interval_hours)
        return max(due, soon)  # overdue runs shortly after startup, never instantly

    @property
    def interval_hours(self) -> int:
        return self._interval_hours

    @property
    def schedule_mode(self) -> str:
        return self._schedule_mode

    @property
    def backup_interval_days(self) -> int:
        return self._backup_interval_days

    def start(self) -> None:
        self._add_chart_job()
        self._apply_backup_job()
        self._add_refresh_jobs()
        self._scheduler.start()

    def _add_refresh_jobs(self) -> None:
        """The morning pair: the merged calendar, and what each Sonarr holds.

        Two jobs rather than one because they fill different caches and either can fail on
        its own — and because each then carries its own jitter, so they do not arrive at
        the same Sonarr on the same second.

        Deliberately NO catch-up, unlike the chart job. A missed week is a permanent hole
        in the record; a missed refresh is not a hole at all — the calendar page re-reads
        on open when its cache is stale, and the series snapshot tops itself up the same
        way. Catching up would spend a burst of requests at boot to buy back something the
        next page view buys for free.
        """
        if self._refresher is None:
            return
        for job_id, body in (
            (CALENDAR_JOB_ID, self._run_calendar_refresh),
            (SERIES_JOB_ID, self._run_series_refresh),
        ):
            self._scheduler.add_job(
                body,
                trigger=CronTrigger(
                    hour=DAILY_REFRESH_HOUR_UTC,
                    timezone=UTC,
                    jitter=DAILY_REFRESH_JITTER_SECONDS,
                ),
                id=job_id,
                replace_existing=True,
            )

    def _add_chart_job(self) -> None:
        """Register the weekly job for the current mode.

        Interval mode anchors the first run on the last one — `_first_run_at` exists
        because an interval trigger otherwise resets its clock on every restart. A cron
        trigger has no such clock: next Sunday is next Sunday however many times the
        container has restarted, so cadence mode sets no `next_run_time` and takes the
        catch-up below for the one property anchoring also provided.

        Jitter either way. It is the politeness that keeps every install from arriving at
        Box Office Mojo on the same second, and the cadence needs it MORE than an interval
        does, because every install on it shares the same four hours.
        """
        if self._schedule_mode != SCHEDULE_MODE_CADENCE and self._scheduler.get_job(
            CATCHUP_JOB_ID
        ):
            # Cadence mode's one-shot. Interval mode has its own anchor, and left pending
            # this would fire an extra check nobody scheduled.
            self._scheduler.remove_job(CATCHUP_JOB_ID)
        if self._schedule_mode == SCHEDULE_MODE_CADENCE:
            self._scheduler.add_job(
                self._run_scheduled,
                trigger=CronTrigger(
                    day_of_week=CADENCE_DAY_OF_WEEK,
                    hour=CADENCE_HOUR_UTC,
                    timezone=UTC,
                    jitter=MAX_JITTER_SECONDS,
                ),
                id=JOB_ID,
                replace_existing=True,
            )
            self._apply_catchup_job()
            return
        self._scheduler.add_job(
            self._run_scheduled,
            trigger="interval",
            hours=self._interval_hours,
            jitter=_jitter_for(self._interval_hours),
            id=JOB_ID,
            replace_existing=True,
            next_run_time=self._first_run_at(),
        )

    def _apply_catchup_job(self) -> None:
        """One extra run shortly after startup when the schedule has been silent.

        A fresh install would otherwise wait until the next Sunday before recording
        anything, and one that was switched off for a fortnight would come back with a
        hole it never tries to fill. Not immediate — the same startup grace interval mode
        uses, so a crash-looping container does not scrape on every boot.
        """
        last = self._last_scheduled_run()
        overdue = last is None or datetime.now(UTC) - last > timedelta(
            days=CADENCE_CATCHUP_AFTER_DAYS
        )
        if not overdue:
            return
        self._scheduler.add_job(
            self._run_scheduled,
            trigger=DateTrigger(
                run_date=datetime.now(UTC) + timedelta(seconds=STARTUP_GRACE_SECONDS)
            ),
            id=CATCHUP_JOB_ID,
            replace_existing=True,
        )

    def _apply_backup_job(self) -> None:
        """Add, update, or remove the backup job to match the configured interval."""
        wanted = self._backups is not None and self._backup_interval_days > 0
        existing = self._scheduler.get_job(BACKUP_JOB_ID)
        if not wanted:
            if existing is not None:
                self._scheduler.remove_job(BACKUP_JOB_ID)
            return
        self._scheduler.add_job(
            self._run_backup,
            trigger="interval",
            days=self._backup_interval_days,
            id=BACKUP_JOB_ID,
            replace_existing=True,
        )

    @_skipped_during_maintenance
    async def _run_scheduled(self) -> None:
        started = datetime.now(UTC)
        if self._ingestion is not None:
            self._ingestion.record_attempt(started)
        try:
            outcome = await self._pipeline.run_with_outcome(trigger=RunTrigger.SCHEDULED)
        except Exception:
            self._record_outcome(OUTCOME_FAILED)
            raise
        self._record_outcome(_outcome_of(outcome))
        self._fill_missing_weeks(outcome)
        await self._retry_failed_titles(outcome)

    def _record_outcome(self, outcome: str) -> None:
        if self._ingestion is not None:
            self._ingestion.record_outcome(outcome, datetime.now(UTC))

    def _fill_missing_weeks(self, outcome: RunOutcome) -> None:
        """Fetch every week the history skipped — the half of the schedule nobody sees.

        A scheduled run only ever asks Mojo for its current chart, so a week that came
        and went while the container was down is simply stepped over. Once this run
        has stored the latest week, a skipped one sits INSIDE the stored range, which
        is exactly where `missing_weeks` looks — so the boot catch-up after an outage,
        and every run after it, closes the hole on its own. Never earlier than the
        oldest stored week: an install started in October fills forward, not back.

        Only after a run that SUCCEEDED. A failed run usually means Radarr or Mojo is
        unreachable, and filling then would record every missing week as failed — and
        a failed week is never offered as missing again, so an outage would cost every
        week it overlapped, permanently. Waiting for a healthy run costs nothing: the
        next one is at most a couple of days away.
        """
        if self._backfill is None or self._reports is None:
            return
        if outcome.report.status != RunStatus.OK:
            return
        history = self._history_after(outcome)
        weeks = sorted(
            {*self._reports.missing_weeks(history), *self._weeks_due_a_retry(history)}
        )
        if weeks:
            # Single-flight, polite and capped per start; a run already going says no.
            self._backfill.start(weeks[:MAX_BACKFILL_WEEKS])

    async def _retry_failed_titles(self, outcome: RunOutcome) -> None:
        """Ask Radarr again about titles whose lookup failed on a stored chart.

        A chart with one such row is saved, and every later check then finds it unchanged
        and asks Radarr nothing, so the row stayed failed for good. Only after a check that
        succeeded, for the reason the gap filler waits for one, and only for reports whose
        backoff has passed. The report this very check wrote is left for the next one: its
        lookup failed seconds ago.
        """
        if self._ingestion is None or self._reports is None:
            return
        if outcome.report.status != RunStatus.OK:
            return
        history = self._history_after(outcome)
        waiting = [report for report in history if awaiting_retry(report)]
        retries = self._ingestion.row_retries()
        now = datetime.now(UTC)
        just_written = outcome.report.id if outcome.changed else None
        due = [
            report.id
            for report in waiting
            if report.id != just_written
            and retry_is_due(retries.get(report.id), FAILURE_TRANSIENT, now)
        ]
        if not due and not retries:
            return
        repaired = await self._pipeline.repair_rows(due) if due else {}
        self._ingestion.record_row_retries(
            {report_id: repair.still_failing > 0 for report_id, repair in repaired.items()},
            retained={report.id for report in waiting},
            now=now,
        )

    def _history_after(self, outcome: RunOutcome) -> list[Report]:
        """The stored history, read once for both questions asked of it here. The run's own
        view is used while nothing has changed since: the run, the missing-week check and
        the retry check each used to read every report again."""
        unchanged_since_the_run = (
            outcome.history is not None
            and outcome.history_version == self._reports.version()
        )
        return outcome.history if unchanged_since_the_run else self._reports.list_reports()

    def _weeks_due_a_retry(self, history: list[Report]) -> list[str]:
        """Failed weeks whose backoff has passed and whose attempts are not spent.

        This is why a passing outage does not leave a permanent hole: it runs after a healthy
        check, when whatever failed those weeks is most likely over.
        """
        if self._ingestion is None:
            return []
        retries = self._ingestion.week_retries()
        now = datetime.now(UTC)
        return [
            week
            for week, report in self._reports.failed_weeks(history).items()
            if retry_is_due(retries.get(week), failure_class_of(report), now)
        ]

    @_skipped_during_maintenance
    async def _run_backup(self) -> None:
        """Take an unattended encrypted snapshot, pruned to the configured retention.

        `create` is synchronous and CPU/IO bound (tar + gzip + AES over the whole data
        tree) and holds the global write lock, so it runs in a worker thread rather than
        stalling the event loop. A failure is recorded and swallowed — a missed backup
        must not kill the scheduler.

        OSError is caught alongside BackupError because the create path raises both: an
        install past the archive budgets is a BackupError, while a full disk surfaces as
        OSError out of `atomic_write_bytes`. A
        programming error is deliberately NOT caught — that should still surface loudly.
        """
        if self._backups is None:
            return
        try:
            await asyncio.to_thread(
                self._backups.create,
                keep=self._backup_keep,
                reason=SCHEDULED_BACKUP_REASON,
            )
        except (BackupError, OSError) as exc:
            # The audit log is where an admin can see this; the print stays so it is also
            # in `docker logs` for anyone already tailing them.
            if self._audit is not None:
                self._audit.record(
                    AuditAction.BACKUP_FAILED,
                    reason=SCHEDULED_BACKUP_REASON,
                    error=str(exc),
                )
            print(f"scheduled backup failed: {exc}", flush=True)

    @_skipped_during_maintenance
    async def _run_calendar_refresh(self) -> None:
        """Re-read the week from every connection, unattended.

        Audited because a page states a claim from it — "Last fetch: …" — and the audit
        log is where an admin can check that claim against what actually ran. The page's
        own stale top-up is NOT audited: it happens whenever somebody browses, and a row
        every quarter of an hour would bury the sign-ins this log exists for.

        An environment failure is recorded and swallowed, for the backup job's reason: a
        full disk must not stop the scheduler. A connection that does not answer never
        reaches here at all — the refresher already treats that as an answer of its own.
        A programming error is deliberately NOT caught, so a bug surfaces loudly instead
        of being logged as "refresh failed" every morning.
        """
        if self._refresher is None:
            return
        try:
            complete = await self._refresher.calendar()
        except REFRESH_ERRORS as exc:
            self._record_refresh_failure(CALENDAR_JOB_ID, exc)
            return
        if self._audit is not None:
            self._audit.record(AuditAction.CALENDAR_REFRESHED, complete=complete)

    @_skipped_during_maintenance
    async def _run_series_refresh(self) -> None:
        """Re-read what every Sonarr holds, unattended.

        Not audited: unlike the calendar it backs no visible claim about freshness, and a
        second daily row would be noise in a log that is read for sign-ins and key changes.
        """
        if self._refresher is None:
            return
        try:
            await self._refresher.series()
        except REFRESH_ERRORS as exc:
            self._record_refresh_failure(SERIES_JOB_ID, exc)

    def _record_refresh_failure(self, job_id: str, exc: Exception) -> None:
        """Both halves of how this app reports an unattended failure: the audit log for an
        admin, and stdout for whoever is already tailing `docker logs`."""
        if self._audit is not None:
            self._audit.record(AuditAction.REFRESH_FAILED, job=job_id, error=str(exc))
        print(f"scheduled {job_id} failed: {exc}", flush=True)

    async def run_now(self, *, admission_timeout: float | None = None) -> RunOutcome:
        return await self._pipeline.run_with_outcome(
            trigger=RunTrigger.MANUAL, admission_timeout=admission_timeout
        )

    def reschedule(
        self,
        interval_hours: int,
        *,
        schedule_mode: str | None = None,
        backup_interval_days: int | None = None,
        backup_keep: int | None = None,
    ) -> None:
        """Apply new settings to the running jobs. Arguments left as None keep what the
        scheduler already has, so saving one Settings form cannot disturb another's."""
        self._interval_hours = interval_hours
        if schedule_mode is not None:
            self._schedule_mode = schedule_mode
        if backup_interval_days is not None:
            self._backup_interval_days = backup_interval_days
        if backup_keep is not None:
            self._backup_keep = backup_keep
        if self._scheduler.running:
            # Re-added rather than rescheduled: the two modes need different trigger
            # types, and `reschedule_job` only swaps the trigger of the job already there.
            # `replace_existing` makes this one operation for both, and `_add_chart_job`
            # keeps the anchoring interval mode needs — reschedule_job recomputes from
            # NOW, so without it every save pushed the scrape a full interval away.
            self._add_chart_job()
            self._apply_backup_job()

    def next_run_at(self) -> datetime | None:
        """When the weekly job fires next, or None before `start()` has scheduled it.

        Read live from APScheduler rather than computed from the interval, so the answer
        already includes the per-run jitter.
        """
        job = self._scheduler.get_job(JOB_ID)
        return job.next_run_time if job else None

    def next_calendar_run_at(self) -> datetime | None:
        """When the morning calendar job fires next, or None when none is scheduled.

        Read live from APScheduler rather than computed, so the answer already includes
        this run's jitter — the calendar page prints it beside the last fetch.
        """
        job = self._scheduler.get_job(CALENDAR_JOB_ID)
        return job.next_run_time if job else None

    def job_interval_hours(self) -> float | None:
        """The live interval of the scheduled job, or None when it has none.

        A cadence job is a cron trigger and has no interval to report — a fact about the
        schedule rather than a missing job, so the pages that describe it ask
        `schedule_mode` instead of inferring one from this.
        """
        job = self._scheduler.get_job(JOB_ID)
        interval = getattr(job.trigger, "interval", None) if job else None
        return interval.total_seconds() / 3600 if interval else None

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)
