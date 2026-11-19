from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from datetime import datetime, timedelta


_active_scheduler = None


def get_scheduler():
    return _active_scheduler


class CycleScheduler:
    def __init__(self):
        self.scheduler = None

    async def load_schedule(self):
        from storage import Database
        db = Database()
        return db.get_schedule()

    async def _get_or_create_cycle(self):
        from storage import Database
        db = Database()
        active = db.get_active_cycle()
        if active:
            return active
        try:
            new_num = db.increment_cycle_number()
            return {"cycle_number": new_num}
        except Exception:
            return None

    async def send_start_message(self, cycle_number: int):
        from bot import CHAT_ID, get_bot_instance
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        from storage import Database

        db = Database()
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Участвую!", callback_data=f"join_{cycle_number}")]
        ])
        text = f"🎲 *Random Coffee #{cycle_number}* — новый цикл!\n\nХочешь участвовать? Жми кнопку 👇\n<i>Нажимая кнопку, вы соглашаетесь на публикацию вашего @username в чате</i>"
        try:
            msg = await get_bot_instance().send_message(chat_id=CHAT_ID, text=text, parse_mode="Markdown", reply_markup=kb)
        except Exception as e:
            print(f"[SCHEDULER] Error sending start message: {e}")

        db.set_cycle_status(cycle_number, "registration")

    async def execute_pairing(self, cycle_number: int):
        from bot import CHAT_ID, get_bot_instance
        from storage import Database
        import random

        db = Database()
        participants = db.get_participants(cycle_number)

        if len(participants) < 2:
            if participants:
                username = participants[0]["username"] or ""
                user_tag = username if username.startswith("@") else f"@{username}"
                await get_bot_instance().send_message(
                    chat_id=CHAT_ID,
                    text=f"{user_tag} нет пары. Напишите этому участнику, если хотите поучаствовать."
                )
            else:
                await get_bot_instance().send_message(
                    chat_id=CHAT_ID,
                    text="К сожалению, никто не зарегистрировался в этом цикле 🥲 Попробуйте позже!"
                )
            db.set_cycle_status(cycle_number, "completed")
            return

        existing_pairs = db.get_existing_pairs_last_year()

        user_list = [(p["telegram_user_id"], p["username"]) for p in participants]
        shuffled = list(user_list)
        random.shuffle(shuffled)

        pairs = []
        solo = None
        i = 0
        while i < len(shuffled) - 1:
            a, b = shuffled[i], shuffled[i + 1]
            pair_key = (min(a[0], b[0]), max(a[0], b[0]))
            if pair_key not in existing_pairs:
                pairs.append((a, b))
                i += 2
            else:
                i += 1
        if i < len(shuffled):
            solo = shuffled[i]

        if not pairs and solo is None:
            random.shuffle(user_list)
            for j in range(0, len(user_list) - 1, 2):
                pairs.append((user_list[j], user_list[j + 1]))
                if j + 2 >= len(user_list):
                    solo = user_list[j + 1]

        lines = [f"🎲 *Random Coffee #{cycle_number} — пары готовы!*" , ""]

        for idx, (a, b) in enumerate(pairs):
            name_a = f"@{a[1]}" if a[1] else f"User {a[0]}"
            name_b = f"@{b[1]}" if b[1] else f"User {b[0]}"
            lines.append(f"Пара {idx+1}: {name_a} и {name_b}")
            db.add_pair(cycle_number, a[0], b[0])

        if solo:
            name_solo = f"@{solo[1]}" if solo[1] else f"User {solo[0]}"
            lines.append("")
            lines.append(f"{name_solo} нет пары. Напишите этому участнику, если хотите поучаствовать.")

        message_text = "\n".join(lines)

        try:
            await get_bot_instance().send_message(chat_id=CHAT_ID, text=message_text, parse_mode="Markdown")
        except Exception as e:
            print(f"[SCHEDULER] Error publishing pairs: {e}")

        db.set_cycle_status(cycle_number, "published")
        db.cleanup_old_pairs()
        db.cleanup_inactive_users()

    def _advance_schedule(self, join_dt, pairs_dt, repeat_days, now=None):
        if now is None:
            now = datetime.now()
        if repeat_days <= 0:
            return join_dt, pairs_dt
        while join_dt < now:
            join_dt += timedelta(days=repeat_days)
            pairs_dt += timedelta(days=repeat_days)
        return join_dt, pairs_dt

    async def _find_or_create_cycle(self):
        """Возвращает pending/registration цикл или создаёт следующий."""
        from storage import Database
        db = Database()
        
        # Сначала ищем активный (registration) — обычно это текущий цикл
        existing = db.get_active_cycle()
        if existing:
            return existing['cycle_number']
        
        # Ищем любой pending — возможно был создан при /config schedule без отправки сообщения
        conn = db._get_connection()
        try:
            cur = conn.execute(
                "SELECT cycle_number FROM cycles WHERE status='pending' ORDER BY cycle_number DESC LIMIT 1"
            )
            row = cur.fetchone()
            if row:
                return row[0]
            
            # Нет активных — создаём новый
            cur2 = conn.execute("SELECT MAX(cycle_number) FROM cycles")
            max_num = cur2.fetchone()[0] or 0
            conn.execute(
                "INSERT INTO cycles (cycle_number, status) VALUES (?, 'pending')",
                (max_num + 1,),
            )
            conn.commit()
            print(f"[SCHEDULER] Created new cycle #{max_num + 1}")
            return max_num + 1
        finally:
            conn.close()
    
    async def start(self):
        global _active_scheduler
        _active_scheduler = self
        await self.restart()

    async def restart(self):
        """Перезапуск планировщика с текущим расписанием из БД."""
        old_sched = self.scheduler
        if old_sched and old_sched.running:
            old_sched.shutdown(wait=False)
        
        self.scheduler = AsyncIOScheduler()

        sched_cfg = await self.load_schedule()
        if not sched_cfg:
            print("[SCHEDULER] No schedule found in DB.")
            return

        try:
            join_dt = datetime.strptime(sched_cfg["join_start"], "%Y-%m-%d %H:%M")
            pairs_dt = datetime.strptime(sched_cfg["pairs_time"], "%Y-%m-%d %H:%M")
        except ValueError:
            print("[SCHEDULER] Invalid date format in schedule.")
            return

        repeat_days = sched_cfg.get("repeat_interval_days", 7)
        join_dt, pairs_dt = self._advance_schedule(join_dt, pairs_dt, repeat_days)

        from storage import Database
        db = Database()
        cycle_number = await self._find_or_create_cycle()
        print(f"[SCHEDULER] Using cycle #{cycle_number} for new schedule")

        # Remove any existing jobs before adding new ones (prevents duplicates)
        self.scheduler.remove_all_jobs()

        self.scheduler.add_job(
            func=self.send_start_message,
            trigger=DateTrigger(run_date=join_dt),
            id=f"start_{cycle_number}",
            args=[cycle_number],
        )
        self.scheduler.add_job(
            func=self.execute_pairing,
            trigger=DateTrigger(run_date=pairs_dt),
            id=f"pairing_{cycle_number}",
            args=[cycle_number],
        )
        self.scheduler.start()
        print(f"[SCHEDULER] Scheduled for cycle #{cycle_number}:")
        print(f"  Start: {join_dt}")
        print(f"  Pairing: {pairs_dt}")
        print(f"  Repeat every: {repeat_days} days")
        print(f"  Active jobs: {[j.id for j in self.scheduler.get_jobs()]}")

    def shutdown(self):
        if self.scheduler:
            self.scheduler.shutdown(wait=False)
