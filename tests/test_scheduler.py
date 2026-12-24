import os
import asyncio
from datetime import datetime, timedelta

TEST_DB = "/tmp/test_rc_scheduler.db"


def _fresh_db():
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)
    os.environ["DB_PATH"] = TEST_DB
    from storage import Database
    db = Database(TEST_DB)
    db.initialize()
    return db


def _cleanup():
    os.environ.pop("DB_PATH", None)
    for suffix in ("", "-wal", "-shm"):
        p = TEST_DB + suffix
        if os.path.exists(p):
            os.remove(p)


class TestPairingAlgorithm:
    """C2: nobody is ever dropped, forbidden pairs are honoured."""

    def _covered(self, pairs, solo):
        seen = set()
        for a, b in pairs:
            assert a not in seen and b not in seen, "person appears twice"
            seen.add(a)
            seen.add(b)
        if solo is not None:
            assert solo not in seen, "solo also in a pair"
            seen.add(solo)
        return seen

    def test_even_no_history_full_matching(self):
        import scheduler as sc
        for _ in range(100):
            pairs, solo = sc._build_pairs([1, 2, 3, 4], set())
            assert solo is None
            assert self._covered(pairs, solo) == {1, 2, 3, 4}

    def test_forbidden_pair_never_used(self):
        import scheduler as sc
        for _ in range(100):
            pairs, solo = sc._build_pairs([1, 2, 3, 4], {(1, 2)})
            keys = {(min(a, b), max(a, b)) for a, b in pairs}
            assert (1, 2) not in keys
            assert self._covered(pairs, solo) == {1, 2, 3, 4}

    def test_two_only_forbidden_returns_none(self):
        import scheduler as sc
        assert sc._build_pairs([1, 2], {(1, 2)}) is None

    def test_three_all_forbidden_returns_none(self):
        import scheduler as sc
        assert sc._build_pairs([1, 2, 3], {(1, 2), (1, 3), (2, 3)}) is None

    def test_odd_one_forbidden_keeps_everyone(self):
        import scheduler as sc
        for _ in range(100):
            r = sc._build_pairs([1, 2, 3], {(1, 2)})
            assert r is not None
            pairs, solo = r
            assert self._covered(pairs, solo) == {1, 2, 3}
            assert (min(pairs[0][0], pairs[0][1]), max(pairs[0][0], pairs[0][1])) != (1, 2)


class TestExistingPairsC1:
    """C1: stored pairs compare equal as tuples, so the 12-month ban works."""

    def test_returns_plain_tuples(self):
        db = _fresh_db()
        try:
            db.increment_cycle_number()
            db.add_pair(1, 200, 100)
            existing = db.get_existing_pairs_last_year()
            assert existing == [(100, 200)]
            assert type(existing[0]) is tuple
            assert all(type(x) is int for x in existing[0])
        finally:
            _cleanup()

    def test_membership_works_without_manual_conversion(self):
        db = _fresh_db()
        try:
            db.increment_cycle_number()
            db.add_pair(1, 10, 20)
            existing = db.get_existing_pairs_last_year()
            # The bug: Row != tuple made this always False.
            assert (10, 20) in existing
            assert (min(10, 20), max(10, 20)) in existing
            assert (999, 998) not in existing
        finally:
            _cleanup()

    def test_pairs_over_a_year_old_not_returned(self):
        import sqlite3
        db = _fresh_db()
        try:
            db.increment_cycle_number()
            conn = sqlite3.connect(TEST_DB)
            conn.execute(
                "INSERT INTO pair_history (cycle_id, user_a_id, user_b_id, created_at) "
                "VALUES (1, 33, 44, datetime('now','-2 years'))"
            )
            conn.commit()
            conn.close()
            existing = db.get_existing_pairs_last_year()
            assert (33, 44) not in existing
        finally:
            _cleanup()


