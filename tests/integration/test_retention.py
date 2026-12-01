"""Retention against failures and gap filling (audit C-1, H-1).

Two ways the history used to lose weeks it had stored: every failed check counted against
retention and pushed the oldest real week out, and pruning by write time cut holes in the
middle of the history that the gap filler then fetched again, for ever.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.core import crypto
from app.core.audit import AuditLog
from app.core.config import Settings
from app.services.apps import AppsStore
from app.services.boxoffice import ScrapeError, next_week_id, previous_week_id
from app.services.ignore import IgnoreStore
from app.services.pipeline import Pipeline
from app.services.reports import Report, ReportsStore, ReportTotals, RunStatus, RunTrigger

KEEP = 10
# Fifty weeks of the default cadence: four checks a week, one new week a week.
CHECKS = 200
CHECKS_PER_NEW_WEEK = 2
CHECK_SPACING = timedelta(days=1.75)
FILL_SPACING = timedelta(seconds=1)
NEWEST_SEEDED = "2026W44"
EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def env(tmp_path: Path):
    key_file = tmp_path / "k.key"
    crypto._main(["genkey", str(key_file)])
    settings = Settings(
        _env_file=None, session_secret="s" * 40, encryption_key_file=key_file,
        data_dir=tmp_path / "data",
    )
    settings.ensure_data_dirs()
    return settings, AuditLog(settings.logs_dir / "audit.jsonl")


def _ok(store: ReportsStore, week: str, moment: datetime, tag: str) -> None:
    store.replace_week(Report(
        id=f"report-{tag}", run_at=moment.isoformat(), trigger=RunTrigger.SCHEDULED,
        status=RunStatus.OK, week=week, region="", totals=ReportTotals(movies=0, matched=0),
    ))


def _seed(store: ReportsStore) -> list[str]:
    weeks = [NEWEST_SEEDED]
    while len(weeks) < KEEP:
        weeks.append(previous_week_id(weeks[-1]))
    weeks.reverse()
    for index, week in enumerate(weeks):
        _ok(store, week, EPOCH + timedelta(days=index), f"seed-{index:03d}")
    return weeks


def _pipeline(env, store: ReportsStore, **overrides: object) -> Pipeline:
    settings, audit = env
    options: dict[str, object] = {
        "apps": AppsStore(settings.config_dir, key=crypto.generate_key(), audit=audit),
        "reports_store": store,
        "settings": settings,
        "audit": audit,
        "ignore_store": IgnoreStore(settings.config_dir, audit=audit),
        "report_keep": lambda: KEEP,
        "select_app_id": lambda: "app",
    }
    options.update(overrides)
    return Pipeline(**options)


def _completed_weeks(store: ReportsStore) -> list[str]:
    return sorted(report.week for report in store.list_reports() if report.status == RunStatus.OK)


async def test_an_outage_at_mojo_deletes_no_stored_week(env) -> None:
    settings, _ = env
    store = ReportsStore(settings.history_dir)
    seeded = _seed(store)

    async def mojo_down(week=None):
        raise ScrapeError("could not fetch box-office chart: Server error '503'")

    pipeline = _pipeline(env, store, fetch_chart=mojo_down)
    for _ in range(KEEP):
        await pipeline.run(trigger=RunTrigger.SCHEDULED)

    assert _completed_weeks(store) == seeded
    failures = [report for report in store.list_reports() if report.status != RunStatus.OK]
    assert len(failures) == 1  # the latest says what is wrong; older copies say nothing new


async def test_checks_with_no_radarr_connection_delete_no_stored_week(env) -> None:
    settings, _ = env
    store = ReportsStore(settings.history_dir)
    seeded = _seed(store)

    async def never_reached(week=None):
        raise AssertionError("a run with no connection must not fetch")

    pipeline = _pipeline(env, store, fetch_chart=never_reached, select_app_id=lambda: None)
    for _ in range(3):
        await pipeline.run(trigger=RunTrigger.SCHEDULED)

    assert _completed_weeks(store) == seeded


def _simulate(store: ReportsStore, first_new_week: str, clock: datetime) -> int:
    """Run the schedule: a new week every other check, prune, then backfill every hole the
    way `BoxMediaScheduler._fill_missing_weeks` does, pruning after each. Returns how many
    weeks were downloaded a second time."""
    week, fetched, downloaded_again = first_new_week, set(_completed_weeks(store)), 0
    for check in range(CHECKS):
        clock += CHECK_SPACING
        if check % CHECKS_PER_NEW_WEEK == 0:
            _ok(store, week, clock, f"new-{check:03d}")
            fetched.add(week)
            store.prune(KEEP)
            week = next_week_id(week)
        for hole in store.missing_weeks():
            clock += FILL_SPACING
            downloaded_again += hole in fetched
            fetched.add(hole)
            _ok(store, hole, clock, f"fill-{check:03d}-{hole}")
            store.prune(KEEP)
    return downloaded_again


def test_backfill_after_an_outage_settles(env) -> None:
    settings, _ = env
    store = ReportsStore(settings.history_dir)
    seeded = _seed(store)
    after_outage = next_week_id(next_week_id(next_week_id(seeded[-1])))  # two weeks missed

    assert _simulate(store, after_outage, EPOCH + timedelta(days=KEEP)) == 0
    assert store.missing_weeks() == []


def test_a_rerun_of_an_old_week_does_not_start_a_refetch_cycle(env) -> None:
    settings, _ = env
    store = ReportsStore(settings.history_dir)
    seeded = _seed(store)
    clock = EPOCH + timedelta(days=KEEP)
    _ok(store, seeded[1], clock, "manual-rerun")

    assert _simulate(store, next_week_id(seeded[-1]), clock) == 0
    assert store.missing_weeks() == []
