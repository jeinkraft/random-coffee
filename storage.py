import aiosqlite
import os


DB_PATH = os.environ.get("DB_PATH", "bot_data/bot.db")


class Database:
    def __init__(self):
        self._db_path = DB_PATH

    async def initialize(self):
        db_dir = os.path.dirname(self._db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir, exist_ok=True)

        conn = await aiosqlite.connect(self._db_path)
        try:
            await conn.executescript("""
                CREATE TABLE IF NOT EXISTS schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    join_start TEXT NOT NULL,
                    pairs_time TEXT NOT NULL,
                    registration_duration_days INTEGER DEFAULT 4,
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
                    telegram_user_id BIGINT UNIQUE NOT NULL,
                    username TEXT,
                    joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (cycle_id) REFERENCES cycles(id) ON DELETE CASCADE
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
            await conn.commit()
        finally:
            await conn.close()

    # ---- SCHEDULES ----

    async def get_schedule(self) -> dict | None:
        conn = await aiosqlite.connect(self._db_path)
        try:
            async with conn.execute(
                "SELECT join_start, pairs_time, registration_duration_days FROM schedules LIMIT 1"
            ) as cursor:
                row = await cursor.fetchone()
        finally:
            await conn.close()

        if row is None:
            return None
        return {
            "join_start": row[0],
            "pairs_time": row[1],
            "registration_duration_days": row[2],
        }

    async def set_schedule(
        self,
        join_start: str,
        pairs_time: str,
        registration_duration_days: int = 4,
    ):
        conn = await aiosqlite.connect(self._db_path)
        try:
            await conn.execute(
                """INSERT INTO schedules (join_start, pairs_time, registration_duration_days)
                   VALUES (?, ?, ?)""",
                (join_start, pairs_time, registration_duration_days),
            )
            await conn.commit()
        finally:
            await conn.close()

    async def update_schedule(
        self,
        join_start: str,
        pairs_time: str,
        registration_duration_days: int,
    ):
        conn = await aiosqlite.connect(self._db_path)
        try:
            await conn.execute(
                """UPDATE schedules SET join_start=?, pairs_time=?,
                   registration_duration_days=? WHERE id=1""",
                (join_start, pairs_time, registration_duration_days),
            )
            await conn.commit()
        finally:
            await conn.close()

    # ---- CYCLES ----

    async def create_cycle(
        self,
        cycle_number: int,
        join_deadline: str,
        pairs_deadline: str,
    ):
        conn = await aiosqlite.connect(self._db_path)
        try:
            await conn.execute(
                """INSERT INTO cycles (cycle_number, status, join_deadline, pairs_deadline)
                   VALUES (?, 'registration', ?, ?)""",
                (cycle_number, join_deadline, pairs_deadline),
            )
            await conn.commit()
        finally:
            await conn.close()

    async def get_active_cycle(self) -> dict | None:
        conn = await aiosqlite.connect(self._db_path)
        try:
            async with conn.execute(
                "SELECT * FROM cycles WHERE status != 'completed' ORDER BY cycle_number DESC LIMIT 1"
            ) as cursor:
                row = await cursor.fetchone()
        finally:
            await conn.close()
        if row is None:
            return None
        keys = ["id", "cycle_number", "started_at", "status", "join_deadline", "pairs_deadline"]
        return dict(zip(keys, row))

    async def set_cycle_status(self, cycle_number: int, status: str):
        conn = await aiosqlite.connect(self._db_path)
        try:
            await conn.execute(
                "UPDATE cycles SET status=? WHERE cycle_number=?",
                (status, cycle_number),
            )
            await conn.commit()
        finally:
            await conn.close()

    async def increment_cycle_number(self) -> int:
        conn = await aiosqlite.connect(self._db_path)
        try:
            async with conn.execute(
                "SELECT MAX(cycle_number) FROM cycles"
            ) as cursor:
                row = await cursor.fetchone()
                max_num = row[0] or 0
                new_num = max_num + 1
            await conn.execute(
                "INSERT INTO cycles (cycle_number, status) VALUES (?, 'pending')",
                (new_num,),
            )
            await conn.commit()
            return new_num
        finally:
            await conn.close()

    # ---- PARTICIPANTS ----

    async def add_participant(self, cycle_number: int, telegram_user_id: int, username: str | None = None):
        conn = await aiosqlite.connect(self._db_path)
        try:
            async with conn.execute("SELECT id FROM cycles WHERE cycle_number=?", (cycle_number,)) as cursor:
                row = await cursor.fetchone()
                if row is None:
                    return False
                cycle_id = row[0]

            try:
                await conn.execute(
                    """INSERT INTO cycle_participants (cycle_id, telegram_user_id, username)
                       VALUES (?, ?, ?)""",
                    (cycle_id, telegram_user_id, username),
                )
                await conn.commit()
                return True
            except aiosqlite.IntegrityError:
                return False
        finally:
            await conn.close()

    async def remove_participant(self, cycle_number: int, telegram_user_id: int) -> bool:
        conn = await aiosqlite.connect(self._db_path)
        try:
            async with conn.execute("SELECT id FROM cycles WHERE cycle_number=?", (cycle_number,)) as cursor:
                row = await cursor.fetchone()
                if row is None:
                    return False
                cycle_id = row[0]

            cursor = await conn.execute(
                """DELETE FROM cycle_participants WHERE cycle_id=? AND telegram_user_id=?""",
                (cycle_id, telegram_user_id),
            )
            await conn.commit()
            return cursor.rowcount > 0
        finally:
            await conn.close()

    async def get_participants(self, cycle_number: int) -> list[dict]:
        conn = await aiosqlite.connect(self._db_path)
        try:
            async with conn.execute(
                """SELECT cp.telegram_user_id, cp.username, cp.joined_at
                   FROM cycle_participants cp
                   JOIN cycles c ON cp.cycle_id = c.id
                   WHERE c.cycle_number=?
                   ORDER BY cp.joined_at ASC""",
                (cycle_number,),
            ) as cursor:
                rows = await cursor.fetchall()
        finally:
            await conn.close()
        return [
            {"telegram_user_id": row[0], "username": row[1] or "", "joined_at": row[2]}
            for row in rows
        ]

    async def is_participant(self, cycle_number: int, telegram_user_id: int) -> bool:
        participants = await self.get_participants(cycle_number)
        return any(p["telegram_user_id"] == telegram_user_id for p in participants)

    # ---- PAIR HISTORY ----

    async def add_pair(self, cycle_number: int, user_a_id: int, user_b_id: int):
        conn = await aiosqlite.connect(self._db_path)
        try:
            await conn.execute(
                """INSERT INTO pair_history (cycle_id, user_a_id, user_b_id)
                   VALUES ((SELECT id FROM cycles WHERE cycle_number=?), ?, ?)""",
                (cycle_number, min(user_a_id, user_b_id), max(user_a_id, user_b_id)),
            )
            await conn.commit()
        finally:
            await conn.close()

    async def get_existing_pairs_last_year(self) -> list[tuple[int, int]]:
        conn = await aiosqlite.connect(self._db_path)
        try:
            async with conn.execute(
                """SELECT MIN(user_a_id, user_b_id), MAX(user_a_id, user_b_id)
                   FROM pair_history
                   WHERE created_at >= datetime('now', '-1 year')
                   GROUP BY MIN(user_a_id, user_b_id), MAX(user_a_id, user_b_id)"""
            ) as cursor:
                return await cursor.fetchall()
        finally:
            await conn.close()

    async def cleanup_old_pairs(self):
        conn = await aiosqlite.connect(self._db_path)
        try:
            await conn.execute("DELETE FROM pair_history WHERE created_at < datetime('now', '-1 year')")
            await conn.commit()
        finally:
            await conn.close()

    async def cleanup_inactive_users(self):
        conn = await aiosqlite.connect(self._db_path)
        try:
            await conn.execute("""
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
            await conn.commit()
        finally:
            await conn.close()

    # ---- USER HISTORY ----

    async def get_user_participation_history(self, telegram_user_id: int) -> list[dict]:
        conn = await aiosqlite.connect(self._db_path)
        try:
            async with conn.execute(
                """SELECT c.cycle_number, c.started_at, c.status
                   FROM cycle_participants cp
                   JOIN cycles c ON cp.cycle_id = c.id
                   WHERE cp.telegram_user_id=?
                   ORDER BY c.cycle_number DESC""",
                (telegram_user_id,),
            ) as cursor:
                rows = await cursor.fetchall()
        finally:
            await conn.close()
        return [
            {"cycle_number": row[0], "started_at": row[1], "status": row[2]}
            for row in rows
        ]

    async def get_user_pair_history(self, telegram_user_id: int) -> list[dict]:
        conn = await aiosqlite.connect(self._db_path)
        try:
            async with conn.execute(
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
            ) as cursor:
                rows = await cursor.fetchall()
        finally:
            await conn.close()
        return [
            {"cycle_id": row[0], "started_at": row[1], "partner_username": row[2]}
            for row in rows
        ]