class TestActiveCycleRestoreC4:
    """C4: an already-open cycle survives a restart and keeps only its pairing job."""

    def test_get_incomplete_entries_covers_active_and_upcoming(self):
        db = _fresh_db()
        try:
            db.add_schedule_entry(1, "01.01.2020 10:00", "04.01.2020 18:00", 0)
            db.set_entry_status(1, "active")
            db.add_schedule_entry(2, "01.12.2030 10:00", "04.12.2030 18:00", 0)
            incomplete = db.get_incomplete_entries()
            statuses = {e["cycle_number"]: e["status"] for e in incomplete}
            assert statuses == {1: "active", 2: "upcoming"}
        finally:
            _cleanup()

    def test_restart_does_not_reopen_active_start(self):
        import scheduler as sc
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            db.add_schedule_entry(1, "01.01.2020 10:00", "04.01.2020 18:00", 0)
            db.set_entry_status(1, "active")

            # add_job_for_cycle only inspects jobs; no scheduler.start() needed,
            # which also avoids executing the stale 2020 pairing job.
            s = sc.CycleScheduler()
            s.scheduler = AsyncIOScheduler()
            asyncio.run(s.add_job_for_cycle(1, "01.01.2020 10:00", "04.01.2020 18:00", 0,
                                            add_start=False, advance=False))
            ids = {j.id for j in s.scheduler.get_jobs()}
            assert "pairing_1" in ids
            assert "start_1" not in ids
        finally:
            _cleanup()


class TestAutoNextCycleC3:
    def test_next_cycle_created_by_repeat_interval(self):
        import scheduler as sc
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            start = (datetime.now() + timedelta(days=1)).strftime("%d.%m.%Y %H:%M")
            pairs = (datetime.now() + timedelta(days=2)).strftime("%d.%m.%Y %H:%M")
            db.add_schedule_entry(1, start, pairs, 7)

            async def run():
                s = sc.CycleScheduler()
                s.scheduler = AsyncIOScheduler()
                s.scheduler.start()
                await s._schedule_next_cycle(1)
                entries = db.get_all_entries()
                assert len(entries) == 2
                assert entries[1]["cycle_number"] == 2
                s.shutdown()
            asyncio.run(run())
        finally:
            _cleanup()

    def test_no_auto_next_when_repeat_zero(self):
        import scheduler as sc
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            start = (datetime.now() + timedelta(days=1)).strftime("%d.%m.%Y %H:%M")
            pairs = (datetime.now() + timedelta(days=2)).strftime("%d.%m.%Y %H:%M")
            db.add_schedule_entry(1, start, pairs, 0)

            async def run():
                s = sc.CycleScheduler()
                s.scheduler = AsyncIOScheduler()
                s.scheduler.start()
                await s._schedule_next_cycle(1)
                assert len(db.get_all_entries()) == 1
                s.shutdown()
            asyncio.run(run())
        finally:
            _cleanup()


class TestRescheduleH1:
    """H1: reschedule moves the DateTrigger via run_date, not the bogus run_time kwarg."""

    def test_update_job_moves_trigger(self):
        import scheduler as sc
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            db.add_schedule_entry(1, "01.12.2030 10:00", "04.12.2030 18:00", 0)

            async def run():
                s = sc.CycleScheduler()
                s.scheduler = AsyncIOScheduler()
                s.scheduler.start()
                await s.add_job_for_cycle(1, "01.12.2030 10:00", "04.12.2030 18:00", 0)
                ok = await s.update_job_for_cycle(1, "05.12.2030 09:00", "06.12.2030 12:00", None)
                assert ok is True
                start = s.scheduler.get_job("start_1").next_run_time
                pairing = s.scheduler.get_job("pairing_1").next_run_time
                assert start.strftime("%d.%m.%Y %H:%M") == "05.12.2030 09:00"
                assert pairing.strftime("%d.%m.%Y %H:%M") == "06.12.2030 12:00"
                s.shutdown()
            asyncio.run(run())
        finally:
            _cleanup()


class TestPausedPersistenceH2:
    def test_is_enabled_reflects_flag(self):
        db = _fresh_db()
        try:
            import scheduler as sc
            assert sc.CycleScheduler.is_enabled() is True
            db.set_setting("bot_enabled", "false")
            assert sc.CycleScheduler.is_enabled() is False
            db.set_setting("bot_enabled", "true")
            assert sc.CycleScheduler.is_enabled() is True
        finally:
            _cleanup()


