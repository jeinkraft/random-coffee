from apscheduler.schedulers.asyncio import AsyncIOScheduler
from datetime import datetime, timedelta


class CycleScheduler:
    def __init__(self):
        self.scheduler = None

    async def load_schedule(self):
        from storage import Database
        db = Database()
        return await db.get_schedule()

    async def _get_or_create_cycle(self):
        from storage import Database
        db = Database()
        active = await db.get_active_cycle()
        if active:
            return active
        try:
            new_num = await db.increment_cycle_number()
            return {"cycle_number": new_num}
        except Exception:
            return None

    async def send_start_message(self, cycle_number: int):
        from bot import CHAT_ID, bot
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        from storage import Database

        db = Database()
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Участвую!", callback_data=f"join_{cycle_number}")]
        ])
        text = f"🎲 *Random Coffee #{cycle_number}* — новый цикл!\n\nХочешь участвовать? Жми кнопку 👇\n<i>Нажимая кнопку, вы соглашаетесь на публикацию вашего @username в чате</i>"
        try:
            msg = await bot.send_message(chat_id=CHAT_ID, text=text, parse_mode="Markdown", reply_markup=kb)
        except Exception as e:
            print(f"Error sending start message: {e}")

        await db.set_cycle_status(cycle_number, "registration")

    async def execute_pairing(self, cycle_number: int):
        from bot import CHAT_ID, bot
        from storage import Database
        import random

        db = Database()
        participants = await db.get_participants(cycle_number)

        if len(participants) < 2:
            if participants:
                username = participants[0]["username"] or ""
                user_tag = username if username.startswith("@") else f"@{username}"
                await bot.send_message(
                    chat_id=CHAT_ID,
                    text=f"{user_tag} остался без пары. Напишите ему, если хотите поучаствовать в активности, но не успели сообщить об этом боту."
                )
            else:
                await bot.send_message(
                    chat_id=CHAT_ID,
                    text="К сожалению, никто не зарегистрировался в этом цикле 🥲 Попробуйте позже!"
                )
            await db.set_cycle_status(cycle_number, "completed")
            return

        existing_pairs = await db.get_existing_pairs_last_year()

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

        # If no valid pairs found due to restrictions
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
            await db.add_pair(cycle_number, a[0], b[0])

        if solo:
            name_solo = f"@{solo[1]}" if solo[1] else f"User {solo[0]}"
            lines.append("")
            lines.append(f"{name_solo} остался без пары. Напишите ему, если хотите поучаствовать в активности, но не успели сообщить об этом боту.")

        message_text = "\n".join(lines)

        try:
            await bot.send_message(chat_id=CHAT_ID, text=message_text, parse_mode="Markdown")
        except Exception as e:
            print(f"Error publishing pairs: {e}")

        await db.set_cycle_status(cycle_number, "published")
        await db.cleanup_old_pairs()
        await db.cleanup_inactive_users()

    def _next_occurrence(self, time_str: str, day_name: str, from_dt: datetime) -> datetime:
        day_map = {
            "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
            "friday": 4, "saturday": 5, "sunday": 6,
            "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
        }
        target_day = day_map.get(day_name.lower(), 0)
        hour, minute = map(int, time_str.split(":"))

        date = from_dt
        for _ in range(8):
            if date.weekday() == target_day:
                result = datetime(date.year, date.month, date.day, hour, minute)
                if result >= from_dt:
                    return result
            date += timedelta(days=1)
        return datetime(from_dt.year, 1, 7, hour, minute)

    async def start(self):
        sched_cfg = await self.load_schedule()
        if not sched_cfg:
            print("No schedule found in DB. Waiting for admin to configure...")
            return

        cycle = await self._get_or_create_cycle()
        if not cycle:
            print("Could not create/load cycle.")
            return

        now = datetime.now()
        reg_days = sched_cfg["registration_duration_days"]

        join_parts = sched_cfg["join_start"].split()
        join_time_str, join_day = join_parts[0], join_parts[1]

        pairs_parts = sched_cfg["pairs_time"].split()
        pairs_time_str, pairs_day = pairs_parts[0], pairs_parts[1]

        join_deadline = self._next_occurrence(join_time_str, join_day, now)
        pairs_deadline = self._next_occurrence(pairs_time_str, pairs_day, join_deadline)

        cycle_number = cycle["cycle_number"]

        self.scheduler = AsyncIOScheduler()

        self.scheduler.add_job(
            func=self.send_start_message,
            trigger="cron",
            id=f"start_{cycle_number}",
            args=[cycle_number],
            hour=join_deadline.hour,
            minute=join_deadline.minute,
        )

        self.scheduler.add_job(
            func=self.execute_pairing,
            trigger="cron",
            id=f"pairing_{cycle_number}",
            args=[cycle_number],
            hour=pairs_deadline.hour,
            minute=pairs_deadline.minute,
        )

        self.scheduler.start()
        print(f"Scheduled for cycle #{cycle_number}:")
        print(f"  Start: {join_deadline} ({join_deadline.hour}:{join_deadline.minute:02d})")
        print(f"  Pairing: {pairs_deadline} ({pairs_deadline.hour}:{pairs_deadline.minute:02d})")

    def shutdown(self):
        if self.scheduler:
            self.scheduler.shutdown(wait=False)
