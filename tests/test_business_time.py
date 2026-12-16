import random
from datetime import datetime, time, timedelta

import pytest

from sla_engine.business_time import Calendar, NaiveDatetimeError, add_business_seconds, business_seconds

from .conftest import chi, utc

H = 3600


@pytest.fixture
def biz(policy):
    return policy.calendars["us_central_business"]


def test_weekend_is_skipped(biz):
    friday_5pm = chi(2026, 11, 6, 17, 0)
    assert add_business_seconds(biz, friday_5pm, 2 * H) == chi(2026, 11, 9, 9, 0)
    assert business_seconds(biz, friday_5pm, chi(2026, 11, 9, 9, 0)) == 2 * H


def test_start_outside_hours_waits_for_opening(biz):
    saturday = chi(2026, 11, 7, 12, 0)
    assert add_business_seconds(biz, saturday, H) == chi(2026, 11, 9, 9, 0)
    assert business_seconds(biz, saturday, chi(2026, 11, 8, 23, 0)) == 0


def test_holidays_are_skipped(biz):
    # Thanksgiving Thursday and the Friday after are holidays, then a weekend.
    wednesday_5pm = chi(2026, 11, 25, 17, 0)
    assert add_business_seconds(biz, wednesday_5pm, 2 * H) == chi(2026, 11, 30, 9, 0)
    assert business_seconds(biz, chi(2026, 11, 26, 8), chi(2026, 11, 27, 18)) == 0


def test_spring_forward_weekend_shifts_the_utc_opening(biz):
    # DST starts Sunday 2026-03-08. Friday 17:00 CST is 23:00 UTC; Monday 09:00 CDT is 14:00 UTC.
    due = add_business_seconds(biz, chi(2026, 3, 6, 17, 0), 2 * H)
    assert due == utc(2026, 3, 9, 14, 0)
    assert business_seconds(biz, utc(2026, 3, 6, 23, 0), utc(2026, 3, 9, 14, 0)) == 2 * H


def test_fall_back_weekend_shifts_the_utc_opening(biz):
    # DST ends Sunday 2026-11-01. Friday 17:00 CDT is 22:00 UTC; Monday 09:00 CST is 15:00 UTC.
    due = add_business_seconds(biz, chi(2026, 10, 30, 17, 0), 2 * H)
    assert due == utc(2026, 11, 2, 15, 0)


def test_window_spanning_the_dst_jump_counts_real_elapsed_time():
    nights = Calendar("nights", "America/Chicago", hours={d: (time(0), time(4)) for d in range(7)})
    assert business_seconds(nights, chi(2026, 3, 8, 0), chi(2026, 3, 9, 0)) == 3 * H  # 02:00-03:00 does not exist
    assert business_seconds(nights, chi(2026, 11, 1, 0), chi(2026, 11, 2, 0)) == 5 * H  # 01:00-02:00 happens twice
    assert business_seconds(nights, chi(2026, 11, 3, 0), chi(2026, 11, 4, 0)) == 4 * H


def test_seven_day_calendar_counts_a_normal_day_on_dst_sunday():
    every_day = Calendar("every_day", "America/Chicago", hours={d: (time(8), time(18)) for d in range(7)})
    assert business_seconds(every_day, chi(2026, 3, 8, 0), chi(2026, 3, 9, 0)) == 10 * H
    assert business_seconds(every_day, chi(2026, 11, 1, 0), chi(2026, 11, 2, 0)) == 10 * H


def test_midnight_close():
    late = Calendar("late", "America/Chicago", hours={0: (time(20), None)})
    assert business_seconds(late, chi(2026, 11, 2, 0), chi(2026, 11, 3, 6)) == 4 * H


def test_always_on_is_plain_elapsed_time_across_dst(policy):
    always = policy.calendars["always_on"]
    start = chi(2026, 11, 1, 0, 30)
    assert business_seconds(always, start, chi(2026, 11, 1, 3, 30)) == 4 * H  # the extra 01:00 hour counts
    assert add_business_seconds(always, start, 4 * H) == chi(2026, 11, 1, 3, 30)


def test_add_and_count_are_inverses(biz):
    rng = random.Random(11)
    for _ in range(300):
        start = chi(2026, 1, 1) + timedelta(seconds=rng.randrange(400 * 24 * H))
        seconds = rng.randrange(1, 80 * H)
        end = add_business_seconds(biz, start, seconds)
        assert business_seconds(biz, start, end) == seconds
        assert business_seconds(biz, start, end - timedelta(seconds=1)) == seconds - 1


def test_zero_and_negative_durations(biz):
    start = chi(2026, 11, 2, 9)
    assert add_business_seconds(biz, start, 0) == start
    assert business_seconds(biz, start, start - timedelta(hours=1)) == 0


def test_calendar_with_no_working_time_fails_loudly():
    with pytest.raises(ValueError, match="no working time"):
        add_business_seconds(Calendar("empty"), chi(2026, 11, 2), 60)


def test_naive_datetimes_are_rejected(biz):
    with pytest.raises(NaiveDatetimeError):
        business_seconds(biz, datetime(2026, 11, 2, 9), chi(2026, 11, 2, 10))
    with pytest.raises(NaiveDatetimeError):
        add_business_seconds(biz, datetime(2026, 11, 2, 9), 60)