class TestLegacyMigrationM6:
    def test_legacy_schedule_migrates_once(self):
        import sqlite3
        if os.path.exists(TEST_DB):
            os.remove(TEST_DB)
        os.environ["DB_PATH"] = TEST_DB
        conn = sqlite3.connect(TEST_DB)
        conn.executescript("""
            CREATE TABLE schedules (id INTEGER PRIMARY KEY, join_start TEXT,
                pairs_time TEXT, repeat_interval_days INTEGER, created_at TIMESTAMP);
            INSERT INTO schedules (join_start, pairs_time, repeat_interval_days)
                VALUES ('01.01.2020 10:00','02.01.2020 18:00',0);
        """)
        conn.commit()
        conn.close()
        try:
            from storage import Database
            db = Database(TEST_DB)
            db.initialize()
            assert len(db.get_all_entries()) == 1
            db.initialize()
            db.initialize()
            assert len(db.get_all_entries()) == 1
        finally:
            _cleanup()


class TestDateValidationM4:
    """M4 ordering is enforced in bot.py; guard the scheduler against a bad window."""

    def test_advance_keeps_registration_before_pairs(self):
        import scheduler as sc
        now = datetime(2026, 1, 1, 12, 0)
        s = sc.CycleScheduler()
        j, p = s._advance_schedule(
            datetime(2020, 1, 1, 10, 0), datetime(2020, 1, 1, 18, 0), 3, now=now
        )
        assert p > j
        assert j > now


class TestSeriesAndOverlap:
    """Series model, /stop semantics and the overlap guard in storage."""

    def _fmt(self, dt):
        return dt.strftime("%d.%m.%Y %H:%M")

    def test_repeat_creates_own_series_root(self):
        db = _fresh_db()
        try:
            db.add_schedule_entry(1, self._fmt(datetime(2030, 1, 1, 10)), self._fmt(datetime(2030, 1, 1, 18)), 7)
            e = db.get_entry(1)
            assert e["series_id"] == 1
            assert e["series_enabled"] == 1
            assert db.get_series_entries(1)[0]["cycle_number"] == 1
        finally:
            _cleanup()

    def test_single_cycle_has_no_series(self):
        db = _fresh_db()
        try:
            db.add_schedule_entry(1, self._fmt(datetime(2030, 1, 1, 10)), self._fmt(datetime(2030, 1, 1, 18)), 0)
            e = db.get_entry(1)
            assert e["series_id"] is None
        finally:
            _cleanup()

    def test_disable_series_stops_extend_and_keeps_history(self):
        from storage import Database
        import sqlite3
        db = _fresh_db()
        try:
            db.add_schedule_entry(1, self._fmt(datetime(2030, 1, 1, 10)), self._fmt(datetime(2030, 1, 1, 18)), 7)
            db.disable_series(1)
            assert db.get_entry(1)["series_enabled"] == 0
        finally:
            _cleanup()

    def test_future_vs_completed_partition(self):
        db = _fresh_db()
        try:
            db.add_schedule_entry(1, self._fmt(datetime(2030, 1, 1, 10)), self._fmt(datetime(2030, 1, 1, 18)), 0)
            db.add_schedule_entry(2, self._fmt(datetime(2030, 2, 1, 10)), self._fmt(datetime(2030, 2, 1, 18)), 0)
            db.set_entry_status(2, "published")
            future = [e["cycle_number"] for e in db.get_future_entries()]
            completed = [e["cycle_number"] for e in db.get_completed_entries()]
            assert future == [1]
            assert completed == [2]
        finally:
            _cleanup()

    def test_has_time_overlap_detects_clash(self):
        db = _fresh_db()
        try:
            db.add_schedule_entry(1, self._fmt(datetime(2030, 3, 10, 10)), self._fmt(datetime(2030, 3, 12, 18)), 0)
            # fully before -> no overlap
            assert db.has_time_overlap(datetime(2030, 3, 1, 9), datetime(2030, 3, 1, 10)) is None
            # partial overlap -> clash found
            clash = db.has_time_overlap(datetime(2030, 3, 11, 9), datetime(2030, 3, 11, 10))
            assert clash is not None and clash["cycle_number"] == 1
        finally:
            _cleanup()

    def test_overlap_excludes_completed_and_self(self):
        db = _fresh_db()
        try:
            db.add_schedule_entry(1, self._fmt(datetime(2030, 3, 10, 10)), self._fmt(datetime(2030, 3, 12, 18)), 0)
            db.set_entry_status(1, "published")
            # published cycle must not block (no overlap even if dates clash)
            assert db.has_time_overlap(datetime(2030, 3, 11, 9), datetime(2030, 3, 11, 10)) is None
            # self-exclusion for /update
            db.add_schedule_entry(2, self._fmt(datetime(2030, 4, 10, 10)), self._fmt(datetime(2030, 4, 12, 18)), 0)
            assert db.has_time_overlap(datetime(2030, 4, 11, 9), datetime(2030, 4, 11, 10), exclude_cycle_number=2) is None
        finally:
            _cleanup()

    def test_halt_series_removes_upcoming_keeps_rest(self):
        from bot import _halt_series
        db = _fresh_db()
        try:
            db.add_schedule_entry(1, self._fmt(datetime(2030, 1, 1, 10)), self._fmt(datetime(2030, 1, 1, 18)), 7)
            db.add_schedule_entry(2, self._fmt(datetime(2030, 1, 8, 10)), self._fmt(datetime(2030, 1, 8, 18)), 7, series_id=1)
            db.add_schedule_entry(3, self._fmt(datetime(2030, 1, 15, 10)), self._fmt(datetime(2030, 1, 15, 18)), 7, series_id=1)
            db.set_entry_status(1, "active")
            db.set_entry_status(2, "upcoming")
            db.set_entry_status(3, "upcoming")

            class _Sched:
                scheduler = None
            removed = asyncio.run(_halt_series(db, _Sched(), 1))

            assert removed == [2, 3]
            assert db.get_entry(1) is not None and db.get_entry(1)["status"] == "active"
            assert db.get_entry(2) is None
            assert db.get_entry(3) is None
            assert db.get_entry(1)["series_enabled"] == 0
        finally:
            _cleanup()


