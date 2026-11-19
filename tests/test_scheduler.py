import pytest
from datetime import datetime, timedelta


class TestAdvanceSchedule:
    """Test the _advance_schedule helper from scheduler.py."""

    def test_dates_in_future_no_change(self):
        from scheduler import CycleScheduler

        sched = CycleScheduler()
        now = datetime(2026, 11, 17, 10, 0)
        join_dt = datetime(2026, 11, 20, 10, 0)  # future
        pairs_dt = datetime(2026, 11, 23, 18, 0)

        j, p = sched._advance_schedule(join_dt, pairs_dt, 7, now=now)

        assert j == join_dt
        assert p == pairs_dt

    def test_start_in_past_advances(self):
        from scheduler import CycleScheduler

        sched = CycleScheduler()
        now = datetime(2026, 11, 20, 10, 0)
        join_dt = datetime(2026, 11, 17, 10, 0)  # past
        pairs_dt = datetime(2026, 11, 20, 18, 0)

        j, p = sched._advance_schedule(join_dt, pairs_dt, 7, now=now)

        assert j > now
        assert p > j
        assert (p - j) == (pairs_dt - join_dt)

    def test_multiple_advances_needed(self):
        from scheduler import CycleScheduler

        sched = CycleScheduler()
        now = datetime(2026, 12, 10, 10, 0)
        join_dt = datetime(2026, 11, 1, 10, 0)  # way in the past
        pairs_dt = datetime(2026, 11, 4, 18, 0)

        j, p = sched._advance_schedule(join_dt, pairs_dt, 7, now=now)

        assert j > now
        assert p > j
        # Should have advanced by 7 days each time
        diff = (j - join_dt).days
        assert diff % 7 == 0

    def test_cross_year_boundary(self):
        from scheduler import CycleScheduler

        sched = CycleScheduler()
        now = datetime(2026, 12, 28, 10, 0)
        join_dt = datetime(2026, 12, 25, 10, 0)  # past
        pairs_dt = datetime(2026, 12, 28, 18, 0)
        repeat = 7

        j, p = sched._advance_schedule(join_dt, pairs_dt, repeat, now=now)

        assert j > now
        assert j.year == 2027

    def test_zero_repeat_does_not_loop(self):
        from scheduler import CycleScheduler

        sched = CycleScheduler()
        now = datetime(2026, 11, 20, 10, 0)
        join_dt = datetime(2026, 11, 17, 10, 0)  # past
        pairs_dt = datetime(2026, 11, 20, 18, 0)

        j, p = sched._advance_schedule(join_dt, pairs_dt, 0, now=now)

        # Zero repeat: dates stay as-is (no infinite loop)
        assert j == join_dt
        assert p == pairs_dt
