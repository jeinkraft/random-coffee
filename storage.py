import sqlite3
import os
import json
from datetime import datetime, timedelta


DB_PATH = os.environ.get("DB_PATH", "bot_data/bot.db")


def _parse_dt_storage(s: str) -> datetime:
    """Parse a stored schedule datetime (DD.MM.YYYY HH:mm or legacy YYYY-MM-DD)."""
    s = (s or "").strip()
    for fmt in ("%d.%m.%Y %H:%M", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(f"Unsupported datetime format: {s!r}")


class Database:
    def __init__(self, db_path=None):
        # Read DB_PATH at call time so tests (and runtime that sets the env
        # after import) are honoured by the no-arg Database() used across the
        # scheduler. Falls back to the module default.
        self._db_path = db_path or os.environ.get("DB_PATH", DB_PATH)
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

                CREATE TABLE IF NOT EXISTS schedule_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_number INTEGER UNIQUE NOT NULL,
                    join_start TEXT NOT NULL,
                    pairs_time TEXT NOT NULL,
                    repeat_interval_days INTEGER DEFAULT 7,
                    series_id INTEGER,
                    series_enabled INTEGER DEFAULT 1,
                    status TEXT DEFAULT 'upcoming'
                        CHECK (status IN ('upcoming', 'active', 'published', 'completed'))
                );

                CREATE TABLE IF NOT EXISTS cycles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_number INTEGER UNIQUE NOT NULL,
                    started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    status TEXT DEFAULT 'pending'
                        CHECK (status IN ('pending', 'registration', 'pairing', 'published', 'completed')),
                    start_message_id INTEGER,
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

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );

                CREATE TABLE IF NOT EXISTS pending_publish (
                    cycle_number INTEGER PRIMARY KEY,
                    chunks_json TEXT NOT NULL,
                    pairs_json TEXT NOT NULL,
                    next_chunk INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'pairs'
                );
            """)

            # Add series columns to pre-existing schedule_entries tables.
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(schedule_entries)").fetchall()}
                if "series_id" not in cols:
                    conn.execute("ALTER TABLE schedule_entries ADD COLUMN series_id INTEGER")
                if "series_enabled" not in cols:
                    conn.execute("ALTER TABLE schedule_entries ADD COLUMN series_enabled INTEGER DEFAULT 1")
            except Exception:
                pass

            # Add kind column to pre-existing pending_publish tables.
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(pending_publish)").fetchall()}
                if cols and "kind" not in cols:
                    conn.execute("ALTER TABLE pending_publish ADD COLUMN kind TEXT NOT NULL DEFAULT 'pairs'")
            except Exception:
                pass

            # Migrate old single-row schedule → first entry in schedule_entries.
            # Run once: without a guard, every initialize() (and the restart
            # path's load_old_schedule) re-inserted a fresh copy of the legacy
            # schedule, multiplying cycles in old DBs.
            migrated = conn.execute(
                "SELECT value FROM settings WHERE key='migrated_v1'"
            ).fetchone()
            if not migrated:
                try:
                    cur1 = conn.execute(
                        "SELECT join_start, pairs_time, repeat_interval_days FROM schedules LIMIT 1"
                    )
                    row = cur1.fetchone()
                    if row:
                        max_cnr = conn.execute("SELECT MAX(cycle_number) FROM schedule_entries").fetchone()[0] or 0
                        new_num = max_cnr + 1
                        conn.execute(
                            """INSERT INTO schedule_entries (cycle_number, join_start, pairs_time, repeat_interval_days, status)
                               VALUES (?, ?, ?, ?, 'upcoming')""",
                            (new_num, row[0], row[1], row[2] or 7),
                        )
                        print(f"[DB] Migrated old schedule to entries#{new_num}")
                        # Drop the legacy row so restart's load_old_schedule
                        # cannot resurrect it as a duplicate entry.
                        conn.execute("DELETE FROM schedules")
                    conn.execute(
                        "INSERT INTO settings (key, value) VALUES ('migrated_v1', '1')"
                    )
                except Exception:
                    pass

            conn.commit()
        finally:
            conn.close()

    # ---- SCHEDULE ENTRIES (multi-cycle support) ----

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        conn = self._get_connection()
        try:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        finally:
            conn.close()
        return row[0] if row else default

    def set_setting(self, key: str, value: str):
        conn = self._get_connection()
        try:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            conn.commit()
        finally:
            conn.close()

    def add_schedule_entry(self, cycle_number: int, join_start: str, pairs_time: str, repeat_interval_days: int = 7, series_id: int | None = None, series_enabled: int = 1) -> bool:
        """Add a new schedule entry (next cycle).

        A repeating cycle sets series_id (its own cycle_number) and
        repeat_interval_days>0; a single cycle has repeat_interval_days=0 and no
        series_id. A cycle belongs to a series (and is auto-extended on publish)
        only while series_enabled is 1.
        """
        conn = self._get_connection()
        try:
            if series_id is None and repeat_interval_days and repeat_interval_days > 0:
                # A repeating cycle is the root of its own series.
                series_id = cycle_number
            conn.execute(
                """INSERT INTO schedule_entries (cycle_number, join_start, pairs_time, repeat_interval_days, series_id, series_enabled, status)
                   VALUES (?, ?, ?, ?, ?, ?, 'upcoming')""",
                (cycle_number, join_start, pairs_time, repeat_interval_days, series_id, series_enabled),
            )
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            print(f"[DB] Schedule entry #{cycle_number} already exists")
            return False

    def update_schedule_entry(self, cycle_number: int, join_start: str | None = None, pairs_time: str | None = None, repeat_interval_days: int | None = None) -> bool:
        """Update an existing schedule entry by cycle_number."""
        conn = self._get_connection()
        try:
            sets = []
            vals = []
            if join_start is not None:
                sets.append("join_start=?")
                vals.append(join_start)
            if pairs_time is not None:
                sets.append("pairs_time=?")
                vals.append(pairs_time)
            if repeat_interval_days is not None:
                sets.append("repeat_interval_days=?")
                vals.append(repeat_interval_days)
            if not sets:
                return False
            sql = f"UPDATE schedule_entries SET {','.join(sets)} WHERE cycle_number=?"
            vals.append(cycle_number)
            cur = conn.execute(sql, vals)
            changed = cur.rowcount > 0
            conn.commit()
            return changed
        except Exception:
            return False

    def remove_schedule_entry(self, cycle_number: int) -> bool:
        """Remove a scheduled entry by cycle_number."""
        conn = self._get_connection()
        try:
            cur = conn.execute("DELETE FROM schedule_entries WHERE cycle_number=?", (cycle_number,))
            conn.commit()
            return cur.rowcount > 0
        except Exception:
            return False

    def get_all_entries(self) -> list[dict]:
        """Return all schedule entries sorted by cycle_number."""
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT cycle_number, join_start, pairs_time, repeat_interval_days, status FROM schedule_entries ORDER BY cycle_number"
            )
            rows = cursor.fetchall()
            return [
                {"cycle_number": r[0], "join_start": r[1], "pairs_time": r[2],
                 "repeat_interval_days": r[3], "status": r[4]}
                for r in rows
            ]
        finally:
            conn.close()

    def get_upcoming_entries(self) -> list[dict]:
        """Return upcoming entries that haven't been completed/published yet."""
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT cycle_number, join_start, pairs_time, repeat_interval_days, status FROM schedule_entries WHERE status='upcoming' ORDER BY cycle_number"
            )
            rows = cursor.fetchall()
            return [
                {"cycle_number": r[0], "join_start": r[1], "pairs_time": r[2],
                 "repeat_interval_days": r[3], "status": r[4]}
                for r in rows
            ]
        finally:
            conn.close()

    def get_incomplete_entries(self) -> list[dict]:
        """Return entries that still need scheduler jobs: both upcoming cycles
        and cycles whose registration is already open (status='active'). Used on
        restart so an in-progress cycle is not silently dropped."""
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT cycle_number, join_start, pairs_time, repeat_interval_days, status FROM schedule_entries WHERE status IN ('upcoming', 'active') ORDER BY cycle_number"
            )
            rows = cursor.fetchall()
            return [
                {"cycle_number": r[0], "join_start": r[1], "pairs_time": r[2],
                 "repeat_interval_days": r[3], "status": r[4]}
                for r in rows
            ]
        finally:
            conn.close()

    def get_future_entries(self) -> list[dict]:
        """Upcoming + active entries only (what /list-schedule should show)."""
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT cycle_number, join_start, pairs_time, repeat_interval_days, series_id, series_enabled, status "
                "FROM schedule_entries WHERE status IN ('upcoming','active') ORDER BY cycle_number"
            )
            rows = cursor.fetchall()
            return [
                {"cycle_number": r[0], "join_start": r[1], "pairs_time": r[2],
                 "repeat_interval_days": r[3], "series_id": r[4], "series_enabled": r[5], "status": r[6]}
                for r in rows
            ]
        finally:
            conn.close()

    def get_completed_entries(self) -> list[dict]:
        """Published + completed entries (what /completed should show)."""
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT cycle_number, join_start, pairs_time, repeat_interval_days, series_id, series_enabled, status "
                "FROM schedule_entries WHERE status IN ('published','completed') ORDER BY cycle_number DESC"
            )
            rows = cursor.fetchall()
            return [
                {"cycle_number": r[0], "join_start": r[1], "pairs_time": r[2],
                 "repeat_interval_days": r[3], "series_id": r[4], "series_enabled": r[5], "status": r[6]}
                for r in rows
            ]
        finally:
            conn.close()

    def get_entry(self, cycle_number: int) -> dict | None:
        conn = self._get_connection()
        try:
            r = conn.execute(
                "SELECT cycle_number, join_start, pairs_time, repeat_interval_days, series_id, series_enabled, status "
                "FROM schedule_entries WHERE cycle_number=?", (cycle_number,)
            ).fetchone()
        finally:
            conn.close()
        if not r:
            return None
        return {"cycle_number": r[0], "join_start": r[1], "pairs_time": r[2],
                "repeat_interval_days": r[3], "series_id": r[4], "series_enabled": r[5], "status": r[6]}

    def get_series_entries(self, series_id: int) -> list[dict]:
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT cycle_number, join_start, pairs_time, repeat_interval_days, series_id, series_enabled, status "
                "FROM schedule_entries WHERE series_id=? ORDER BY cycle_number", (series_id,)
            )
            rows = cursor.fetchall()
        finally:
            conn.close()
        return [
            {"cycle_number": r[0], "join_start": r[1], "pairs_time": r[2],
             "repeat_interval_days": r[3], "series_id": r[4], "series_enabled": r[5], "status": r[6]}
            for r in rows
        ]

    def disable_series(self, series_id: int) -> int:
        """Stop a repeating series: turn off auto-extend for the whole series so
        the next publish will not roll a further cycle. Does NOT delete history,
        pair_history or participants. Returns the number of entries updated."""
        conn = self._get_connection()
        try:
            cur = conn.execute(
                "UPDATE schedule_entries SET series_enabled=0 WHERE series_id=?",
                (series_id,),
            )
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()

    def has_time_overlap(self, join_dt, pairs_dt, exclude_cycle_number: int | None = None) -> dict | None:
        """Return the entry whose [join_start, pairs_time] window overlaps the
        given window, or None. Only upcoming/active entries can block; a cycle
        that already published/completed does not overlap (and its history is
        untouched)."""
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT cycle_number, join_start, pairs_time, status "
                "FROM schedule_entries WHERE status IN ('upcoming','active')"
            )
            rows = cursor.fetchall()
        finally:
            conn.close()
        for r in rows:
            if exclude_cycle_number is not None and r[0] == exclude_cycle_number:
                continue
            try:
                o_join = _parse_dt_storage(r[1])
                o_pairs = _parse_dt_storage(r[2])
            except ValueError:
                continue
            if join_dt < o_pairs and pairs_dt > o_join:
                return {"cycle_number": r[0], "join_start": r[1], "pairs_time": r[2], "status": r[3]}
        return None

    def set_entry_status(self, cycle_number: int, status: str):
        """Change entry status (upcoming → active → published/completed)."""
        conn = self._get_connection()
        try:
            conn.execute(
                "UPDATE schedule_entries SET status=? WHERE cycle_number=?",
                (status, cycle_number),
            )
            conn.commit()
        finally:
            conn.close()

    def next_cycle_number(self) -> int:
        """Get the next free cycle number (incremented from max existing)."""
        conn = self._get_connection()
        try:
            cur = conn.execute("SELECT MAX(cycle_number) FROM schedule_entries")
            row = cur.fetchone()
            max_num = row[0] or 0
            return max_num + 1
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

    def set_start_message_id(self, cycle_number: int, message_id: int | None):
        conn = self._get_connection()
        try:
            conn.execute(
                "UPDATE cycles SET start_message_id=? WHERE cycle_number=?",
                (message_id, cycle_number),
            )
            conn.commit()
        finally:
            conn.close()

    def get_cycle_with_message_id(self, cycle_number: int) -> dict | None:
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

    def get_orphaned_start_messages(self) -> list[dict]:
        """Cycles already completed/published but still holding a
        start_message_id — their poll was left in the chat (e.g. the <2
        participants early-return before the fix). Used to sweep at startup."""
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT cycle_number, start_message_id FROM cycles "
                "WHERE start_message_id IS NOT NULL AND status IN ('completed','published') "
                "ORDER BY cycle_number DESC"
            )
            rows = cursor.fetchall()
        finally:
            conn.close()
        return [{"cycle_number": r[0], "start_message_id": r[1]} for r in rows]

    def get_open_start_messages(self, exclude_cycle_number: int) -> list[dict]:
        """Возвращает незавершённые циклы с опубликованным сообщением-опросом
        (start_message_id), кроме исключаемого цикла. Нужен, чтобы перед стартом
        нового цикла удалить висящие опросы с кнопкой «Участвую»."""
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT cycle_number, start_message_id FROM cycles "
                "WHERE start_message_id IS NOT NULL AND cycle_number != ? AND status != 'completed' "
                "ORDER BY cycle_number DESC",
                (exclude_cycle_number,),
            )
            rows = cursor.fetchall()
        finally:
            conn.close()
        return [{"cycle_number": r[0], "start_message_id": r[1]} for r in rows]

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
            return [(int(row[0]), int(row[1])) for row in cursor.fetchall()]
        finally:
            conn.close()

    def cleanup_old_pairs(self):
        conn = self._get_connection()
        try:
            conn.execute("DELETE FROM pair_history WHERE created_at < datetime('now', '-1 year')")
            conn.commit()
        finally:
            conn.close()

    # ---- PENDING PAIRS PUBLISH (survives restarts / long network outages) ----
    # A pairing whose summary could not be published (network down) is stored
    # here with per-chunk progress, so the bot resumes the exact same publish
    # once connectivity returns — even across process restarts.

    def save_pending_publish(self, cycle_number: int, chunks: list[str], pairs: list,
                            next_chunk: int = 0, attempts: int = 0, next_retry_in: int = 0,
                            kind: str = "pairs"):
        conn = self._get_connection()
        try:
            now = datetime.utcnow()
            conn.execute(
                """INSERT INTO pending_publish
                       (cycle_number, chunks_json, pairs_json, next_chunk, attempts, next_retry_at, created_at, kind)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(cycle_number) DO UPDATE SET
                       chunks_json=excluded.chunks_json,
                       pairs_json=excluded.pairs_json,
                       next_chunk=excluded.next_chunk,
                       attempts=excluded.attempts,
                       next_retry_at=excluded.next_retry_at,
                       kind=excluded.kind""",
                (cycle_number, json.dumps(chunks), json.dumps(pairs), next_chunk, attempts,
                 (now + timedelta(seconds=next_retry_in)).isoformat(), now.isoformat(), kind),
            )
            conn.commit()
        finally:
            conn.close()

    def get_pending_publish(self, cycle_number: int) -> dict | None:
        conn = self._get_connection()
        try:
            row = conn.execute(
                "SELECT chunks_json, pairs_json, next_chunk, attempts, kind FROM pending_publish WHERE cycle_number=?",
                (cycle_number,),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        return {
            "chunks": json.loads(row[0]), "pairs": json.loads(row[1]),
            "next_chunk": row[2], "attempts": row[3], "kind": row[4],
        }

    def get_due_pending_publishes(self, now: datetime | None = None) -> list[int]:
        """Cycle numbers whose pending pairs publish is due for another attempt."""
        cutoff = (now or datetime.utcnow()).isoformat()
        conn = self._get_connection()
        try:
            rows = conn.execute(
                "SELECT cycle_number FROM pending_publish WHERE next_retry_at <= ? ORDER BY cycle_number",
                (cutoff,),
            ).fetchall()
        finally:
            conn.close()
        return [r[0] for r in rows]

    def delete_pending_publish(self, cycle_number: int):
        conn = self._get_connection()
        try:
            conn.execute("DELETE FROM pending_publish WHERE cycle_number=?", (cycle_number,))
            conn.commit()
        finally:
            conn.close()

    # NOTE: cleanup_inactive_users was removed. It used to delete rows from
    # cycle_participants older than a year, which emptied /my-history.
    # The 12-month window is kept only for the pair ban (cleanup_old_pairs).
    # See QA-REPORT.md M7 and docs/requirements.md FR-4 vs FR-5.

    # ---- USER HISTORY ----

    def get_participant_id_by_username(self, username: str) -> int | None:
        """Resolve a stored @username to its telegram_user_id (for admin lookup).
        Returns the id with the most recent participation if several match."""
        name = (username or "").strip().lstrip("@").lower()
        if not name:
            return None
        conn = self._get_connection()
        try:
            row = conn.execute(
                """SELECT telegram_user_id FROM cycle_participants
                   WHERE lower(username) = ? OR lower(username) = ?
                   ORDER BY joined_at DESC LIMIT 1""",
                (name, f"@{name}"),
            ).fetchone()
        finally:
            conn.close()
        return row[0] if row else None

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