class TestEarlyFireGuard:
    """A past-dated DateTrigger fires immediately (within misfire_grace_time).
    Both guards must refuse to publish/close a cycle before its planned time,
    so a prematurely-fired trigger cannot strand a later button press with
    'Цикл уже завершён'."""

    def test_send_start_message_refuses_early(self):
        import scheduler as sc
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            join = (datetime.now() + timedelta(hours=2)).strftime("%d.%m.%Y %H:%M")
            pairs = (datetime.now() + timedelta(hours=2, minutes=1)).strftime("%d.%m.%Y %H:%M")
            db.add_schedule_entry(1, join, pairs, 0)

            s = sc.CycleScheduler()
            s.scheduler = AsyncIOScheduler()
            asyncio.run(s.send_start_message(1))

            # Guard tripped: never flipped to active, no Telegram call.
            assert db.get_entry(1)["status"] == "upcoming"
            assert "start_1" in {j.id for j in s.scheduler.get_jobs()}
        finally:
            _cleanup()

    def test_execute_pairing_refuses_early(self):
        import scheduler as sc
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            join = (datetime.now() + timedelta(hours=2)).strftime("%d.%m.%Y %H:%M")
            pairs = (datetime.now() + timedelta(hours=2, minutes=1)).strftime("%d.%m.%Y %H:%M")
            db.add_schedule_entry(1, join, pairs, 0)
            db.set_entry_status(1, "active")

            s = sc.CycleScheduler()
            s.scheduler = AsyncIOScheduler()
            asyncio.run(s.execute_pairing(1))

            # Guard tripped before counting participants: cycle not completed.
            assert db.get_entry(1)["status"] == "active"
            assert "pairing_1" in {j.id for j in s.scheduler.get_jobs()}
        finally:
            _cleanup()

    def test_execute_pairing_proceeds_at_or_after_time(self):
        # A trigger that fires at/after pairs_time must NOT be blocked (otherwise
        # cycles never close). Zero participants -> <2 branch -> the 'nobody
        # registered' notice must actually land before the cycle is completed.
        import scheduler as sc
        import bot as botmod
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            past = (datetime.now() - timedelta(minutes=1)).strftime("%d.%m.%Y %H:%M")
            past2 = (datetime.now() - timedelta(minutes=5)).strftime("%d.%m.%Y %H:%M")
            db.add_schedule_entry(1, past2, past, 0)
            db.set_entry_status(1, "active")

            class _FakeMsg:
                message_id = 111
            class _FakeBot:
                async def send_message(self, *a, **k):
                    return _FakeMsg()
                async def delete_message(self, *a, **k):
                    return True
            botmod.get_bot_instance = lambda: _FakeBot()
            botmod.CHAT_ID = -100

            s = sc.CycleScheduler()
            s.scheduler = AsyncIOScheduler()
            asyncio.run(s.execute_pairing(1))
            assert db.get_entry(1)["status"] == "completed"
            assert db.get_pending_publish(1) is None
        finally:
            _cleanup()


