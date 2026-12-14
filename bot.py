import os
from datetime import datetime

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import BaseFilter, Command
from aiogram.types import CallbackQuery, ChatJoinRequest, InlineKeyboardButton, InlineKeyboardMarkup

from storage import Database


CHAT_ID: int | str = 0
MESSAGE_THREAD_ID: int | None = None
_bot: Bot | None = None
ALLOWED_USER_IDS: set[int] = set()
dp = Dispatcher()


async def _get_admin_ids(bot: Bot) -> set[int]:
    """Fetch admin user IDs with retries to survive transient Telegram/network errors."""
    import asyncio
    last_exc = None
    for attempt in range(3):
        try:
            members = await bot.get_chat_administrators(chat_id=CHAT_ID)
            return {m.user.id for m in members}
        except Exception as e:
            last_exc = e
            await asyncio.sleep(0.5 * (attempt + 1))
    raise last_exc


# Существующий интро-текст бота (сохраняем дословно, не переписываем).
CLUB_INTRO = (
    "👋 Привет!\n\n"
    "Я — бот Random Coffee клуба Tech Analyst.\n"
    "Работаю только в рамках закрытого чата клуба.\n"
    "Для взаимодействия необходимо состоять в нашем закрытом чаптере.\n\n"
    "Подробнее о клубе: https://tech-analyst.ai"
)


async def _is_club_member(bot: Bot, user_id: int) -> bool:
    """True if user is creator/administrator/member of the closed chat, or is
    explicitly listed in BOT_ALLOWED_USERS. Fail-closed on repeated API errors."""
    if user_id in ALLOWED_USER_IDS:
        return True
    import asyncio
    for attempt in range(3):
        try:
            member = await bot.get_chat_member(chat_id=CHAT_ID, user_id=user_id)
            return member.status in ("creator", "administrator", "member")
        except Exception as e:
            if attempt == 2:
                print(f"[membership] ERROR get_chat_member user={user_id}: {e}")
                return False
            await asyncio.sleep(0.5 * (attempt + 1))
    return False


async def _is_admin(bot: Bot, user_id: int) -> bool:
    if ALLOWED_USER_IDS:
        return user_id in ALLOWED_USER_IDS
    try:
        return user_id in await _get_admin_ids(bot)
    except Exception as e:
        print(f"[membership] ERROR _is_admin user={user_id}: {e}")
        return False


class IsPrivate(BaseFilter):
    """Только личная переписка с ботом."""
    async def __call__(self, message: types.Message) -> bool:
        return message.chat.type == "private"


@dp.message.outer_middleware()
async def membership_guard(handler, event, data):
    """First gateway: anyone outside the club chat must be a club member
    (creator/admin/member) to interact. Non-members get only the closed-club
    intro and nothing else. Messages posted inside the club chat are by
    definition from members, so they pass through."""
    message = event
    if not isinstance(message, types.Message):
        return await handler(event, data)

    # Inside the closed club chat -> already a member.
    if message.chat.id == CHAT_ID:
        return await handler(event, data)

    user_id = message.from_user.id if message.from_user else None
    if user_id is None:
        return await handler(event, data)

    bot = data.get("bot") or _bot
    if bot is not None and await _is_club_member(bot, user_id):
        return await handler(event, data)

    # Not a member and not in the club chat -> closed-club intro, stop.
    try:
        await message.answer(CLUB_INTRO)
    except Exception as e:
        print(f"[membership] failed to send intro: {e}")
    return True  # stop propagation


class IsAdmin(BaseFilter):
    """Админ группы CHAT_ID, либо id из BOT_ALLOWED_USERS когда задан.
    env.example: когда BOT_ALLOWED_USERS непустой — бот отвечает только
    этим id, без проверки через API."""
    async def __call__(self, message: types.Message, bot: Bot) -> bool:
        if ALLOWED_USER_IDS:
            ok = message.from_user.id in ALLOWED_USER_IDS
            if not ok:
                print(f"[IsAdmin] DENY user={message.from_user.id} not in BOT_ALLOWED_USERS ({len(ALLOWED_USER_IDS)})")
            return ok
        try:
            admin_ids = await _get_admin_ids(bot)
            ok = message.from_user.id in admin_ids
            if not ok:
                print(f"[IsAdmin] DENY user={message.from_user.id} not in {len(admin_ids)} admins")
            return ok
        except Exception as e:
            print(f"[IsAdmin] ERROR get_chat_administrators: {e}")
            return False


