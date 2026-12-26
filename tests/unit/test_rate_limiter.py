"""Step 21 unit test: lockout after N failures, per-key isolation, reset."""

from __future__ import annotations

from app.core.security import MAX_TRACKED_KEYS, LoginRateLimiter

IP_A = "10.0.0.5"
IP_B = "10.0.0.9"


def test_locks_after_max_attempts() -> None:
    limiter = LoginRateLimiter(max_attempts=3)
    assert limiter.record_failure(IP_A) is False
    assert limiter.record_failure(IP_A) is False
    assert limiter.record_failure(IP_A) is True  # third failure locks
    assert limiter.begin_attempt(IP_A) is False


def test_lockout_is_per_key() -> None:
    limiter = LoginRateLimiter(max_attempts=2)
    limiter.record_failure(IP_A)
    limiter.record_failure(IP_A)
    assert limiter.begin_attempt(IP_A) is False
    # A different client (real IP via --proxy-headers) is unaffected.
    assert limiter.begin_attempt(IP_B) is True


def test_reset_clears_failures() -> None:
    limiter = LoginRateLimiter(max_attempts=3)
    limiter.record_failure(IP_A)
    limiter.reset(IP_A)
    assert limiter.record_failure(IP_A) is False  # counter started over
    assert limiter.begin_attempt(IP_A) is True


def test_failure_window_expires() -> None:
    # Failures older than window_seconds don't count toward a lockout: a fake clock lets
    # us cross the window without sleeping.
    clock = [0.0]
    limiter = LoginRateLimiter(max_attempts=3, window_seconds=5)
    limiter._now = lambda: clock[0]
    assert limiter.record_failure(IP_A) is False  # 1st in the window
    assert limiter.record_failure(IP_A) is False  # 2nd
    clock[0] = 10.0  # past the 5s window -> the stale count resets
    assert limiter.record_failure(IP_A) is False  # counts as the 1st of a fresh window
    assert limiter.begin_attempt(IP_A) is True  # not locked despite three total failures


def test_expired_entries_purged_when_maps_grow() -> None:
    # Distinct IPs are otherwise never dropped; the opportunistic purge must bound the
    # map once it outgrows MAX_TRACKED_KEYS. A fake clock avoids real sleeping.
    clock = [0.0]
    limiter = LoginRateLimiter(window_seconds=1)
    limiter._now = lambda: clock[0]

    for index in range(MAX_TRACKED_KEYS + 500):
        limiter.record_failure(f"10.{index // 65536}.{(index // 256) % 256}.{index % 256}")
    assert len(limiter._failures) == MAX_TRACKED_KEYS + 500

    clock[0] = 100.0  # advance well past the 1s window -> all prior entries are expired
    limiter.record_failure("172.16.0.1")
    assert len(limiter._failures) <= MAX_TRACKED_KEYS


def test_attempts_in_flight_count_against_the_limit() -> None:
    """A burst sent at once: each claim is taken before any verification has failed."""
    limiter = LoginRateLimiter(max_attempts=3)
    claims = [limiter.begin_attempt(IP_A) for _ in range(10)]
    assert claims == [True, True, True] + [False] * 7


def test_a_returned_claim_frees_its_place() -> None:
    limiter = LoginRateLimiter(max_attempts=2)
    assert limiter.begin_attempt(IP_A) is True
    assert limiter.begin_attempt(IP_A) is True
    assert limiter.begin_attempt(IP_A) is False
    limiter.end_attempt(IP_A)  # a sign-in that succeeded, or a request that died
    assert limiter.begin_attempt(IP_A) is True
    assert limiter._in_flight == {IP_A: 2}


def test_failures_and_claims_together_reach_the_limit() -> None:
    limiter = LoginRateLimiter(max_attempts=3)
    limiter.record_failure(IP_A)
    limiter.record_failure(IP_A)
    assert limiter.begin_attempt(IP_A) is True  # the third and last
    assert limiter.begin_attempt(IP_A) is False


def test_a_finished_claim_leaves_nothing_behind() -> None:
    limiter = LoginRateLimiter()
    limiter.begin_attempt(IP_A)
    limiter.end_attempt(IP_A)
    assert limiter._in_flight == {}


def test_a_lockout_is_reported_once_however_often_it_is_refused() -> None:
    """A refused attempt costs the client nothing, so a report for each one let a locked-out
    address fill the audit log. The lock itself is the report; the refusals add none."""
    clock = [0.0]
    limiter = LoginRateLimiter(max_attempts=2, lock_seconds=60)
    limiter._now = lambda: clock[0]
    limiter.record_failure(IP_A)
    assert limiter.record_failure(IP_A) is True  # locks, and the caller reports that

    assert [limiter.claim_refusal_report(IP_A) for _ in range(50)] == [False] * 50
    assert limiter.claim_refusal_report(IP_B) is True  # another address is its own story

    clock[0] = 61.0  # the lockout has run out: the next one is news again
    assert limiter.claim_refusal_report(IP_A) is True
    assert limiter.claim_refusal_report(IP_A) is False


def test_a_refusal_before_any_lock_is_reported_once() -> None:
    """A burst is refused while its first guesses are still being checked, with no lock yet."""
    limiter = LoginRateLimiter(max_attempts=1)
    assert limiter.begin_attempt(IP_A) is True
    assert limiter.begin_attempt(IP_A) is False

    assert limiter.claim_refusal_report(IP_A) is True
    assert limiter.claim_refusal_report(IP_A) is False


def test_a_successful_sign_in_clears_the_reported_lockout() -> None:
    limiter = LoginRateLimiter(max_attempts=1)
    limiter.record_failure(IP_A)
    limiter.reset(IP_A)

    assert limiter.claim_refusal_report(IP_A) is True