class TestPendingPublishResume:
    """A pair summary that couldn't be published during a network outage is
    persisted and resumed (even after a restart) until it lands — only then is
    the cycle closed. This covers multi-hour outages without duplicate sends."""

    class _FakeBot:
        def __init__(self, fail_times=0):
            self.sent = []
            self.deleted = []
            self._fail = fail_times

        async def send_message(self, *a, **k):
            if self._fail > 0:
                self._fail -= 1
                raise RuntimeError("network down")
            self.sent.append(k.get("text"))
            class _M:
                message_id = 999
            return _M()

        async def delete_message(self, *a, **k):
            self.deleted.append(k.get("message_id"))
            return True

    def test_notenough_resumes_and_closes_only_after_delivery(self):
        import scheduler as sc
        import bot as botmod
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            db.add_schedule_entry(1, "01.12.2030 10:00", "04.12.2030 18:00", 0)
            db.set_entry_status(1, "active")
            db.create_cycle(1, "01.12.2030 10:00", "04.12.2030 18:00")
            db.set_start_message_id(1, 555)
            # Simulate: pairing computed during an outage, notice still undelivered.
            db.save_pending_publish(1, ["@x нет пары"], [], kind="notenough")

            # Bot still offline: publishing must not close the cycle.
            offline = self._FakeBot(fail_times=99)
            botmod.get_bot_instance = lambda: offline
            botmod.CHAT_ID = -100
            s = sc.CycleScheduler()
            s.scheduler = AsyncIOScheduler()
            # patch in-process retry delays to zero for the offline attempt
            import asyncio as _a
            orig_sleep = _a.sleep
            async def no_sleep(x):
                return None
            _a.sleep = no_sleep
            try:
                asyncio.run(s._publish_pending(1))
            finally:
                _a.sleep = orig_sleep
            assert db.get_entry(1)["status"] == "active"
            assert db.get_pending_publish(1) is not None

            # Network back (restart): resume finalizes and closes the cycle.
            online = self._FakeBot(fail_times=0)
            botmod.get_bot_instance = lambda: online
            asyncio.run(s._publish_pending(1))
            assert db.get_entry(1)["status"] == "completed"
            assert db.get_pending_publish(1) is None
            assert online.sent == ["@x нет пары"]
            assert online.deleted == [555]
        finally:
            _cleanup()

    def test_pairs_resume_finalizes_after_delivery(self):
        import scheduler as sc
        import bot as botmod
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            db.add_schedule_entry(1, "01.12.2030 10:00", "04.12.2030 18:00", 0)
            db.set_entry_status(1, "active")
            db.create_cycle(1, "01.12.2030 10:00", "04.12.2030 18:00")
            # Simulate: two-chunk summary, first chunk already sent (next_chunk=1).
            db.save_pending_publish(1, ["chunk0", "chunk1"], [[11, 22]], next_chunk=1)

            online = self._FakeBot(fail_times=0)
            botmod.get_bot_instance = lambda: online
            botmod.CHAT_ID = -100
            s = sc.CycleScheduler()
            s.scheduler = AsyncIOScheduler()
            asyncio.run(s._publish_pending(1))

            assert db.get_entry(1)["status"] == "published"
            assert db.get_pending_publish(1) is None
            # Only the not-yet-sent chunk was delivered (no duplicate of chunk0).
            assert online.sent == ["chunk1"]
            pairs = db.get_existing_pairs_last_year()
            assert (11, 22) in pairs
        finally:
            _cleanup()


class TestClosedCycleGuard:
    """A late-firing job (misfire grace / restart) must never re-open or
    re-publish a cycle that already published/completed. The cycle #2 incident
    was schedule_entries.status reverting to 'active' after a stale start job."""

    def test_send_start_message_skips_published(self):
        import scheduler as sc
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            db.add_schedule_entry(1, "01.12.2030 10:00", "04.12.2030 18:00", 0)
            db.create_cycle(1, "01.12.2030 10:00", "04.12.2030 18:00")
            db.set_cycle_status(1, "published")
            db.set_entry_status(1, "published")

            s = sc.CycleScheduler()
            s.scheduler = AsyncIOScheduler()
            asyncio.run(s.send_start_message(1))

            # Not resurrected: entry stays published, no start job created.
            assert db.get_entry(1)["status"] == "published"
            assert "start_1" not in {j.id for j in s.scheduler.get_jobs()}
        finally:
            _cleanup()

    def test_execute_pairing_skips_completed(self):
        import scheduler as sc
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            db.add_schedule_entry(1, "01.12.2030 10:00", "04.12.2030 18:00", 0)
            db.create_cycle(1, "01.12.2030 10:00", "04.12.2030 18:00")
            db.set_cycle_status(1, "completed")
            db.set_entry_status(1, "completed")

            s = sc.CycleScheduler()
            s.scheduler = AsyncIOScheduler()
            asyncio.run(s.execute_pairing(1))

            # Not re-published: entry stays completed, no pairing job created.
            assert db.get_entry(1)["status"] == "completed"
            assert "pairing_1" not in {j.id for j in s.scheduler.get_jobs()}
        finally:
            _cleanup()