class IsAdminPrivate(BaseFilter):
    """Админ-настройки принимаются только в личной переписке с ботом, как обещает
    README. В общем чате клуба такие команды выполняться не должны, чтобы ответ
    (даты расписания, статусы) не видели все участники."""
    async def __call__(self, message: types.Message, bot: Bot) -> bool:
        if message.chat.type != "private":
            print(f"[IsAdminPrivate] DENY non-private chat={message.chat.id} type={message.chat.type}")
            return False
        if ALLOWED_USER_IDS:
            ok = message.from_user.id in ALLOWED_USER_IDS
            if not ok:
                print(f"[IsAdminPrivate] DENY user={message.from_user.id} not in BOT_ALLOWED_USERS")
            return ok
        try:
            admin_ids = await _get_admin_ids(bot)
            ok = message.from_user.id in admin_ids
            if not ok:
                print(f"[IsAdminPrivate] DENY user={message.from_user.id} not admin")
            return ok
        except Exception as e:
            print(f"[IsAdminPrivate] ERROR get_chat_administrators: {e}")
            return False


def setup(bot_token: str, chat_id: str):
    global CHAT_ID, _bot, ALLOWED_USER_IDS, MESSAGE_THREAD_ID
    chat_id = (chat_id or "").strip()

    # In forum supergroups, posts to the (often closed) General topic fail with
    # TOPIC_CLOSED. When MESSAGE_THREAD_ID is set, all club messages go to that
    # topic instead of General.
    raw_thread = (os.getenv("MESSAGE_THREAD_ID", "") or "").strip()
    MESSAGE_THREAD_ID = int(raw_thread) if raw_thread.lstrip("-").isdigit() else None
    if MESSAGE_THREAD_ID:
        print(f"OK MESSAGE_THREAD_ID: posting to topic {MESSAGE_THREAD_ID}")

    from aiogram.client.session.aiohttp import AiohttpSession
    _bot = Bot(token=bot_token, session=AiohttpSession())

    # Optional static admin allow-list for private commands (no Telegram API
    # round-trip when set). Empty means: check admins via get_chat_administrators.
    raw_allowed = os.getenv("BOT_ALLOWED_USERS", "") or ""
    ALLOWED_USER_IDS = {int(x) for x in raw_allowed.replace(";", ",").split(",") if x.strip().lstrip("-").isdigit()}
    if ALLOWED_USER_IDS:
        print(f"OK BOT_ALLOWED_USERS: {len(ALLOWED_USER_IDS)} user(s) allowed without API check")

    if chat_id.lstrip("-").isdigit():
        CHAT_ID = int(chat_id)
    else:
        # @username or other non-numeric form: keep the string for now and
        # resolve to a numeric id in resolve_chat_id() before polling, so we
        # never crash on a README-valid value like "@clubname".
        CHAT_ID = chat_id


async def resolve_chat_id() -> int:
    """Ensure CHAT_ID is numeric. Resolves a '@username' public chat to its
    numeric id via the Telegram API so handlers comparing message.chat.id work.
    Exits with a clear message if the value cannot be resolved (instead of
    crash-looping the container)."""
    global CHAT_ID
    if isinstance(CHAT_ID, int):
        return CHAT_ID

    raw = str(CHAT_ID).strip()
    candidate = raw[1:] if raw.startswith("@") else raw
    try:
        chat = await _bot.get_chat(candidate)
        CHAT_ID = chat.id
        print(f"OK Resolved chat '{raw}' -> {CHAT_ID}")
        return CHAT_ID
    except Exception as e:
        import sys
        print(f"ERROR: Cannot resolve CHAT_ID '{raw}': {e}. "
              "Set CHAT_ID to a numeric id (e.g. -100XXXXXXXXXX) or the exact public username.", flush=True)
        sys.exit(1)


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


