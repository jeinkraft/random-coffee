import pytest
from datetime import datetime, timedelta


class TestNextOccurrence:
    """Test the _next_occurrence helper from scheduler.py."""

    def test_next_tuesday_same_day_if_time_not_passed(self):
        from scheduler import CycleScheduler

        sched = CycleScheduler()
        base = datetime(2026, 11, 17, 10, 30)  # Tuesday 10:30
        target = sched._next_occurrence("14:00", "tuesday", base)

        # Same Tuesday because 14:00 > 10:30
        assert target == datetime(2026, 11, 17, 14, 0)

    def test_same_day_if_time_not_yet_passed(self):
        from scheduler import CycleScheduler

        sched = CycleScheduler()
        base = datetime(2026, 11, 17, 9, 0)   # Tuesday 09:00
        target = sched._next_occurrence("10:00", "tuesday", base)

        assert target.year == 2026
        assert target.month == 11
        assert target.day == 17  # same day (Nov 17 is a Tuesday)
        assert target.hour == 10

    def test_next_week_if_time_already_passed(self):
        from scheduler import CycleScheduler

        sched = CycleScheduler()
        base = datetime(2026, 11, 17, 15, 0)  # Tuesday 15:00
        target = sched._next_occurrence("14:00", "tuesday", base)

        assert target.day > base.day  # next week since time already passed

    def test_shortest_week_span(self):
        from scheduler import CycleScheduler

        sched = CycleScheduler()
        base = datetime(2026, 11, 18, 8, 0)  # Wednesday 08:00
        target = sched._next_occurrence("09:00", "wednesday", base)

        assert target.day == 18  # same day
        assert target.hour == 9
        assert target.minute == 0

    def test_cross_year_boundary(self):
        from scheduler import CycleScheduler

        sched = CycleScheduler()
        base = datetime(2026, 12, 28, 10, 0)  # Monday
        target = sched._next_occurrence("09:00", "monday", base)

        # 28 Dec 2026 is Monday, 09:00 < 10:00, so next Monday is Jan 4 2027
        assert target.year == 2027
        assert target.month == 1
        assert target.day == 4
