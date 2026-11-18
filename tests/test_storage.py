import asyncio
import os
from contextlib import contextmanager


TEST_DB = "/tmp/test_random_coffee.db"


@contextmanager
def _isolated_test_db():
    """Ensure a clean DB for each test."""
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)

    from storage import Database as StorageDB
    db = StorageDB()
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(db.initialize())
        yield db
    finally:
        loop.close()
        if os.path.exists(TEST_DB):
            os.remove(TEST_DB)


class TestDatabaseInitialization:
    def test_initializes_tables(self):
        with _isolated_test_db() as db:
            assert db is not None

    def test_can_add_participant_to_new_cycle(self):
        with _isolated_test_db() as db:
            new_num = db.increment_cycle_number()
            assert new_num == 1

            success = db.add_participant(1, 12345, "test_user")
            assert success is True

            participants = db.get_participants(1)
            assert len(participants) == 1
            assert participants[0]["telegram_user_id"] == 12345
            assert participants[0]["username"] == "test_user"


class TestParticipantManagement:
    def test_duplicate_participant(self):
        with _isolated_test_db() as db:
            db.increment_cycle_number()
            assert db.add_participant(1, 12345, "alice") is True
            assert db.add_participant(1, 12345, "alice_dup") is False

            participants = db.get_participants(1)
            assert len(participants) == 1

    def test_multiple_participants_different_cycles(self):
        with _isolated_test_db() as db:
            n1 = db.increment_cycle_number()
            n2 = db.increment_cycle_number()
            assert n1 == 1
            assert n2 == 2

            db.add_participant(1, 11111, "user_a")
            db.add_participant(2, 11111, "user_a")
            db.add_participant(1, 22222, "user_b")

            p1 = db.get_participants(1)
            p2 = db.get_participants(2)

            assert len(p1) == 2
            assert len(p2) == 1

    def test_is_participant_returns_correctly(self):
        with _isolated_test_db() as db:
            db.increment_cycle_number()
            db.add_participant(1, 99999, "tester")

            assert db.is_participant(1, 99999) is True
            assert db.is_participant(1, 88888) is False


class TestPairHistory:
    def test_add_and_retrieve_pair(self):
        with _isolated_test_db() as db:
            db.increment_cycle_number()
            db.add_pair(1, 100, 200)

            existing_pairs = db.get_existing_pairs_last_year()
            assert (100, 200) in existing_pairs

    def test_pair_ordering_independent(self):
        with _isolated_test_db() as db:
            db.increment_cycle_number()
            db.add_pair(1, 100, 200)

            existing = db.get_existing_pairs_last_year()
            found = any(a == 100 and b == 200 for a, b in existing)
            assert found is True

    def test_old_pairs_filtered_out(self):
        import aiosqlite
        with _isolated_test_db() as db:
            db.increment_cycle_number()

            conn = aiosqlite.connect(TEST_DB)
            conn.execute(
                "INSERT INTO pair_history "
                "(cycle_id, user_a_id, user_b_id, created_at) "
                "VALUES (1, 555, 666, datetime('now', '-2 years'))"
            )
            conn.commit()
            conn.close()

            existing_pairs = db.get_existing_pairs_last_year()
            assert (555, 666) not in existing_pairs

    def test_cleanup_removes_old_pairs(self):
        import aiosqlite
        with _isolated_test_db() as db:
            db.increment_cycle_number()

            conn = aiosqlite.connect(TEST_DB)
            conn.execute(
                "INSERT INTO pair_history "
                "(cycle_id, user_a_id, user_b_id, created_at) "
                "VALUES (1, 777, 888, datetime('now', '-2 years')), "
                "(1, 999, 1000, datetime('now', '-2 years'))"
            )
            conn.commit()
            conn.close()

            db.cleanup_old_pairs()

            existing_pairs = db.get_existing_pairs_last_year()
            assert (777, 888) not in existing_pairs
            assert (999, 1000) not in existing_pairs


class TestScheduleOperations:
    def test_set_and_get_schedule(self):
        with _isolated_test_db() as db:
            db.set_schedule("10:00 monday", "18:00 thursday", 4)

            schedule = db.get_schedule()
            assert schedule is not None
            assert schedule["join_start"] == "10:00 monday"
            assert schedule["pairs_time"] == "18:00 thursday"
            assert schedule["registration_duration_days"] == 4

    def test_update_schedule(self):
        with _isolated_test_db() as db:
            db.set_schedule("09:00 monday", "17:00 wednesday", 3)
            db.update_schedule("10:00 tuesday", "16:00 friday", 5)

            schedule = db.get_schedule()
            assert schedule["join_start"] == "10:00 tuesday"
            assert schedule["pairs_time"] == "16:00 friday"
            assert schedule["registration_duration_days"] == 5

    def test_empty_schedule_returns_none(self):
        with _isolated_test_db() as db:
            schedule = db.get_schedule()
            assert schedule is None


class TestCycleStatus:
    def test_increment_cycle_number(self):
        with _isolated_test_db() as db:
            n1 = db.increment_cycle_number()
            n2 = db.increment_cycle_number()
            n3 = db.increment_cycle_number()

            assert n1 == 1
            assert n2 == 2
            assert n3 == 3

    def test_set_cycle_status(self):
        with _isolated_test_db() as db:
            db.increment_cycle_number()
            db.set_cycle_status(1, "completed")

            active_cycle = db.get_active_cycle()
            # After setting to 'completed', it shouldn't be returned by get_active_cycle
            assert active_cycle is None


class TestUserHistory:
    def test_get_participation_history(self):
        with _isolated_test_db() as db:
            n1 = db.increment_cycle_number()
            db.add_participant(n1, 12345, "alice")

            n2 = db.increment_cycle_number()
            db.add_participant(n2, 12345, "alice")
            db.add_participant(n2, 67890, "bob")

            history = db.get_user_participation_history(12345)

            assert len(history) == 2
            assert history[0]["cycle_number"] == n2
            assert history[1]["cycle_number"] == n1

    def test_user_no_participation(self):
        with _isolated_test_db() as db:
            history = db.get_user_participation_history(99999)
            assert len(history) == 0