def chat_kwargs() -> dict:
    """Extra kwargs for send_message into the club chat. When MESSAGE_THREAD_ID
    is set (forum supergroup), routes all posts to that topic — otherwise
    they'd land in General which is often closed (TOPIC_CLOSED)."""
    return {"message_thread_id": MESSAGE_THREAD_ID} if MESSAGE_THREAD_ID else {}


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
    from audit import log as audit_log
    from_user_id = callback.from_user.id
    username = callback.from_user.username or ""
    action, cycle_num_str = callback.data.split("_", 1)
    cycle_number = int(cycle_num_str)

    def _verdict(result, **extra):
        audit_log("button_press", action=action, cycle=cycle_number,
                  user_id=from_user_id, username=username or None,
                  result=result, **extra)

    try:
        db = Database()

        # The 'join' button only records a member when pressed inside the club
        # chat itself. A forwarded copy of the poll (or any other chat) must not
        # subscribe the presser and expose their @username in the club post.
        source_chat = callback.message.chat.id if callback.message else None
        if source_chat != CHAT_ID:
            print(f"[CALLBACK] DENY join_{cycle_number}: pressed in chat {source_chat}, not CHAT_ID {CHAT_ID}")
            _verdict("deny_wrong_chat", source_chat=source_chat)
            await callback.answer("Кнопка работает только в чате клуба.", show_alert=True)
            return

        # Проверить что такой цикл существует
        cycle_row = db._get_cycle_by_number(cycle_number)
        if not cycle_row:
            _verdict("deny_not_found")
            await callback.answer("Этот цикл не найден.", show_alert=True)
            return

        # Запретить повторные нажатия для completed/closed циклов
        status = cycle_row.get("status", "")
        if status == "completed":
            _verdict("deny_completed", status=status)
            await callback.answer("Цикл уже завершён.", show_alert=True)
            return

        # Разрешить регистрацию только если ещё идёт регистрация
        can_join = status == "registration" or status == "pending"

        if action == "joined":
            if not can_join:
                _verdict("deny_closed_joined", status=status)
                await callback.answer(f"Регистрация в этом цикле уже закрыта (статус: {status}).", show_alert=True)
            else:
                _verdict("already_participating", status=status)
                await callback.answer("Вы уже участвуете в этом цикле! 🎲", show_alert=True)
            return

        if not can_join:
            _verdict("deny_closed", status=status)
            await callback.answer(f"Регистрация в этом цикле уже закрыта (статус: {status}).", show_alert=True)
            return

        already_in = db.is_participant(cycle_number, from_user_id)
        if already_in:
            _verdict("already_in", status=status)
            await callback.answer("Вы уже записаны!", show_alert=True)
            return

        success = db.add_participant(cycle_number, from_user_id, username)
        if success:
            _verdict("added", status=status)
            display = username or (callback.from_user.first_name or "")
            label = display if display.startswith("@") else (f"@{display}" if display else "")
            toast = f"{label}, вы записаны на этот цикл! 🎲" if label else "Вы записаны на этот цикл! 🎲"
            await callback.answer(toast, show_alert=True)
        else:
            _verdict("add_failed", status=status)
            await callback.answer("Ошибка при записи. Попробуйте позже.", show_alert=True)
    except Exception as e:
        import traceback
        _verdict("error", error=str(e))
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


