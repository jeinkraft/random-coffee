import os


TEST_DB = "/tmp/test_random_coffee.db"


def _cleanup_db():
    if os.path.exists(TEST_DB):
        os.remove(TEST_DB)


def _setup_db():
    _cleanup_db()
    from storage import Database as StorageDB
    db = StorageDB(TEST_DB)
    db.initialize()
    return db


class TestDatabaseInitialization:
    def test_initializes_tables(self):
        db = _setup_db()
        assert db is not None
        _cleanup_db()

    def test_can_add_participant_to_new_cycle(self):
        db = _setup_db()

        new_num = db.increment_cycle_number()
        assert new_num == 1

        success = db.add_participant(1, 12345, "test_user")
        assert success is True

        participants = db.get_participants(1)
        assert len(participants) == 1
        assert participants[0]["telegram_user_id"] == 12345
        assert participants[0]["username"] == "test_user"

        _cleanup_db()


class TestParticipantManagement:
    def test_duplicate_participant(self):
        db = _setup_db()

        db.increment_cycle_number()
        assert db.add_participant(1, 12345, "alice") is True
        assert db.add_participant(1, 12345, "alice_dup") is False

        participants = db.get_participants(1)
        assert len(participants) == 1

        _cleanup_db()

    def test_multiple_participants_different_cycles(self):
        db = _setup_db()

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

        _cleanup_db()

    def test_is_participant_returns_correctly(self):
        db = _setup_db()

        db.increment_cycle_number()
        db.add_participant(1, 99999, "tester")

        assert db.is_participant(1, 99999) is True
        assert db.is_participant(1, 88888) is False

        _cleanup_db()


class TestPairHistory:
    def test_add_and_retrieve_pair(self):
        db = _setup_db()

        db.increment_cycle_number()
        db.add_pair(1, 100, 200)

        existing_pairs = db.get_existing_pairs_last_year()
        pair_tuples = [(row[0], row[1]) for row in existing_pairs]
        assert (100, 200) in pair_tuples

        _cleanup_db()

    def test_pair_ordering_independent(self):
        db = _setup_db()

        db.increment_cycle_number()
        db.add_pair(1, 100, 200)

        existing = db.get_existing_pairs_last_year()
        pair_tuples = [(row[0], row[1]) for row in existing]
        found = any(a == 100 and b == 200 for a, b in pair_tuples)
        assert found is True

        _cleanup_db()

    def test_old_pairs_filtered_out(self):
        import sqlite3
        db = _setup_db()

        db.increment_cycle_number()

        conn = sqlite3.connect(TEST_DB)
        conn.execute(
            "INSERT INTO pair_history "
            "(cycle_id, user_a_id, user_b_id, created_at) "
            "VALUES (1, 555, 666, datetime('now', '-2 years'))"
        )
        conn.commit()
        conn.close()

        existing_pairs = db.get_existing_pairs_last_year()
        pair_tuples = [(row[0], row[1]) for row in existing_pairs]
        assert (555, 666) not in pair_tuples

        _cleanup_db()

    def test_cleanup_removes_old_pairs(self):
        import sqlite3
        db = _setup_db()

        db.increment_cycle_number()

        conn = sqlite3.connect(TEST_DB)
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
        pair_tuples = [(row[0], row[1]) for row in existing_pairs]
        assert (777, 888) not in pair_tuples
        assert (999, 1000) not in pair_tuples

        _cleanup_db()


class TestScheduleEntries:
    def test_add_and_get_schedule_entries(self):
        db = _setup_db()

        db.add_schedule_entry(1, "2024-11-25 10:00", "2024-11-28 18:00", 7)

        entries = db.get_all_entries()
        assert len(entries) == 1
        assert entries[0]["cycle_number"] == 1
        assert entries[0]["join_start"] == "2024-11-25 10:00"
        assert entries[0]["pairs_time"] == "2024-11-28 18:00"
        assert entries[0]["repeat_interval_days"] == 7
        assert entries[0]["status"] == "upcoming"

        _cleanup_db()

    def test_update_schedule_entry(self):
        db = _setup_db()

        db.add_schedule_entry(1, "2024-11-25 09:00", "2024-11-29 17:00", 3)
        db.update_schedule_entry(1, join_start="2024-12-01 10:00", pairs_time="2024-12-04 16:00")

        entries = db.get_all_entries()
        assert entries[0]["join_start"] == "2024-12-01 10:00"
        assert entries[0]["pairs_time"] == "2024-12-04 16:00"
        assert entries[0]["repeat_interval_days"] == 3  # unchanged

        _cleanup_db()

    def test_remove_schedule_entry(self):
        db = _setup_db()

        db.add_schedule_entry(1, "2024-11-25 10:00", "2024-11-28 18:00", 7)
        assert db.remove_schedule_entry(1) is True
        assert len(db.get_all_entries()) == 0

        _cleanup_db()

    def test_next_cycle_number(self):
        db = _setup_db()

        assert db.next_cycle_number() == 1

        db.add_schedule_entry(1, "2024-11-25 10:00", "2024-11-28 18:00", 7)
        assert db.next_cycle_number() == 2

        db.add_schedule_entry(2, "2024-12-01 10:00", "2024-12-04 18:00", 7)
        assert db.next_cycle_number() == 3

        _cleanup_db()

    def test_empty_entries(self):
        db = _setup_db()

        entries = db.get_all_entries()
        assert len(entries) == 0

        upcoming = db.get_upcoming_entries()
        assert len(upcoming) == 0

        _cleanup_db()


class TestCycleStatus:
    def test_increment_cycle_number(self):
        db = _setup_db()

        n1 = db.increment_cycle_number()
        n2 = db.increment_cycle_number()
        n3 = db.increment_cycle_number()

        assert n1 == 1
        assert n2 == 2
        assert n3 == 3

        _cleanup_db()

    def test_set_cycle_status(self):
        db = _setup_db()

        db.increment_cycle_number()
        db.set_cycle_status(1, "completed")

        active_cycle = db.get_active_cycle()
        assert active_cycle is None

        _cleanup_db()


class TestUserHistory:
    def test_get_participation_history(self):
        db = _setup_db()

        n1 = db.increment_cycle_number()
        db.add_participant(n1, 12345, "alice")

        n2 = db.increment_cycle_number()
        db.add_participant(n2, 12345, "alice")
        db.add_participant(n2, 67890, "bob")

        history = db.get_user_participation_history(12345)

        assert len(history) == 2
        assert history[0]["cycle_number"] == n2
        assert history[1]["cycle_number"] == n1

        _cleanup_db()

    def test_user_no_participation(self):
        db = _setup_db()

        history = db.get_user_participation_history(99999)
        assert len(history) == 0

        _cleanup_db()
