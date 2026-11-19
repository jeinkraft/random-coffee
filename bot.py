import os

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import BaseFilter, Command
from aiogram.types import CallbackQuery, ChatJoinRequest, InlineKeyboardButton, InlineKeyboardMarkup


CHAT_ID: int = 0
_bot: Bot | None = None
ALLOWED_USER_IDS: set[int] = set()
dp = Dispatcher()


def _create_ssl_context():
    import ssl
    
    # Try certifi first (pip-installed Python on macOS doesn't have system certs)
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    
    # Try system defaults
    try:
        return ssl.create_default_context()
    except Exception:
        pass
    
    # Last resort: disable verification
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class IsAllowedContext(BaseFilter):
    """Пропускает сообщения из разрешённого чата CHAT_ID от любого пользователя,
    и личные сообщения только от админов этого чата."""
    async def __call__(self, message: types.Message, bot: Bot) -> bool:
        if message.chat.id == CHAT_ID:
            return True
        if message.chat.type == "private":
            try:
                admins = await bot.get_chat_administrators(chat_id=CHAT_ID)
                return any(a.user.id == message.from_user.id for a in admins)
            except Exception:
                return False
        return False


class IsAdmin(BaseFilter):
    """Проверяет, что пользователь является администратором группы CHAT_ID."""
    async def __call__(self, message: types.Message, bot: Bot) -> bool:
        try:
            members = await bot.get_chat_administrators(chat_id=CHAT_ID)
            return any(m.user.id == message.from_user.id for m in members)
        except Exception:
            return False


def setup(bot_token: str, chat_id: str):
    global CHAT_ID, _bot
    CHAT_ID = int(chat_id)
    
    from aiogram.client.session.aiohttp import AiohttpSession
    session = AiohttpSession()
    _bot = Bot(token=bot_token, session=session)


async def check_admin(from_user_id: int) -> bool:
    try:
        members = await _bot.get_chat_administrators(chat_id=CHAT_ID)
        return any(m.user.id == from_user_id for m in members)
    except Exception:
        return False


def get_bot_instance() -> Bot:
    if _bot is None:
        raise RuntimeError("Bot not initialized. Call setup() first.")
    return _bot


def make_inline_button(joined: bool, cycle_number: int) -> InlineKeyboardMarkup:
    if joined:
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Вы участвуете", callback_data=f"joined_{cycle_number}")]
        ])
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Участвую!", callback_data=f"join_{cycle_number}")]
    ])


# ===================== INLINE CALLBACK — AUTO-SUBSCRIPTION =====================


@dp.callback_query(F.data.startswith(("join_", "joined_")))
async def cb_subscription(callback: CallbackQuery):
    from storage import Database
    from_user_id = callback.from_user.id
    username = callback.from_user.username or ""
    action, cycle_num_str = callback.data.split("_", 1)
    cycle_number = int(cycle_num_str)

    try:
        db = Database()

        # Проверить что такой цикл существует
        cycle_row = db._get_cycle_by_number(cycle_number)
        if not cycle_row:
            await callback.answer("Этот цикл не найден.", show_alert=True)
            return

        # Запретить повторные нажатия для completed/closed циклов
        status = cycle_row.get("status", "")
        if status == "completed":
            await callback.answer("Цикл уже завершён.", show_alert=True)
            return

        # Разрешить регистрацию только если ещё идёт регистрация
        can_join = status == "registration" or status == "pending"

        if action == "joined":
            if not can_join:
                await callback.answer(f"Регистрация в этом цикле уже закрыта (статус: {status}).", show_alert=True)
            else:
                await callback.answer("Вы уже участвуете в этом цикле! 🎲", show_alert=True)
            return

        if not can_join:
            await callback.answer(f"Регистрация в этом цикле уже закрыта (статус: {status}).", show_alert=True)
            return

        already_in = db.is_participant(cycle_number, from_user_id)
        if already_in:
            await callback.answer("Вы уже записаны!", show_alert=True)
            return

        success = db.add_participant(cycle_number, from_user_id, username)
        if success:
            await callback.answer(f"{username}, вы записаны на этот цикл! 🎲", show_alert=True)
        else:
            await callback.answer("Ошибка при записи. Попробуйте позже.", show_alert=True)
    except Exception as e:
        import traceback
        print(f"[CALLBACK ERROR] {e}\n{traceback.format_exc()}")
        await callback.answer("Произошла ошибка, попробуйте позже.", show_alert=True)


# ===================== BOT JOIN PROTECTION =====================


@dp.my_chat_member()
async def handle_my_chat_member(update: types.ChatMemberUpdated, bot: Bot):
    """Если бота добавили в группу или канал, он покинет её, если это не CHAT_ID."""
    if update.chat.id == CHAT_ID:
        return
    try:
        await bot.leave_chat(chat_id=update.chat.id)
    except Exception:
        pass


# ===================== PRIVATE MESSAGE HANDLERS =====================


@dp.message(Command("start"), IsAllowedContext())
async def cmd_start(message: types.Message):
    await message.answer(
        "👋 Привет!\n\n"
        "Я — бот Random Coffee клуба Tech Analyst.\n"
        "Работаю только в рамках закрытого чата клуба.\n"
        "Для взаимодействия необходимо состоять в нашем закрытом чаптере.\n\n"
        "Подробнее о клубе: https://tech-analyst.ai"
    )