# Канонический блок подсказки по админ-командам с валидными примерами ввода.
# Один источник истины — переиспользуется в /start, /help, /config.
ADMIN_HELP_BLOCK = (
    "Команды настройки (только в личке):\n"
    "/list-schedule — будущие и текущие циклы\n"
    "/completed — прошедшие циклы\n"
    "/schedule <дата регистрации> <дата пар> [повтор_дней]\n"
    "  Одинарный: /schedule 10.12.2026 14:00 15.12.2026 18:00\n"
    "  С повтором каждые 7 дней: /schedule 10.12.2026 14:00 15.12.2026 18:00 7\n"
    "/update <N> <дата регистрации> <дата пар>\n"
    "  Пример: /update 3 10.01.2027 14:00 15.01.2027 18:00\n"
    "/delete <N> — удалить одиночный цикл\n"
    "  Пример: /delete 2\n"
    "/stop <N> — остановить повторяющуюся серию\n"
    "  Пример: /stop 5\n"
    "/disable — поставить бота на паузу\n"
    "/enable — снять с паузы\n"
    "Формат дат: ДД.ММ.ГГГГ ЧЧ:ММ"
)


@dp.message(Command("start"))
async def cmd_start(message: types.Message, bot: Bot):
    is_admin = message.chat.type == "private" and await _is_admin(bot, message.from_user.id)
    if is_admin:
        await message.answer(
            "👋 Привет, администратор!\n\n"
            "Я — бот Random Coffee клуба Tech Analyst.\n\n"
            "Команды участника:\n"
            "/my-history — ваша история участия\n"
            "/history <@username>\n"
            "  Пример: /history @ivan\n\n"
            + ADMIN_HELP_BLOCK
        )
    else:
        await message.answer(
            "👋 Привет!\n\n"
            "Я — бот Random Coffee клуба Tech Analyst.\n\n"
            "Когда стартует цикл — я опубликую в чате опрос «Участвовать?». "
            "Нажми кнопку — и получишь случайную пару.\n\n"
            "Настраивать бота могут только администраторы.\n"
            "Могу показать историю вашего участия в Random Coffee — "
            "напишите мне в личку и введите команду /my-history."
        )


@dp.message(Command("help"))
async def cmd_help(message: types.Message, bot: Bot):
    is_admin = message.chat.type == "private" and await _is_admin(bot, message.from_user.id)
    base = (
        "🎲 Random Coffee — случайные пары\n\n"
        "Когда начинается цикл — я опубликую в чате клуба опрос «Участвовать?». "
        "Нажми кнопку и получишь случайную пару.\n\n"
    )
    if is_admin:
        base += (
            "/my-history — ваша история участия\n"
            "/history <@username>\n"
            "  Пример: /history @ivan\n\n"
            + ADMIN_HELP_BLOCK
        )
    else:
        base += "Напишите мне в личку команду /my-history — покажу вашу историю участия."
    await message.answer(base)


# ===================== ADMIN COMMANDS =====================


_CONFIG_COMMANDS = ("/config", "/list-schedule", "/completed", "/schedule", "/update", "/delete", "/stop", "/disable", "/enable")


class IsGroupSettingsCommand(BaseFilter):
    """Команда настройки, введённая не в личке (например в клубном чате)."""
    async def __call__(self, message: types.Message) -> bool:
        return message.chat.type != "private" and bool(message.text) and message.text.startswith(_CONFIG_COMMANDS)


@dp.message(IsGroupSettingsCommand())
async def cmd_settings_in_group(message: types.Message):
    """Настройки клуба только в личке — в общем чате не светим датами и статусами."""
    await message.answer("🔒 Команды настройки доступны только в личной переписке с ботом. Напишите мне лично.")


@dp.message(Command("config"), IsAdminPrivate())
async def cmd_config(message: types.Message):
    await message.answer(
        "📅 Управление расписанием:\n\n" + ADMIN_HELP_BLOCK
    )


# ===================== SCHEDULE MANAGEMENT COMMANDS =====================


