from aiogram import Bot, Dispatcher, Router, F, types
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup


dp = Dispatcher()
bot = None


def setup(bot_token: str, chat_id: str):
    global bot, CHAT_ID
    bot = Bot(token=bot_token)
    CHAT_ID = chat_id


async def check_admin(from_user_id: int) -> bool:
    try:
        members = await bot.get_chat_administrators(chat_id=CHAT_ID)
        return any(m.user.id == from_user_id for m in members)
    except Exception:
        return False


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

    db = Database()
    active_cycle = await db.get_active_cycle()
    if not active_cycle:
        await callback.answer("Сейчас нет активного цикла.", show_alert=True)
        return

    if active_cycle["cycle_number"] != int(cycle_num_str):
        await callback.answer("Этот цикл уже прошёл.", show_alert=True)
        return

    if action == "joined":
        await callback.answer("Вы участвуете в этом цикле! 🎲", show_alert=True)
        return

    # action == "join"
    already_in = await db.is_participant(active_cycle["cycle_number"], from_user_id)
    if already_in:
        await callback.answer("Вы уже записаны!", show_alert=True)
        kb = make_inline_button(True, active_cycle["cycle_number"])
        try:
            await callback.message.edit_reply_markup(reply_markup=kb)
        except Exception:
            pass
        return

    success = await db.add_participant(
        active_cycle["cycle_number"],
        from_user_id,
        username,
    )

    if success:
        kb = make_inline_button(True, active_cycle["cycle_number"])
        try:
            await callback.message.edit_reply_markup(reply_markup=kb)
        except Exception:
            pass
        await callback.answer(f"{username}, вы записаны на этот цикл! 🎲", show_alert=True)
    else:
        await callback.answer("Ошибка при записи. Попробуйте позже.", show_alert=True)


# ===================== PRIVATE MESSAGE HANDLERS =====================


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    await message.answer(
        "👋 Привет!\n\n"
        "Я — бот Random Coffee клуба Tech Analyst.\n"
        "Работаю только в рамках закрытого чата клуба.\n"
        "Для взаимодействия необходимо состоять в нашем закрытом чаптере.\n\n"
        "Подробнее о клубе: https://tech-analyst.ai"
    )


@dp.message(Command("help"))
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


@dp.message(Command("config"))
async def cmd_config(message: types.Message):
    if not await check_admin(message.from_user.id):
        await message.answer("❌ Доступ запрещён.")
        return

    args = message.text.split(maxsplit=2)
    db = Database()

    if len(args) < 2:
        schedule = await db.get_schedule()
        if schedule:
            await message.answer(
                f"📅 Расписание:\n"
                f"Регистрация с: {schedule['join_start']}\n"
                f"Формирование пар: {schedule['pairs_time']}\n"
                f"Длительность регистрации: {schedule['registration_duration_days']} дней"
            )
        else:
            await message.answer("❌ Расписание не задано.")
        return

    subcommand = args[1]

    if subcommand == "show":
        schedule = await db.get_schedule()
        if schedule:
            await message.answer(
                f"📅 Расписание:\n"
                f"Регистрация с: {schedule['join_start']}\n"
                f"Формирование пар: {schedule['pairs_time']}\n"
                f"Длительность регистрации: {schedule['registration_duration_days']} дней"
            )
        else:
            await message.answer("❌ Расписание не задано.")

    elif subcommand == "schedule":
        if len(args) < 4:
            await message.answer(
                "Формат: /config schedule <HH:mm day_of_week> <HH:mm day_of_week>\n"
                "Пример: /config schedule 10:00 monday 18:00 thursday"
            )
            return

        join_start, join_day, pairs_time, pairs_day = args[2], args[3], args[4], args[5]
        reg_days = int(args[6]) if len(args) > 6 else 4

        existing = await db.get_schedule()
        if existing:
            await db.update_schedule(join_start, pairs_time, reg_days)
        else:
            await db.set_schedule(join_start, pairs_time, reg_days)

        await message.answer("✅ Расписание обновлено.")


@dp.message(Command("disable"))
async def cmd_disable(message: types.Message):
    if not await check_admin(message.from_user.id):
        await message.answer("❌ Доступ запрещён.")
        return
    await message.answer("⏸ Бот временно остановлен.")


@dp.message(Command("enable"))
async def cmd_enable(message: types.Message):
    if not await check_admin(message.from_user.id):
        await message.answer("❌ Доступ запрещён.")
        return
    await message.answer("▶️ Бот возобновил работу.")


# ===================== HISTORY COMMANDS =====================


@dp.message(Command("history"))
async def cmd_history(message: types.Message):
    db = Database()
    async with db.connect() as conn:
        rows = await conn.execute(
            "SELECT cycle_number, started_at, status FROM cycles ORDER BY cycle_number DESC LIMIT 5"
        )
        history = []
        for row in await rows.fetchall():
            d = row
            history.append(f"# {d['cycle_number']} • {d['started_at']} • {d['status']}")

    if history:
        await message.answer("📜 Последние циклы:\n" + "\n".join(history))
    else:
        await message.answer("История пуста.")


@dp.message(Command("my-history"))
async def cmd_my_history(message: types.Message):
    db = Database()
    history = await db.get_user_participation_history(message.from_user.id)

    if history:
        parts = []
        for h in history[:5]:
            parts.append(f"# {h['cycle_number']} • {h['started_at']} • {h['status']}")
        await message.answer("📋 Ваша история:\n" + "\n".join(parts))
    else:
        await message.answer("Вы пока не участвовали в циклах.")


# ===================== GROUP EVENTS =====================


@dp.message(F.new_chat_members)
async def handle_new_chat_member(message: types.Message):
    for member in message.new_chat_members:
        if member.id == bot.id:
            await message.chat.leave()
            break


@dp.message(F.left_chat_member)
async def handle_left_chat_member(message: types.Message):
    pass