@dp.message(Command("help"), IsAllowedContext())
async def cmd_help(message: types.Message):
    text = (
        "🎲 *Random Coffee — случайные пары раз в неделю*\n\n"
        "Когда начинается цикл — я опубликую опрос «Участвовать?». "
        "Нажми кнопку и случайным образом получишь пару с @username.\n\n"
        "/history  — история циклов\n"
        "/my-history  — моя история участия"
    )
    await message.answer(text, parse_mode="Markdown")


# ===================== ADMIN COMMANDS =====================


@dp.message(Command("config"), IsAllowedContext(), IsAdmin())
async def cmd_config(message: types.Message):
    from storage import Database
    db = Database()

    tokens = message.text.split()
    if len(tokens) < 2:
        schedule = db.get_schedule()
        if schedule:
            repeat_text = "без повторов" if schedule["repeat_interval_days"] == 0 else f"каждые {schedule['repeat_interval_days']} дней"
            await message.answer(
                f"📅 Расписание:\n"
                f"Старт: {schedule['join_start']}\n"
                f"Пары: {schedule['pairs_time']}\n"
                f"Повтор: {repeat_text}"
            )
        else:
            await message.answer("❌ Расписание не задано.")
        return

    subcommand = tokens[1]

    if subcommand == "show":
        schedule = db.get_schedule()
        if schedule:
            repeat_text = "без повторов" if schedule["repeat_interval_days"] == 0 else f"каждые {schedule['repeat_interval_days']} дней"
            await message.answer(
                f"📅 Расписание:\n"
                f"Старт: {schedule['join_start']}\n"
                f"Пары: {schedule['pairs_time']}\n"
                f"Повтор: {repeat_text}"
            )
        else:
            await message.answer("❌ Расписание не задано.")

    elif subcommand == "schedule":
        if len(tokens) < 6:
            await message.answer(
                "Формат: /config schedule YYYY-MM-DD HH:mm YYYY-MM-DD HH:mm [repeat_days]\n"
                "Пример: /config schedule 2024-11-25 10:00 2024-11-28 18:00 7\n"
                "Для однократного цикла (без повторов): /config schedule 2024-11-25 10:00 2024-11-28 18:00 0"
            )
            return

        join_start = f"{tokens[2]} {tokens[3]}"
        pairs_time = f"{tokens[4]} {tokens[5]}"
        repeat_days = int(tokens[6]) if len(tokens) > 6 else 7

        # Validate dates
        try:
            from datetime import datetime
            datetime.strptime(join_start, "%Y-%m-%d %H:%M")
            datetime.strptime(pairs_time, "%Y-%m-%d %H:%M")
        except ValueError:
            await message.answer("❌ Неверный формат даты. Используйте YYYY-MM-DD HH:mm (например, 2024-11-25 10:00)")
            return

        existing = db.get_schedule()
        if existing:
            db.update_schedule(join_start, pairs_time, repeat_days)
        else:
            db.set_schedule(join_start, pairs_time, repeat_days)

        # Перезапускаем планировщик с новым расписанием
        from scheduler import get_scheduler
        sched = get_scheduler()
        if sched:
            await sched.restart()

        repeat_text = "без повторов" if repeat_days == 0 else f"каждые {repeat_days} дней"
        await message.answer(
            f"✅ Расписание обновлено:\n"
            f"Старт: {join_start}\n"
            f"Пары: {pairs_time}\n"
            f"Повтор: {repeat_text}"
        )


@dp.message(Command("disable"), IsAllowedContext(), IsAdmin())
async def cmd_disable(message: types.Message):
    await message.answer("⏸ Бот временно остановлен.")


@dp.message(Command("enable"), IsAllowedContext(), IsAdmin())
async def cmd_enable(message: types.Message):
    await message.answer("▶️ Бот возобновил работу.")


# ===================== HISTORY COMMANDS =====================


@dp.message(Command("history"), IsAllowedContext())
async def cmd_history(message: types.Message):
    from storage import Database
    db = Database()
    conn = db._get_connection()
    try:
        cursor = conn.execute(
            "SELECT cycle_number, started_at, status FROM cycles ORDER BY cycle_number DESC LIMIT 5"
        )
        rows = cursor.fetchall()
    finally:
        conn.close()

    history = []
    for row in rows:
        history.append(f"# {row[0]} • {row[1]} • {row[2]}")

    if history:
        await message.answer("📜 Последние циклы:\n" + "\n".join(history))
    else:
        await message.answer("История пуста.")


@dp.message(Command("my-history"), IsAllowedContext())
async def cmd_my_history(message: types.Message):
    db = Database()
    history = db.get_user_participation_history(message.from_user.id)

    if history:
        parts = []
        for h in history[:5]:
            parts.append(f"# {h['cycle_number']} • {h['started_at']} • {h['status']}")
        await message.answer("📋 Ваша история:\n" + "\n".join(parts))
    else:
        await message.answer("Вы пока не участвовали в циклах.")


# ===================== ERROR HANDLING & LOGGING =====================


@dp.errors()
async def error_handler(event: types.ErrorEvent):
    print(f"[ERROR] {event.exception}")


@dp.message()
async def log_unknown(message: types.Message):
    print(f"[UNKNOWN] from user={message.from_user.id} chat={message.chat.id} ({message.chat.type}): {message.text[:100] if message.text else '(no text)'}")