@dp.message(Command("list-schedule"), IsAdminPrivate())
async def cmd_list_schedule(message: types.Message):
    """Будущие/текущие циклы (upcoming + active). Для прошедших — /completed."""
    from storage import Database
    db = Database()
    entries = db.get_future_entries()

    if not entries:
        await message.answer("❌ Будущих циклов нет. Для истории — /completed.")
        return

    lines = ["📅 Запланированные циклы:"]
    for entry in entries:
        status_map = {
            "upcoming": "⏳",
            "active": "🟢",
        }
        icon = status_map.get(entry["status"], "❓")
        rtext = f", повтор каждые {entry['repeat_interval_days']} дней" if entry["repeat_interval_days"] > 0 else ""
        stopmark = ""
        if entry["repeat_interval_days"] > 0:
            stopped = not entry.get("series_enabled", 1)
            stopmark = " [повтор выключен]" if stopped else f" (остановить: /stop {entry['cycle_number']})"
        lines.append(
            f"{icon} #{entry['cycle_number']}: регистрация {entry['join_start']}, пары {entry['pairs_time']}{rtext}{stopmark}"
        )

    await message.answer("\n".join(lines))


@dp.message(Command("completed"), IsAdminPrivate())
async def cmd_completed(message: types.Message):
    """Прошедшие циклы (опубликованные и завершённые), самые новые — первые."""
    from storage import Database
    db = Database()
    entries = db.get_completed_entries()

    if not entries:
        await message.answer("❌ Прошедших циклов нет.")
        return

    status_map = {"published": "✅", "completed": "❌"}
    lines = ["🗂  Прошедшие циклы:"]
    for entry in entries:
        icon = status_map.get(entry["status"], "❓")
        lines.append(
            f"{icon} #{entry['cycle_number']}: регистрация {entry['join_start']}, пары {entry['pairs_time']}"
        )

    await message.answer("\n".join(lines))


async def _halt_series(db: Database, sched, series_id: int) -> list[int]:
    """Disable a repeating series and remove its already-scheduled future
    (upcoming) cycles and jobs. Active and completed cycles of the series are
    left untouched. Returns the cycle numbers that were removed."""
    db.disable_series(series_id)
    removed_nums = []
    for e in db.get_series_entries(series_id):
        if e["status"] == "upcoming":
            db.remove_schedule_entry(e["cycle_number"])
            if sched and sched.scheduler and sched.scheduler.running:
                await sched.remove_job_for_cycle(e["cycle_number"])
            removed_nums.append(e["cycle_number"])
    return removed_nums


@dp.message(Command("stop"), IsAdminPrivate())
async def cmd_stop(message: types.Message):
    """Остановить серию повторяющихся циклов: больше авто-циклов не создастся.

    /stop <N> — N номер цикла из повторяющейся серии. История состоявшихся
    циклов и пары не удаляются. Уже запланированные будущие авто-циклы той же
    серии снимаются.
    """
    from scheduler import get_scheduler
    tokens = message.text.split()
    if len(tokens) < 2:
        await message.answer("Формат: /stop <N>\nПример: /stop 5")
        return

    try:
        cycle_num = int(tokens[1])
    except ValueError:
        await message.answer("❌ N должно быть числом.")
        return

    db = Database()
    entry = db.get_entry(cycle_num)
    if not entry:
        await message.answer(f"❌ Цикл #{cycle_num} не найден. Актуальные — /list-schedule")
        return
    if (entry.get("repeat_interval_days") or 0) <= 0 or not entry.get("series_id"):
        await message.answer(
            f"Цикл #{cycle_num} одиночный (без повтора). Для удаления — /delete {cycle_num}"
        )
        return

    series_id = entry["series_id"]
    sched = get_scheduler()

    # Выключаем серию и снимаем уже запланированные будущие авто-циклы
    # (upcoming). Активный и состоявшиеся циклы серии НЕ трогаем.
    removed_nums = await _halt_series(db, sched, series_id)

    if removed_nums:
        await message.answer(
            f"⏹️ Серия остановлена. Снято будущих циклов: {len(removed_nums)} "
            f"(№{', #'.join(map(str, removed_nums))}). Текущий цикл #{cycle_num} "
            f"доиграет как есть; новых авто-циклов не будет. История и пары сохранены."
        )
    else:
        await message.answer(
            f"⏹️ Серия остановлена: новых авто-циклов после #"
            f"{cycle_num} не будет. История и пары сохранены."
        )


