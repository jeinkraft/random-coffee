import sqlite3
import os


DB_PATH = os.environ.get("DB_PATH", "bot_data/bot.db")


class Database:
    def __init__(self, db_path=None):
        self._db_path = db_path or DB_PATH
        self._lock = None  # thread safety

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, check_same_thread=False, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=3000")
        return conn

    def initialize(self):
        """Create tables if they don't exist."""
        db_dir = os.path.dirname(self._db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir, exist_ok=True)

        conn = self._get_connection()
        try:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    join_start TEXT NOT NULL,
                    pairs_time TEXT NOT NULL,
                    repeat_interval_days INTEGER DEFAULT 7,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS cycles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_number INTEGER UNIQUE NOT NULL,
                    started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    status TEXT DEFAULT 'pending'
                        CHECK (status IN ('pending', 'registration', 'pairing', 'published', 'completed')),
                    join_deadline TEXT,
                    pairs_deadline TEXT
                );

                CREATE TABLE IF NOT EXISTS cycle_participants (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_id INTEGER NOT NULL,
                    telegram_user_id BIGINT NOT NULL,
                    username TEXT,
                    joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (cycle_id) REFERENCES cycles(id) ON DELETE CASCADE,
                    UNIQUE(cycle_id, telegram_user_id)
                );

                CREATE TABLE IF NOT EXISTS pair_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_id INTEGER NOT NULL,
                    user_a_id BIGINT NOT NULL,
                    user_b_id BIGINT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (cycle_id) REFERENCES cycles(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_pair_lookup ON pair_history(user_a_id, user_b_id, created_at);
            """)
            conn.commit()
        finally:
            conn.close()

    # ---- SCHEDULES ----

    def get_schedule(self) -> dict | None:
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT join_start, pairs_time, repeat_interval_days FROM schedules LIMIT 1"
            )
            row = cursor.fetchone()
        finally:
            conn.close()

        if row is None:
            return None
        return {
            "join_start": row[0],
            "pairs_time": row[1],
            "repeat_interval_days": row[2] if row[2] is not None else 7,
        }

    def set_schedule(
        self,
        join_start: str,
        pairs_time: str,
        repeat_interval_days: int = 7,
    ):
        conn = self._get_connection()
        try:
            # Ensure exactly one row exists; upsert via INSERT OR REPLACE on id=1
            conn.execute(
                """INSERT INTO schedules (id, join_start, pairs_time, repeat_interval_days)
                   VALUES (1, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     join_start=excluded.join_start,
                     pairs_time=excluded.pairs_time,
                     repeat_interval_days=excluded.repeat_interval_days""",
                (join_start, pairs_time, repeat_interval_days),
            )
            conn.commit()
        finally:
            conn.close()

    def update_schedule(
        self,
        join_start: str,
        pairs_time: str,
        repeat_interval_days: int,
    ):
        conn = self._get_connection()
        try:
            conn.execute(
                """UPDATE schedules SET join_start=?, pairs_time=?,
                   repeat_interval_days=? WHERE id=1""",
                (join_start, pairs_time, repeat_interval_days),
            )
            conn.commit()
        finally:
            conn.close()

    # ---- CYCLES ----

    def create_cycle(
        self,
        cycle_number: int,
        join_deadline: str,
        pairs_deadline: str,
    ):
        conn = self._get_connection()
        try:
            conn.execute(
                """INSERT INTO cycles (cycle_number, status, join_deadline, pairs_deadline)
                   VALUES (?, 'registration', ?, ?)""",
                (cycle_number, join_deadline, pairs_deadline),
            )
            conn.commit()
        finally:
            conn.close()

    def get_active_cycle(self) -> dict | None:
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT * FROM cycles WHERE status='registration' ORDER BY cycle_number DESC LIMIT 1"
            )
            row = cursor.fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return dict(row)

    def _get_cycle_by_number(self, cycle_number: int) -> dict | None:
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT * FROM cycles WHERE cycle_number=?", (cycle_number,)
            )
            row = cursor.fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return dict(row)

    def set_cycle_status(self, cycle_number: int, status: str):
        conn = self._get_connection()
        try:
            conn.execute(
                "UPDATE cycles SET status=? WHERE cycle_number=?",
                (status, cycle_number),
            )
            conn.commit()
        finally:
            conn.close()

    def force_new_cycle(self):
        conn = self._get_connection()
        try:
            conn.execute(
                "UPDATE cycles SET status='completed' WHERE status IN ('pending', 'registration', 'published')"
            )
            conn.commit()
        finally:
            conn.close()
        return self.increment_cycle_number()

    def increment_cycle_number(self) -> int:
        conn = self._get_connection()
        try:
            cursor = conn.execute("SELECT MAX(cycle_number) FROM cycles")
            row = cursor.fetchone()
            max_num = row[0] or 0
            new_num = max_num + 1
            conn.execute(
                "INSERT INTO cycles (cycle_number, status) VALUES (?, 'pending')",
                (new_num,),
            )
            conn.commit()
            return new_num
        finally:
            conn.close()

    # ---- PARTICIPANTS ----

    def add_participant(self, cycle_number: int, telegram_user_id: int, username: str | None = None):
        import threading
        conn = self._get_connection()
        try:
            cursor = conn.execute("SELECT id FROM cycles WHERE cycle_number=?", (cycle_number,))
            row = cursor.fetchone()
            if row is None:
                print(f"[DB] Cycle #{cycle_number} not found")
                return False

            cycle_id = row[0]
            success = False
            try:
                conn.execute(
                    """INSERT INTO cycle_participants (cycle_id, telegram_user_id, username)
                       VALUES (?, ?, ?)""",
                    (cycle_id, telegram_user_id, username),
                )
                conn.commit()
                success = True
            except sqlite3.IntegrityError:
                print(f"[DB] Duplicate participant {telegram_user_id} for cycle #{cycle_number}")
                success = False
            except sqlite3.OperationalError as e:
                if "database is locked" in str(e).lower():
                    print(f"[DB] Database locked for cycle #{cycle_number}, retrying...")
                    conn.rollback()
                    import time
                    time.sleep(0.1)
                    conn2 = self._get_connection()
                    try:
                        conn2.execute(
                            """INSERT INTO cycle_participants (cycle_id, telegram_user_id, username)
                               VALUES (?, ?, ?)""",
                            (cycle_id, telegram_user_id, username),
                        )
                        conn2.commit()
                        success = True
                    except sqlite3.IntegrityError:
                        success = False
                    finally:
                        conn2.close()
                else:
                    raise
            finally:
                conn.close()
            return success
        except Exception as e:
            print(f"[DB] Unexpected error adding participant: {e}")
            return False

    def remove_participant(self, cycle_number: int, telegram_user_id: int) -> bool:
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                """DELETE FROM cycle_participants
                   WHERE cycle_id IN (SELECT id FROM cycles WHERE cycle_number=?)
                   AND telegram_user_id=?""",
                (cycle_number, telegram_user_id),
            )
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()

    def get_participants(self, cycle_number: int) -> list[dict]:
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                """SELECT cp.telegram_user_id, cp.username, cp.joined_at
                   FROM cycle_participants cp
                   JOIN cycles c ON cp.cycle_id = c.id
                   WHERE c.cycle_number=?
                   ORDER BY cp.joined_at ASC""",
                (cycle_number,),
            )
            rows = cursor.fetchall()
        finally:
            conn.close()
        return [
            {"telegram_user_id": row[0], "username": row[1] or "", "joined_at": row[2]}
            for row in rows
        ]

    def is_participant(self, cycle_number: int, telegram_user_id: int) -> bool:
        participants = self.get_participants(cycle_number)
        return any(p["telegram_user_id"] == telegram_user_id for p in participants)

    # ---- PAIR HISTORY ----

    def add_pair(self, cycle_number: int, user_a_id: int, user_b_id: int):
        conn = self._get_connection()
        try:
            conn.execute(
                """INSERT INTO pair_history (cycle_id, user_a_id, user_b_id)
                   VALUES ((SELECT id FROM cycles WHERE cycle_number=?), ?, ?)""",
                (cycle_number, min(user_a_id, user_b_id), max(user_a_id, user_b_id)),
            )
            conn.commit()
        finally:
            conn.close()

    def get_existing_pairs_last_year(self) -> list[tuple[int, int]]:
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                """SELECT MIN(user_a_id, user_b_id), MAX(user_a_id, user_b_id)
                   FROM pair_history
                   WHERE created_at >= datetime('now', '-1 year')
                   GROUP BY MIN(user_a_id, user_b_id), MAX(user_a_id, user_b_id)"""
            )
            return cursor.fetchall()
        finally:
            conn.close()

    def cleanup_old_pairs(self):
        conn = self._get_connection()
        try:
            conn.execute("DELETE FROM pair_history WHERE created_at < datetime('now', '-1 year')")
            conn.commit()
        finally:
            conn.close()

    def cleanup_inactive_users(self):
        conn = self._get_connection()
        try:
            conn.execute("""
                DELETE FROM cycle_participants
                WHERE telegram_user_id NOT IN (
                    SELECT DISTINCT telegram_user_id FROM cycle_participants
                    INNER JOIN cycles ON cycle_participants.cycle_id = cycles.id
                    WHERE cycles.started_at >= datetime('now', '-1 year')
                )
                AND telegram_user_id NOT IN (
                    SELECT DISTINCT user_a_id FROM pair_history WHERE created_at >= datetime('now', '-1 year')
                    UNION
                    SELECT DISTINCT user_b_id FROM pair_history WHERE created_at >= datetime('now', '-1 year')
                )
            """)
            conn.commit()
        finally:
            conn.close()

    # ---- USER HISTORY ----

    def get_user_participation_history(self, telegram_user_id: int) -> list[dict]:
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                """SELECT c.cycle_number, c.started_at, c.status
                   FROM cycle_participants cp
                   JOIN cycles c ON cp.cycle_id = c.id
                   WHERE cp.telegram_user_id=?
                   ORDER BY c.cycle_number DESC""",
                (telegram_user_id,),
            )
            rows = cursor.fetchall()
        finally:
            conn.close()
        return [
            {"cycle_number": row[0], "started_at": row[1], "status": row[2]}
            for row in rows
        ]

    def get_user_pair_history(self, telegram_user_id: int) -> list[dict]:
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                """SELECT ph.cycle_id, c.started_at, u_partner.username AS partner_username
                   FROM pair_history ph
                   JOIN cycles c ON ph.cycle_id = c.id
                   JOIN cycle_participants u_main ON
                       CASE WHEN ph.user_a_id = ? THEN ph.user_b_id ELSE ph.user_a_id END = u_main.telegram_user_id
                   JOIN cycle_participants u_partner ON
                       CASE WHEN ph.user_a_id = ? THEN ph.user_b_id ELSE ph.user_a_id END = u_partner.telegram_user_id
                   WHERE ph.user_a_id = ? OR ph.user_b_id = ?
                   ORDER BY c.started_at DESC""",
                (telegram_user_id, telegram_user_id, telegram_user_id, telegram_user_id),
            )
            rows = cursor.fetchall()
        finally:
            conn.close()
        return [
            {"cycle_id": row[0], "started_at": row[1], "partner_username": row[2]}
            for row in rows
        ]