class TestMissedJobAlert:
    """The missed-job DM must explain what failed, what 'pairing' means, and
    give concrete recovery commands with the right cycle number."""

    def test_pairing_alert_names_cycle_and_explains_pairing(self):
        import scheduler as sc
        entry = {"cycle_number": 2, "join_start": "25.11.2026 10:00",
                 "pairs_time": "25.11.2026 18:00", "status": "active"}
        text = sc._missed_alert_text("pairing_2", "pairing", 2, entry, "просрочено на 5 ч")
        assert "пары цикла #2" in text
        assert "Pairing" in text and "сведение в пары" in text
        assert "/update 2" in text and "/delete 2" in text
        assert "25.11.2026 18:00" in text

    def test_start_alert_names_poll_button(self):
        import scheduler as sc
        entry = {"cycle_number": 7, "join_start": "01.12.2026 10:00",
                 "pairs_time": "01.12.2026 18:00", "status": "upcoming"}
        text = sc._missed_alert_text("start_7", "start", 7, entry, "просрочено на 1 ч")
        assert "опрос" in text and "Участвую" in text
        assert "/update 7" in text and "/delete 7" in text

    def test_unknown_job_falls_back_to_schedule(self):
        import scheduler as sc
        text = sc._missed_alert_text("weird", "weird", None, None, "??")
        assert "/list-schedule" in text