@dp.message(Command("schedule"), IsAdminPrivate())
async def cmd_add_schedule(message: types.Message):
    """Добавить новый цикл в расписание."""
    from scheduler import get_scheduler

    tokens = message.text.split()
    if len(tokens) < 5:
        await message.answer(
            "Формат: /schedule <DD.MM.YYYY HH:mm> <DD.MM.YYYY HH:mm> [повтор_дней]\n"
            "Один цикл (без повторов): /schedule 10.12.2026 14:00 15.12.2026 18:00\n"
            "Повторяющийся: /schedule 10.12.2026 14:00 15.12.2026 18:00 7\n"
            "  (повтор каждые 7 дней)"
        )
        return

    join_str = f"{tokens[1]} {tokens[2]}"
    pairs_str = f"{tokens[3]} {tokens[4]}"
    # Без явного числа — одиночный цикл (без повторов).
    try:
        repeat_days = int(tokens[5]) if len(tokens) > 5 else 0
    except ValueError:
        await message.answer("❌ Повтор должен быть целым числом дней.")
        return

    try:
        join_dt = datetime.strptime(join_str, "%d.%m.%Y %H:%M")
        pairs_dt = datetime.strptime(pairs_str, "%d.%m.%Y %H:%M")
    except ValueError:
        await message.answer("❌ Неверный формат даты. Используйте DD.MM.YYYY HH:mm (например, 10.12.2026 14:00)")
        return

    if pairs_dt <= join_dt:
        await message.answer("❌ Время публикации пар должно быть позже времени открытия регистрации.")
        return

    db = Database()

    # Проверка на пересечение с уже запланированным активным или будущим циклом.
    clash = db.has_time_overlap(join_dt, pairs_dt)
    if clash:
        await message.answer(
            f"❌ Это окно пересекается с циклом #{clash['cycle_number']} "
            f"(регистрация {clash['join_start']}, пары {clash['pairs_time']}, "
            f"статус {clash['status']}).\n"
            f"Сначала измените его (/update {clash['cycle_number']} ...) или "
            f"удалите (/delete {clash['cycle_number']})."
        )
        return

    cycle_num = db.next_cycle_number()

    success = db.add_schedule_entry(cycle_num, join_str, pairs_str, repeat_days)
    if not success:
        await message.answer(f"❌ Цикл #{cycle_num} уже существует в расписании.")
        return

    # Если планировщик работает — сразу добавляем job
    sched = get_scheduler()
    if sched and sched.scheduler and sched.scheduler.running:
        await sched.add_job_for_cycle(cycle_num, join_str, pairs_str, repeat_days)

    if repeat_days > 0:
        await message.answer(
            f"✅ Цикл #{cycle_num} добавлен с повтором каждые {repeat_days} дн.:\n"
            f"Регистрация: {join_str}\n"
            f"Пары: {pairs_str}\n\n"
            f"Это скользящая серия: после публикации пар бот сам создаст "
            f"следующий цикл с тем же интервалом.\n\n"
            f"⏹️ Чтобы остановить серию, введите: /stop {cycle_num}\n"
            f"   (удалит только будущие авто-циклы, история и пары останутся)"
        )
    else:
        await message.answer(
            f"✅ Цикл #{cycle_num} добавлен (без повторов):\n"
            f"Регистрация: {join_str}\n"
            f"Пары: {pairs_str}\n\n"
            f"Удалить: /delete {cycle_num}"
        )


