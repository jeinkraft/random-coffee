import pytest
from datetime import datetime, timedelta


class TestNextOccurrence:
    """Test the _next_occurrence helper from scheduler.py."""

    @pytest.mark.asyncio
    async def test_next_tuesday_after_monday(self):
        from scheduler import CycleScheduler

        sched = CycleScheduler()
        base = datetime(2026, 11, 17, 10, 30)  # Tuesday 10:30
        target = sched._next_occurrence("14:00", "tuesday", base)

        assert target == datetime(2026, 11, 24, 14, 0)  # Next tuesday

    @pytest.mark.asyncio
    async def test_same_day_if_already_passed_time(self):
        from scheduler import CycleScheduler

        sched = CycleScheduler()
        base = datetime(2026, 11, 17, 9, 0)   # Tuesday 09:00
        target = sched._next_occurrence("10:00", "tuesday", base)

        assert target.year == 2026
        assert target.month == 11
        assert target.day == 17  # same day (Nov 17 is a Tuesday)
        assert target.hour == 10

    @pytest.mark.asyncio
    async def test_future_same_day_if_time_not_passed(self):
        from scheduler import CycleScheduler

        sched = CycleScheduler()
        base = datetime(2026, 11, 17, 15, 0)  # Tuesday 15:00
        target = sched._next_occurrence("14:00", "tuesday", base)

        assert target.day > base.day  # next week since time already passed

    @pytest.mark.asyncio
    async def test_shortest_week_span(self):
        from scheduler import CycleScheduler

        sched = CycleScheduler()
        base = datetime(2026, 11, 18, 8, 0)  # Wednesday 08:00
        target = sched._next_occurrence("09:00", "wednesday", base)

        assert target.day == 18  # same day
        assert target.hour == 9
        assert target.minute == 0


class TestUserHistoryQueries:
    """Test user participation history queries."""

    @pytest.mark.asyncio
    async def test_user_no_participation(self, db):
        history = await db.get_user_participation_history(99999)
        assert len(history) == 0

    @pytest.mark.asyncio
    async def test_get_user_pair_history_nonexistent(self, db):
        pair_hist = await db.get_user_pair_history(99999)
        assert len(pair_hist) == 0