class TestCatchUpMissed:
    """After a long outage (>6h misfire grace) the past-dated one-shot triggers
    are dropped by APScheduler. At restart they must be re-driven manually,
    without touching the stored grid dates and without recovering triggers that
    are still inside the grace window (those fire by themselves)."""

    class _FakeMsg:
        message_id = 999

    class _FakeBot:
        def __init__(self):
            self.sent = []

        async def send_message(self, *a, **k):
            self.sent.append(k.get("text"))
            return TestCatchUpMissed._FakeMsg()

        async def delete_message(self, *a, **k):
            return True

    def _patch_bot(self):
        import bot as botmod
        fb = self._FakeBot()
        botmod.get_bot_instance = lambda: fb
        botmod.CHAT_ID = -100
        return fb

    def test_late_registration_for_upcoming_cycle(self):
        import scheduler as sc
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            join = (datetime.now() - timedelta(hours=8)).strftime("%d.%m.%Y %H:%M")
            pairs = (datetime.now() + timedelta(hours=2)).strftime("%d.%m.%Y %H:%M")
            db.add_schedule_entry(1, join, pairs, 0)
            db.create_cycle(1, join, pairs)

            fb = self._patch_bot()
            s = sc.CycleScheduler()
            s.scheduler = AsyncIOScheduler()
            asyncio.run(s._catch_up_missed())

            assert db.get_entry(1)["status"] == "active"
            assert fb.sent and "Random Coffee #1" in fb.sent[0]
            # stored dates untouched — no drift
            assert db.get_entry(1)["join_start"] == join
            assert db.get_entry(1)["pairs_time"] == pairs
        finally:
            _cleanup()

    def test_lost_pairing_for_active_cycle(self):
        import scheduler as sc
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            join = (datetime.now() - timedelta(days=1)).strftime("%d.%m.%Y %H:%M")
            pairs = (datetime.now() - timedelta(hours=8)).strftime("%d.%m.%Y %H:%M")
            db.add_schedule_entry(1, join, pairs, 0)
            db.create_cycle(1, join, pairs)
            db.set_entry_status(1, "active")
            db.add_participant(1, 111, "alice")
            db.add_participant(1, 222, "bob")

            fb = self._patch_bot()
            s = sc.CycleScheduler()
            s.scheduler = AsyncIOScheduler()
            asyncio.run(s._catch_up_missed())

            assert db.get_entry(1)["status"] == "published"
            assert (111, 222) in db.get_existing_pairs_last_year()
            assert fb.sent and "Random Coffee #1" in fb.sent[0]
        finally:
            _cleanup()

    def test_within_grace_not_recovered(self):
        # 1h late is inside the 6h misfire grace — APScheduler fires it itself;
        # catch-up must not double-run.
        import scheduler as sc
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            join = (datetime.now() - timedelta(hours=2)).strftime("%d.%m.%Y %H:%M")
            pairs = (datetime.now() - timedelta(hours=1)).strftime("%d.%m.%Y %H:%M")
            db.add_schedule_entry(1, join, pairs, 0)
            db.create_cycle(1, join, pairs)
            db.set_entry_status(1, "active")
            db.add_participant(1, 111, "alice")
            db.add_participant(1, 222, "bob")

            fb = self._patch_bot()
            s = sc.CycleScheduler()
            s.scheduler = AsyncIOScheduler()
            asyncio.run(s._catch_up_missed())

            assert db.get_entry(1)["status"] == "active"
            assert fb.sent == []
        finally:
            _cleanup()

    def test_overdue_upcoming_cycle_pairs_and_completes(self):
        import scheduler as sc
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            join = (datetime.now() - timedelta(hours=30)).strftime("%d.%m.%Y %H:%M")
            pairs = (datetime.now() - timedelta(hours=8)).strftime("%d.%m.%Y %H:%M")
            db.add_schedule_entry(1, join, pairs, 0)
            db.create_cycle(1, join, pairs)

            fb = self._patch_bot()
            s = sc.CycleScheduler()
            s.scheduler = AsyncIOScheduler()
            asyncio.run(s._catch_up_missed())

            assert db.get_entry(1)["status"] == "completed"
            assert fb.sent and "никто не зарегистрировался" in fb.sent[0]
        finally:
            _cleanup()

    def test_series_extension_after_catchup_keeps_grid(self):
        # Cycle #1 pairs were 8h ago, registration 30h ago, repeat 7 days.
        # After the recovered publish, cycle #2 must land exactly on the
        # stored grid (+7 days from #1's dates), not rolled any further.
        import scheduler as sc
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            join = (datetime.now() - timedelta(hours=30)).strftime("%d.%m.%Y %H:%M")
            pairs = (datetime.now() - timedelta(hours=8)).strftime("%d.%m.%Y %H:%M")
            db.add_schedule_entry(1, join, pairs, 7)
            db.create_cycle(1, join, pairs)
            db.set_entry_status(1, "active")
            db.add_participant(1, 111, "alice")
            db.add_participant(1, 222, "bob")

            self._patch_bot()
            s = sc.CycleScheduler()
            s.scheduler = AsyncIOScheduler()
            asyncio.run(s._catch_up_missed())

            assert db.get_entry(1)["status"] == "published"
            e2 = db.get_entry(2)
            assert e2 is not None
            want_join = sc._parse_dt(join) + timedelta(days=7)
            want_pairs = sc._parse_dt(pairs) + timedelta(days=7)
            assert e2["join_start"] == want_join.strftime("%d.%m.%Y %H:%M")
            assert e2["pairs_time"] == want_pairs.strftime("%d.%m.%Y %H:%M")
        finally:
            _cleanup()

    def test_add_job_restore_without_advance_keeps_dates(self):
        # The restart path restores upcoming entries with advance=False so a
        # long outage never rolls the stored series grid by +N intervals.
        import scheduler as sc
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        db = _fresh_db()
        try:
            join = (datetime.now() - timedelta(hours=8)).strftime("%d.%m.%Y %H:%M")
            pairs = (datetime.now() + timedelta(hours=2)).strftime("%d.%m.%Y %H:%M")
            db.add_schedule_entry(1, join, pairs, 7)

            s = sc.CycleScheduler()
            s.scheduler = AsyncIOScheduler()
            asyncio.run(s.add_job_for_cycle(1, join, pairs, 7, advance=False))

            assert db.get_entry(1)["join_start"] == join
            assert {"start_1", "pairing_1"} <= {j.id for j in s.scheduler.get_jobs()}
        finally:
            _cleanup()