@dp.message(Command("update"), IsAdminPrivate())
async def cmd_update_schedule(message: types.Message):
    """Изменить существующий цикл по номеру."""
    from scheduler import get_scheduler

    tokens = message.text.split()
    if len(tokens) < 6:
        await message.answer(
            "Формат: /update <N> <DD.MM.YYYY HH:mm> <DD.MM.YYYY HH:mm>\n"
            "Пример: /update 3 10.01.2027 14:00 15.01.2027 18:00"
        )
        return

    try:
        cycle_num = int(tokens[1])
    except ValueError:
        await message.answer("❌ N должно быть числом.")
        return

    join_str = f"{tokens[2]} {tokens[3]}"
    pairs_str = f"{tokens[4]} {tokens[5]}"

    try:
        join_dt = datetime.strptime(join_str, "%d.%m.%Y %H:%M")
        pairs_dt = datetime.strptime(pairs_str, "%d.%m.%Y %H:%M")
    except ValueError:
        await message.answer("❌ Неверный формат даты. Используйте DD.MM.YYYY HH:mm")
        return

    if pairs_dt <= join_dt:
        await message.answer("❌ Время публикации пар должно быть позже времени открытия регистрации.")
        return

    db = Database()
    clash = db.has_time_overlap(join_dt, pairs_dt, exclude_cycle_number=cycle_num)
    if clash:
        await message.answer(
            f"❌ Новое окно пересекается с циклом #{clash['cycle_number']} "
            f"(регистрация {clash['join_start']}, пары {clash['pairs_time']}, "
            f"статус {clash['status']}). Выберите другое время."
        )
        return

    changes = {"join_start": join_str}
    if pairs_str:
        changes["pairs_time"] = pairs_str

    db = Database()
    changed = db.update_schedule_entry(cycle_num, **changes)
    if not changed:
        existing = db.get_all_entries()
        nums = ", ".join(str(e["cycle_number"]) for e in existing)
        await message.answer(f"❌ Цикл #{cycle_num} не найден. Доступные: {nums}")
        return

    # Перезапускаем job если нужно
    sched = get_scheduler()
    if sched and sched.scheduler and sched.scheduler.running:
        old = db.get_all_entries()
        entry = next((e for e in old if e["cycle_number"] == cycle_num), None)
        if entry:
            new_repeat = int(tokens[6]) if len(tokens) > 6 and tokens[6].isdigit() else None
            await sched.update_job_for_cycle(
                cycle_num, join_str, pairs_str, new_repeat
            )

    rtext = f"\nСтарт: {join_str}, Пары: {pairs_str}" if pairs_str else f"\nНовое время старта: {join_str}"
    await message.answer(f"✅ Цикл #{cycle_num} обновлён{rtext}")


@dp.message(Command("delete"), IsAdminPrivate())
async def cmd_delete_schedule(message: types.Message):
    """Удалить цикл из расписания."""
    from scheduler import get_scheduler

    tokens = message.text.split()
    if len(tokens) < 2:
        await message.answer("Формат: /delete <N>\nПример: /delete 2")
        return

    try:
        cycle_num = int(tokens[1])
    except ValueError:
        await message.answer("❌ N должно быть числом.")
        return

    db = Database()
    target = db.get_entry(cycle_num)
    removed = db.remove_schedule_entry(cycle_num)
    if not removed:
        existing = db.get_all_entries()
        nums = ", ".join(str(e["cycle_number"]) for e in existing)
        await message.answer(f"❌ Цикл #{cycle_num} не найден. Доступные: {nums}")
        return

    # Удаляем jobs из планировщика
    sched = get_scheduler()
    if sched and sched.scheduler and sched.scheduler.running:
        await sched.remove_job_for_cycle(cycle_num)

    # Закрываем цикл и убираем висящий опрос с кнопкой «Участвую!».
    # История состоявшегося цикла (cycles/participants/pair_history) не трогается.
    cycle = db.get_cycle_with_message_id(cycle_num)
    if cycle:
        if cycle.get("start_message_id"):
            try:
                await get_bot_instance().delete_message(
                    chat_id=CHAT_ID, message_id=cycle["start_message_id"]
                )
            except Exception as e:
                print(f"[BOT] Failed to delete start poll for cycle #{cycle_num}: {e}")
            db.set_start_message_id(cycle_num, None)
        db.set_cycle_status(cycle_num, "completed")

    series_note = ""
    if target and target.get("series_id") and (target.get("repeat_interval_days") or 0) > 0:
        # Удаляя цикл из повторяющейся серии, останавливаем всю серию:
        # дырка в ряду циклов + продолжающиеся авто-циклы — почти всегда не то,
        # чего хотел админ. Активные/состоявшиеся циклы серии не трогаются.
        removed_nums = await _halt_series(db, sched, target["series_id"])
        if removed_nums:
            series_note = (
                "\nЭто цикл повторяющейся серии — серия остановлена, снято "
                f"будущих циклов: {len(removed_nums)} (№{', #'.join(map(str, removed_nums))}). "
                "Состоявшиеся циклы и пары сохранены."
            )
        else:
            series_note = (
                "\nЭто цикл повторяющейся серии — серия остановлена, новых "
                "авто-циклов не будет. Состоявшиеся циклы и пары сохранены."
            )

    await message.answer(f"✅ Цикл #{cycle_num} удалён из расписания, опрос закрыт.{series_note}")



@dp.message(Command("disable"), IsAdminPrivate())
async def cmd_disable(message: types.Message):
    from scheduler import get_scheduler
    sched = get_scheduler()
    if not sched or not sched.scheduler or not sched.scheduler.running:
        await message.answer("⚠️ Планировщик не запущен.")
        return
    count = await sched.pause()
    await message.answer(
        f"⏸ Бот на паузе: снято {count} срабатываний. "
        "Расписание сохранено, срабатывания не выполнятся до /enable."
    )


@dp.message(Command("enable"), IsAdminPrivate())
async def cmd_enable(message: types.Message):
    from scheduler import get_scheduler
    sched = get_scheduler()
    if not sched or not sched.scheduler or not sched.scheduler.running:
        await message.answer("⚠️ Планировщик не запущен.")
        return
    await sched.resume()
    active = len(sched.scheduler.get_jobs())
    await message.answer(f"▶️ Бот снова работает. Активных задач: {active}.")


# ===================== HISTORY COMMANDS =====================


@dp.message(Command("history"), IsAdminPrivate())
async def cmd_history(message: types.Message):
    """Админ в личке: история конкретного участника.

    /history @username (или username) — история участия этого человека.
    """
    from storage import Database
    tokens = message.text.split()
    if len(tokens) < 2:
        await message.answer(
            "Формат: /history <@username>\nПример: /history @ivan"
        )
        return

    username = tokens[1]
    db = Database()
    user_id = db.get_participant_id_by_username(username)
    if user_id is None:
        await message.answer(
            f"🔍 Участник {username} не найден среди записывавшихся. "
            "Проверьте @username."
        )
        return

    history = db.get_user_participation_history(user_id)
    if history:
        parts = [
            f"# {h['cycle_number']} • {h['started_at']} • {h['status']}"
            for h in history[:10]
        ]
        await message.answer(f"📋 История {username}:\n" + "\n".join(parts))
    else:
        await message.answer(f"Участник {username} пока не участвовал в циклах.")


@dp.message(Command("my-history"), IsPrivate())
async def cmd_my_history(message: types.Message):
    """Личная история участия для любого верифицированного участника (личка)."""
    db = Database()
    history = db.get_user_participation_history(message.from_user.id)

    if history:
        parts = []
        for h in history[:10]:
            parts.append(f"# {h['cycle_number']} • {h['started_at']} • {h['status']}")
        await message.answer("📋 Ваша история:\n" + "\n".join(parts))
    else:
        await message.answer("Вы пока не участвовали в циклах.")


# ===================== ERROR HANDLING & LOGGING =====================


@dp.errors()
async def error_handler(event: types.ErrorEvent):
    import traceback
    print(f"[ERROR] {event.exception}\n{traceback.format_exc()}")


@dp.message()
async def log_unknown(message: types.Message):
    print(f"[UNKNOWN] from user={message.from_user.id} chat={message.chat.id} ({message.chat.type}): {message.text[:100] if message.text else '(no text)'}")
