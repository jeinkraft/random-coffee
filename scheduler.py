import asyncio
import random

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.events import EVENT_JOB_MISSED
from datetime import datetime, timedelta

from audit import log as audit_log


_active_scheduler = None

# Allow a cycle to fire if the process was briefly down (deploy, restart).
# Past this window the job is marked missed and explicitly reported.
_MISFIRE_GRACE = 6 * 3600  # 6 hours

# Tolerance for clock drift / job jitter before the start guard refuses to
# publish a poll earlier than its scheduled join_start (seconds).
_START_GUARD_TOLERANCE = 120

# Guard against pathological backtracking on adversarial forbidden sets.
_MATCH_BACKTRACK_BUDGET = 200000


def get_scheduler():
    return _active_scheduler


def _parse_dt(s: str) -> datetime:
    """Parse a stored schedule datetime. Accepts DD.MM.YYYY HH:mm (bot format)
    and YYYY-MM-DD HH:mm (legacy)."""
    s = s.strip()
    for fmt in ("%d.%m.%Y %H:%M", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(f"Unsupported datetime format: {s!r}")


def _missed_job_context(db, job_id: str):
    """Split a job id like 'start_5' / 'pairing_5' and fetch that cycle's
    schedule entry. Returns (entry, cycle_number, kind)."""
    kind, _, num_str = job_id.partition("_")
    cycle_num = int(num_str) if num_str.isdigit() else None
    entry = db.get_entry(cycle_num) if cycle_num is not None else None
    return entry, cycle_num, kind


def _missed_alert_text(job_id: str, kind: str, cycle_num, entry, window: str) -> str:
    """Human-readable missed-job alert: what didn't happen, when it was due,
    what 'pairing' means, and concrete next steps with exact commands."""
    when_line = ""
    if cycle_num is not None and entry:
        key = "join_start" if kind == "start" else "pairs_time"
        when_line = f"Запланировано на {entry.get(key)}, статус цикла сейчас: {entry.get('status')}."

    if kind == "start":
        what = (
            f"бот не открыл вовремя регистрацию цикла #{cycle_num}: в чат не вышел "
            f"опрос с кнопкой «Участвую!», по которой участники записываются в цикл."
        )
    elif kind == "pairing":
        what = (
            f"бот не свёл и не опубликовал вовремя пары цикла #{cycle_num}. "
            f"«Pairing» (сведение в пары) — момент, когда бот собирает всех "
            f"записавшихся участников и раздаёт их по парам."
        )
    else:
        what = f"запланированное действие «{job_id}»."

    lines = [
        "⚠️ Планировщик пропустил срабатывание",
        "",
        f"Что не случилось: {what}",
    ]
    if when_line:
        lines.append(when_line)
    lines.append(f"Опоздание: {window}.")
    lines.append("")
    if cycle_num is not None:
        lines += [
            "Что можно сделать:",
            "• /list-schedule — посмотреть всё текущее расписание;",
            f"• /update {cycle_num} <дата и время регистрации> <дата и время пар> — "
            f"перенести цикл на новое время;",
            f"• /delete {cycle_num} — удалить цикл, если он больше не нужен.",
        ]
    else:
        lines.append(
            "Что можно сделать: /list-schedule — проверить расписание и при "
            "необходимости пересоздать цикл через /schedule."
        )
    return "\n".join(lines)


def _perfect_matching(ids, forbidden):
    """Return a list of (a, b) id-pairs covering every id exactly once,
    avoiding any pair present in `forbidden`. Returns None if impossible.

    Backtracking search with a randomized order for fairness. Every input id
    is guaranteed to appear in exactly one pair on success; nothing is dropped.
    """
    ids = list(ids)
    random.shuffle(ids)
    result = []
    budget = [_MATCH_BACKTRACK_BUDGET]

    def backtrack(remaining):
        if budget[0] <= 0:
            return False
        budget[0] -= 1
        if not remaining:
            return True
        a = remaining[0]
        for i in range(1, len(remaining)):
            b = remaining[i]
            if (min(a, b), max(a, b)) in forbidden:
                continue
            new_remaining = remaining[1:i] + remaining[i + 1:]
            result.append((a, b))
            if backtrack(new_remaining):
                return True
            result.pop()
        return False

    if backtrack(ids):
        return result
    return None


def _build_pairs(ids, forbidden):
    """Return (pairs, solo) using ids, or None when no valid full matching
    exists (so the caller can announce that pairs cannot be formed).

    - Even count: every id lands in exactly one pair, no solo.
    - Odd count: one id becomes the solo, the rest are fully paired.
    - No id is ever lost; if no forbidden-free matching is possible, the
      function returns None instead of silently dropping people.
    """
    forbidden = set(forbidden)
    n = len(ids)
    if n % 2 == 0:
        matched = _perfect_matching(ids, forbidden)
        if matched is None:
            return None
        return matched, None

    solo_candidates = list(ids)
    random.shuffle(solo_candidates)
    for solo in solo_candidates:
        rest = [x for x in ids if x != solo]
        matched = _perfect_matching(rest, forbidden)
        if matched is not None:
            return matched, solo
    return None


def _split_into_chunks(header: str, body_lines: list[str], tail: str, limit: int = 3800) -> list[str]:
    """Pack a header, a list of body lines, and a tail into messages each
    within Telegram's 4096-char limit (using a safe margin). Body lines are
    never split; each starts on its own line. The tail is appended to the last
    message (starting a fresh message if it would not fit)."""
    chunks: list[str] = []
    current = header
    for line in body_lines:
        candidate = f"{current}\n{line}"
        if len(candidate) > limit and current != header:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if tail:
        candidate = f"{current}\n{tail}"
        if len(candidate) > limit and current != header:
            chunks.append(current)
            current = tail
        else:
            current = candidate
    chunks.append(current)
    return chunks


class CycleScheduler:
    def __init__(self):
        self.scheduler = None

    async def send_start_message(self, cycle_number: int):
        from bot import CHAT_ID, get_bot_instance, chat_kwargs
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        from storage import Database

        db = Database()

        # A late-firing start job (misfire grace) must never re-open a cycle
        # that already published or completed — that desynchronised
        # schedule_entries.status from cycles.status for cycle #2.
        row = db._get_cycle_by_number(cycle_number)
        if row and row.get("status") in ("published", "completed"):
            print(f"[SCHEDULER] Skipping start poll for cycle #{cycle_number}: already {row['status']}")
            audit_log("poll_skipped_closed", cycle=cycle_number, status=row["status"])
            db.set_entry_status(cycle_number, row["status"])
            return

        # Hard guard: never publish a poll before its scheduled join_start.
        # APScheduler fires a past-dated DateTrigger immediately (within
        # misfire_grace_time), so a stale/re-added start job can otherwise
        # publish a poll hours early and let execute_pairing close the cycle
        # with too few participants. Reschedule to the real join_start instead.
        entry = db.get_entry(cycle_number)
        if entry and entry.get("join_start"):
            try:
                planned_join = _parse_dt(entry["join_start"])
            except ValueError:
                planned_join = None
            if planned_join is not None:
                if datetime.now() < planned_join - timedelta(seconds=_START_GUARD_TOLERANCE):
                    print(
                        f"[SCHEDULER] Refusing early poll for cycle #{cycle_number}: "
                        f"now {datetime.now()} < join_start {planned_join}. Rescheduling start job."
                    )
                    audit_log("poll_early_guard", cycle=cycle_number, join_start=entry["join_start"])
                    self._rearm_job(
                        f"start_{cycle_number}", self.send_start_message,
                        cycle_number, planned_join,
                    )
                    return

        # Delete any still-open "join" polls from previous cycles so only one
        # active survey is ever present in the chat (avoids pressing a stale button).
        for old in db.get_open_start_messages(cycle_number):
            try:
                await get_bot_instance().delete_message(
                    chat_id=CHAT_ID, message_id=old["start_message_id"]
                )
                print(f"[SCHEDULER] Deleted old poll (cycle #{old['cycle_number']}, msg id={old['start_message_id']})")
                db.set_start_message_id(old["cycle_number"], None)
            except Exception as e:
                print(f"[SCHEDULER] Failed to delete old poll msg {old['start_message_id']}: {e}")

        # Also clear a stale message id on this cycle if it was restarted.
        existing = db.get_cycle_with_message_id(cycle_number)
        if existing and existing.get("start_message_id"):
            try:
                await get_bot_instance().delete_message(
                    chat_id=CHAT_ID, message_id=existing["start_message_id"]
                )
                print(f"[SCHEDULER] Deleted old start message (id={existing['start_message_id']}) for cycle #{cycle_number}")
            except Exception as e:
                print(f"[SCHEDULER] Failed to delete old message: {e}")
            db.set_start_message_id(cycle_number, None)

        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Участвую!", callback_data=f"join_{cycle_number}")]
        ])
        text = f"🎲 *Random Coffee #{cycle_number}* — новый цикл!\n\nХочешь участвовать? Жми кнопку 👇\n\nНажимая кнопку, вы соглашаетесь на публикацию вашего @username в чате"
        # The one-shot DateTrigger does not retry, so a transient network
        # failure at the exact trigger time used to strand the cycle in
        # 'upcoming' forever. Retry a few times with backoff instead.
        last_err = None
        for attempt, delay in enumerate((0, 5, 15, 45), start=1):
            if delay:
                await asyncio.sleep(delay)
            try:
                msg = await get_bot_instance().send_message(chat_id=CHAT_ID, text=text, parse_mode="Markdown", reply_markup=kb, **chat_kwargs())
                db.set_start_message_id(cycle_number, msg.message_id)
                db.set_entry_status(cycle_number, "active")
                audit_log("poll_published", cycle=cycle_number, message_id=msg.message_id, join_start=entry.get("join_start") if entry else None, attempts=attempt)
                return
            except Exception as e:
                last_err = e
                print(f"[SCHEDULER] Error sending start message (try {attempt}): {e}")
        audit_log("poll_publish_failed", cycle=cycle_number, error=str(last_err))

    async def execute_pairing(self, cycle_number: int):
        from bot import CHAT_ID, get_bot_instance, chat_kwargs
        from storage import Database

        db = Database()

        # A late-firing pairing job must never re-publish an already closed
        # cycle (duplicate pair messages) or resurrect a completed one.
        row = db._get_cycle_by_number(cycle_number)
        if row and row.get("status") in ("published", "completed"):
            print(f"[SCHEDULER] Skipping pairing for cycle #{cycle_number}: already {row['status']}")
            audit_log("pairing_skipped_closed", cycle=cycle_number, status=row["status"])
            db.set_entry_status(cycle_number, row["status"])
            return

        # Hard guard: never close a cycle / form pairs before its scheduled
        # pairs_time. A past-dated DateTrigger fires immediately within
        # misfire_grace_time, which would pair prematurely and strand anyone
        # who presses "Участвую!" afterwards with "Цикл уже завершён".
        entry = db.get_entry(cycle_number)
        if entry and entry.get("pairs_time"):
            try:
                planned_pairs = _parse_dt(entry["pairs_time"])
            except ValueError:
                planned_pairs = None
            if planned_pairs is not None and datetime.now() < planned_pairs - timedelta(seconds=_START_GUARD_TOLERANCE):
                print(
                    f"[SCHEDULER] Refusing early pairing for cycle #{cycle_number}: "
                    f"now {datetime.now()} < pairs_time {planned_pairs}. Rescheduling pairing job."
                )
                audit_log("pairing_early_guard", cycle=cycle_number, pairs_time=entry["pairs_time"])
                self._rearm_job(
                    f"pairing_{cycle_number}", self.execute_pairing,
                    cycle_number, planned_pairs,
                )
                return

        # A pair summary is already computed and mid-publish (e.g. the pairing
        # job re-fired after a restart during an outage). Resume it — recomputing
        # would drop chunk progress and risk duplicate messages.
        if db.get_pending_publish(cycle_number):
            audit_log("pairing_resume", cycle=cycle_number)
            await self._publish_pending(cycle_number)
            return

        participants = db.get_participants(cycle_number)
        audit_log("pairing_start", cycle=cycle_number, participants=len(participants),
                  usernames=",".join(p["username"] for p in participants) or None)

        if len(participants) < 2:
            if participants:
                username = participants[0]["username"] or ""
                if username.startswith("@"):
                    user_tag = username
                elif username:
                    user_tag = f"@{username}"
                else:
                    user_tag = f"User {participants[0]['telegram_user_id']}"
                text = f"{user_tag} нет пары. Напишите этому участнику, если хотите поучаствовать."
            else:
                text = "К сожалению, никто не зарегистрировался в этом цикле 🥲 Попробуйте позже!"
            # Persist the notice first; _publish_pending closes the cycle only
            # after it actually lands (survives restarts / long outages).
            db.save_pending_publish(cycle_number, [text], [], next_chunk=0, attempts=0,
                                    next_retry_in=0, kind="notenough")
            await self._publish_pending(cycle_number)
            return

        existing_pairs = db.get_existing_pairs_last_year()

        id_to_user = {p["telegram_user_id"]: p["username"] for p in participants}
        ids = list(id_to_user.keys())

        result = _build_pairs(ids, existing_pairs)

        if result is None:
            print(f"[SCHEDULER] Cycle #{cycle_number}: no forbidden-free matching possible; falling back to random pairs")
            shuffled = list(ids)
            random.shuffle(shuffled)
            pairs = []
            solo = None
            for j in range(0, len(shuffled) - 1, 2):
                pairs.append((shuffled[j], shuffled[j + 1]))
            if len(shuffled) % 2 == 1:
                solo = shuffled[-1]
            note = "\n\n⚠️ Все допустимые пары уже встречались — пришлось повторить пару, несмотря на запрет."
        else:
            pair_ids, solo_id = result
            pairs = pair_ids
            solo = solo_id
            note = ""

        def _label(uid):
            username = id_to_user.get(uid) or ""
            return username if username.startswith("@") else (f"@{username}" if username else f"User {uid}")

        header = f"🎲 *Random Coffee #{cycle_number} — пары готовы!*"
        pair_lines = [f"Пара {idx+1}: {_label(a)} и {_label(b)}" for idx, (a, b) in enumerate(pairs)]
        tail = ""
        if solo is not None or note:
            parts = []
            if solo is not None:
                parts.append(f"{_label(solo)} нет пары. Напишите этому участнику, если хотите поучаствовать.")
            if note:
                parts.append(note.strip())
            tail = "\n".join(parts)

        chunks = _split_into_chunks(header, pair_lines, tail)

        # Persist the exact summary (and per-chunk progress) BEFORE sending so a
        # network outage — even across a restart — resumes the same publish
        # instead of recomputing pairs or duplicating already-sent chunks.
        db.save_pending_publish(cycle_number, chunks, [list(p) for p in pairs],
                                next_chunk=0, attempts=0, next_retry_in=0)
        await self._publish_pending(cycle_number)

        # Registration is closed either way: drop the stale join poll and prune.
        own = db.get_cycle_with_message_id(cycle_number)
        if own and own.get("start_message_id"):
            try:
                await get_bot_instance().delete_message(
                    chat_id=CHAT_ID, message_id=own["start_message_id"]
                )
                print(f"[SCHEDULER] Removed join poll (cycle #{cycle_number}, msg id={own['start_message_id']})")
            except Exception as e:
                print(f"[SCHEDULER] Failed to remove join poll msg {own['start_message_id']}: {e}")
            db.set_start_message_id(cycle_number, None)

        db.cleanup_old_pairs()

    async def _publish_pending(self, cycle_number: int):
        """Drive a stored pair-summary publish from its recorded progress.

        Sends remaining chunks with an in-process retry; on persistent failure
        stores a backoff so the periodic tick (and a restart) resume it later.
        Only when every chunk is delivered are pairs recorded and the cycle
        marked published — so a half-published summary never locks the cycle."""
        from bot import CHAT_ID, get_bot_instance, chat_kwargs
        from storage import Database
        db = Database()
        pending = db.get_pending_publish(cycle_number)
        if not pending:
            return
        chunks, pairs = pending["chunks"], pending["pairs"]
        next_chunk, attempts = pending["next_chunk"], pending["attempts"]

        async def _send_once(text):
            for parse_mode in ("Markdown", None):
                try:
                    await get_bot_instance().send_message(
                        chat_id=CHAT_ID, text=text, parse_mode=parse_mode, **chat_kwargs()
                    )
                    return True
                except Exception as e:
                    print(f"[SCHEDULER] Error publishing chunk (parse_mode={parse_mode}): {e}")
            return False

        while next_chunk < len(chunks):
            sent = False
            for delay in (0, 3, 10, 30):
                if delay:
                    await asyncio.sleep(delay)
                if await _send_once(chunks[next_chunk]):
                    sent = True
                    break
            if not sent:
                attempts += 1
                backoff = min(60 * (2 ** (attempts - 1)), 1800)  # 60s..30min
                db.save_pending_publish(cycle_number, chunks, [list(p) for p in pairs],
                                        next_chunk=next_chunk, attempts=attempts,
                                        next_retry_in=backoff, kind=pending["kind"])
                audit_log("pairing_publish_pending", cycle=cycle_number, kind=pending["kind"],
                          chunk=next_chunk, total=len(chunks), attempts=attempts, retry_in=backoff)
                return
            next_chunk += 1
            db.save_pending_publish(cycle_number, chunks, [list(p) for p in pairs],
                                    next_chunk=next_chunk, attempts=attempts, next_retry_in=0,
                                    kind=pending["kind"])

        if pending["kind"] == "notenough":
            # Only close the cycle after the 'no pair / empty' notice landed,
            # so no one presses a stale button into a completed cycle unseen.
            db.set_cycle_status(cycle_number, "completed")
            db.set_entry_status(cycle_number, "completed")
            own = db.get_cycle_with_message_id(cycle_number)
            if own and own.get("start_message_id"):
                try:
                    await get_bot_instance().delete_message(
                        chat_id=CHAT_ID, message_id=own["start_message_id"]
                    )
                except Exception as e:
                    print(f"[SCHEDULER] Failed to remove join poll msg {own['start_message_id']}: {e}")
                db.set_start_message_id(cycle_number, None)
            db.delete_pending_publish(cycle_number)
            db.cleanup_old_pairs()
            audit_log("pairing_too_few_published", cycle=cycle_number)
            return

        for (a, b) in pairs:
            db.add_pair(cycle_number, a, b)
        db.set_cycle_status(cycle_number, "published")
        db.set_entry_status(cycle_number, "published")
        db.delete_pending_publish(cycle_number)
        audit_log("pairing_published", cycle=cycle_number, pairs=len(pairs))
        await self._schedule_next_cycle(cycle_number)

    async def _retry_due_publishes(self):
        """Periodic tick: re-drive any pair-summary publish whose backoff elapsed."""
        from storage import Database
        db = Database()
        for cycle_number in db.get_due_pending_publishes():
            await self._publish_pending(cycle_number)

    async def _schedule_next_cycle(self, cycle_number: int):
        """Sliding-window extension for a repeating series.

        When a series member publishes, create the next independent, fully
        numbered cycle one repeat interval later (same registration→pairs gap).
        Each cycle is an ordinary standalone row, so numbering is monotonic and
        deleting one never affects others. The series only keeps extending while
        its series_enabled flag is 1; /stop <N> sets it to 0, which halts the
        window without touching any history.
        """
        from storage import Database

        db = Database()
        cur = db.get_entry(cycle_number)
        if not cur:
            return
        repeat = cur.get("repeat_interval_days") or 0
        if repeat <= 0:
            return  # single cycle: no window, nothing to extend
        if not cur.get("series_id") or not cur.get("series_enabled", 1):
            print(f"[SCHEDULER] Series stopped/off; not extending after #{cycle_number}")
            return

        series_id = cur["series_id"]
        # Don't create a duplicate while a future series member already exists.
        if any(
            e["cycle_number"] > cycle_number
            for e in db.get_series_entries(series_id)
            if e["status"] in ("upcoming", "active")
        ):
            print(f"[SCHEDULER] Future series cycle already scheduled; not extending after #{cycle_number}")
            return

        try:
            join_dt = _parse_dt(cur["join_start"]) + timedelta(days=repeat)
            pairs_dt = _parse_dt(cur["pairs_time"]) + timedelta(days=repeat)
        except ValueError:
            print(f"[SCHEDULER] Cannot extend series after #{cycle_number}: bad dates")
            return

        # Keep the registration→pairs gap valid and never schedule in the past.
        join_dt, pairs_dt = self._advance_schedule(join_dt, pairs_dt, repeat)
        if pairs_dt <= join_dt:
            print(f"[SCHEDULER] Skipping series extension for #{cycle_number}: non-increasing dates")
            return

        # Don't overlap another (unrelated) active/upcoming cycle.
        clash = db.has_time_overlap(join_dt, pairs_dt)
        if clash:
            print(f"[SCHEDULER] Series extension for #{cycle_number} overlaps #{clash['cycle_number']}; "
                  f"not auto-creating — resolve overlap and re-enable if needed")
            return

        next_cnr = db.next_cycle_number()
        jfmt = join_dt.strftime("%d.%m.%Y %H:%M")
        pfmt = pairs_dt.strftime("%d.%m.%Y %H:%M")
        if not db.add_schedule_entry(next_cnr, jfmt, pfmt, repeat, series_id=series_id, series_enabled=1):
            print(f"[SCHEDULER] Next cycle #{next_cnr} already exists; not extending")
            return

        await self.add_job_for_cycle(next_cnr, jfmt, pfmt, repeat)
        print(f"[SCHEDULER] Sliding-window created next series cycle #{next_cnr} (start {jfmt}, pairs {pfmt})")

    def _advance_schedule(self, join_dt, pairs_dt, repeat_days, now=None):
        if now is None:
            now = datetime.now()
        if repeat_days <= 0:
            return join_dt, pairs_dt
        while join_dt < now:
            join_dt += timedelta(days=repeat_days)
            pairs_dt += timedelta(days=repeat_days)
        return join_dt, pairs_dt

    def _job_exists(self, job_id: str) -> bool:
        """Check if a specific job ID already exists."""
        return any(j.id == job_id for j in self.scheduler.get_jobs())

    def _rearm_job(self, job_id: str, func, cycle_number: int, run_date):
        """Replace a one-shot job's trigger with a fresh DateTrigger at run_date.

        A DateTrigger job that has already fired is removed from the store by
        APScheduler before its coroutine body runs, so reschedule_job() fails.
        Drop any leftover and re-add as a single-shot with no misfire grace so a
        guarded early fire simply waits until the real time."""
        try:
            self.scheduler.remove_job(job_id)
        except Exception:
            pass
        self.scheduler.add_job(
            func=func,
            trigger=DateTrigger(run_date=run_date),
            id=job_id,
            args=[cycle_number],
            misfire_grace_time=1,
        )

    async def add_job_for_cycle(self, cycle_number: int, join_start: str, pairs_time: str, repeat_days: int, add_start: bool = True, advance: bool = True):
        """Add jobs for a new schedule entry.

        add_start=False: skip the start (registration-open) job — used when
        restoring an already-active cycle on restart, where registration has
        already opened and must not be re-opened.
        advance=False: do not roll past dates forward — for an already-open
        cycle we must keep its current registration window instead of skipping
        it to the next repeat interval.
        """
        from storage import Database

        db = Database()
        try:
            join_dt = _parse_dt(join_start)
            pairs_dt = _parse_dt(pairs_time)
        except ValueError:
            print(f"[SCHEDULER] Invalid date format for cycle #{cycle_number}")
            return False

        if advance:
            adv_join, adv_pairs = self._advance_schedule(join_dt, pairs_dt, repeat_days)
            if (adv_join, adv_pairs) != (join_dt, pairs_dt):
                jfmt = adv_join.strftime("%d.%m.%Y %H:%M")
                pfmt = adv_pairs.strftime("%d.%m.%Y %H:%M")
                db.update_schedule_entry(cycle_number, join_start=jfmt, pairs_time=pfmt)
                print(f"[SCHEDULER] Persisted advanced dates for cycle #{cycle_number}: start {jfmt}, pairs {pfmt}")
                join_dt, pairs_dt = adv_join, adv_pairs

        start_job_id = f"start_{cycle_number}"
        pair_job_id = f"pairing_{cycle_number}"

        # Create cycles table entry if needed
        conn = db._get_connection()
        cur = conn.execute("SELECT cycle_number FROM cycles WHERE cycle_number=?", (cycle_number,))
        if not cur.fetchone():
            conn.execute(
                "INSERT INTO cycles (cycle_number, status) VALUES (?, 'pending')",
                (cycle_number,),
            )
            conn.commit()
        conn.close()

        if add_start and not self._job_exists(start_job_id):
            self.scheduler.add_job(
                func=self.send_start_message,
                trigger=DateTrigger(run_date=join_dt),
                id=start_job_id,
                args=[cycle_number],
                misfire_grace_time=_MISFIRE_GRACE,
            )
            print(f"[SCHEDULER] Added start job for cycle #{cycle_number}: {join_dt}")
            audit_log("job_added", cycle=cycle_number, job=start_job_id,
                      run_date=join_dt.isoformat(), in_past=join_dt <= datetime.now())
        elif not add_start:
            print(f"[SCHEDULER] Skipped start job for active cycle #{cycle_number}")
        else:
            print(f"[SCHEDULER] Start job for cycle #{cycle_number} already exists")

        if not self._job_exists(pair_job_id):
            self.scheduler.add_job(
                func=self.execute_pairing,
                trigger=DateTrigger(run_date=pairs_dt),
                id=pair_job_id,
                args=[cycle_number],
                misfire_grace_time=_MISFIRE_GRACE,
            )
            print(f"[SCHEDULER] Added pairing job for cycle #{cycle_number}: {pairs_dt}")
            audit_log("job_added", cycle=cycle_number, job=pair_job_id,
                      run_date=pairs_dt.isoformat(), in_past=pairs_dt <= datetime.now())
        else:
            print(f"[SCHEDULER] Pairing job for cycle #{cycle_number} already exists")

        return True

    async def pause(self) -> int:
        """Disable the bot: remove every scheduled job but keep all DB rows.
        Returns the number of jobs removed. State is persisted so a process or
        container restart does not silently re-enable the bot."""
        from storage import Database
        db = Database()
        jobs = list(self.scheduler.get_jobs()) if self.scheduler else []
        count = 0
        for job in jobs:
            try:
                self.scheduler.remove_job(job.id)
                count += 1
            except Exception:
                pass
        db.set_setting("bot_enabled", "false")
        print(f"[SCHEDULER] Paused: removed {count} jobs, schedule rows kept in DB")
        return count

    async def resume(self) -> bool:
        """Re-enable the bot: persist the flag and rebuild all jobs from the DB."""
        from storage import Database
        db = Database()
        db.set_setting("bot_enabled", "true")
        await self.resync_jobs()
        return True

    @staticmethod
    def is_enabled() -> bool:
        from storage import Database
        return Database().get_setting("bot_enabled", "true").lower() != "false"

    async def remove_job_for_cycle(self, cycle_number: int):
        """Remove all jobs for a given cycle."""
        start_job_id = f"start_{cycle_number}"
        pair_job_id = f"pairing_{cycle_number}"

        removed = []
        for job_id in [start_job_id, pair_job_id]:
            try:
                self.scheduler.remove_job(job_id)
                removed.append(job_id)
            except Exception:
                pass

        if removed:
            print(f"[SCHEDULER] Removed jobs for cycle #{cycle_number}: {removed}")

    async def update_job_for_cycle(self, cycle_number: int, join_start: str | None, pairs_time: str | None, repeat_days: int | None):
        """Update an existing job with new dates."""
        from storage import Database
        from apscheduler.triggers.date import DateTrigger

        db = Database()
        entry = db.get_all_entries()
        matching = [e for e in entry if e["cycle_number"] == cycle_number]
        if not matching:
            print(f"[SCHEDULER] No entry found for cycle #{cycle_number}")
            return False

        entry = matching[0]

        # Use provided values or keep existing
        new_join = join_start or entry["join_start"]
        new_pairs = pairs_time or entry["pairs_time"]
        new_repeat = repeat_days if repeat_days is not None else entry["repeat_interval_days"]

        try:
            join_dt = _parse_dt(new_join)
            pairs_dt = _parse_dt(new_pairs)
        except ValueError:
            print(f"[SCHEDULER] Invalid date format for cycle #{cycle_number}")
            return False

        join_dt, pairs_dt = self._advance_schedule(join_dt, pairs_dt, new_repeat)

        start_job_id = f"start_{cycle_number}"
        pair_job_id = f"pairing_{cycle_number}"

        updated = False

        if self._job_exists(start_job_id):
            try:
                self.scheduler.reschedule_job(
                    start_job_id, trigger=DateTrigger(run_date=join_dt)
                )
                updated = True
                print(f"[SCHEDULER] Updated start time for cycle #{cycle_number} to {join_dt}")
            except Exception as e:
                print(f"[SCHEDULER] Failed to reschedule start job: {e}")
        else:
            print(f"[SCHEDULER] No start job to reschedule for cycle #{cycle_number} (registration may be open)")

        if self._job_exists(pair_job_id):
            try:
                self.scheduler.reschedule_job(
                    pair_job_id, trigger=DateTrigger(run_date=pairs_dt)
                )
                updated = True
                print(f"[SCHEDULER] Updated pairing time for cycle #{cycle_number} to {pairs_dt}")
            except Exception as e:
                print(f"[SCHEDULER] Failed to reschedule pairing job: {e}")
        else:
            print(f"[SCHEDULER] No pairing job to reschedule for cycle #{cycle_number}")

        return updated

    async def resync_jobs(self):
        """Sync all scheduled jobs with DB entries. Remove missing, add missing."""
        from storage import Database
        db = Database()

        if not self.is_enabled():
            for job in list(self.scheduler.get_jobs()):
                try:
                    self.scheduler.remove_job(job.id)
                except Exception:
                    pass
            print("[SCHEDULER] Paused: no jobs scheduled (use /enable to resume)")
            return

        entries = db.get_all_entries()
        current_jobs = self.scheduler.get_jobs()

        active_job_ids = {job.id for job in current_jobs} if current_jobs else set()
        desired_job_ids = set()

        for entry in entries:
            cn = entry["cycle_number"]
            status = entry["status"]

            if status == "upcoming":
                desired_job_ids.add(f"start_{cn}")
                desired_job_ids.add(f"pairing_{cn}")
            elif status == "active":
                desired_job_ids.add(f"pairing_{cn}")
            elif status in ("published", "completed"):
                continue

        # Remove jobs that shouldn't exist
        to_remove = active_job_ids - desired_job_ids
        for job_id in to_remove:
            try:
                self.scheduler.remove_job(job_id)
                print(f"[SCHEDULER] Synced out removed job: {job_id}")
            except Exception:
                pass

        # Add jobs that are missing
        for entry in entries:
            cn = entry["cycle_number"]
            if entry["status"] == "active":
                await self.add_job_for_cycle(
                    cn, entry["join_start"], entry["pairs_time"],
                    entry["repeat_interval_days"], add_start=False, advance=False,
                )
            elif entry["status"] == "upcoming":
                await self.add_job_for_cycle(cn, entry["join_start"], entry["pairs_time"], entry["repeat_interval_days"])

        active_jobs = [j.id for j in self.scheduler.get_jobs()]
        print(f"[SCHEDULER] Synced jobs ({len(entries)} entries, {len(active_jobs)} jobs): {active_jobs}")

    async def start(self):
        global _active_scheduler
        _active_scheduler = self
        await self.restart()

    async def restart(self):
        """Full restart of the scheduler with all entries synced."""
        old_sched = self.scheduler
        if old_sched and old_sched.running:
            old_sched.shutdown(wait=False)

        self.scheduler = AsyncIOScheduler()

        sched_cfg = await self.load_old_schedule()
        has_old = False
        if sched_cfg:
            print("[SCHEDULER] Loaded legacy single-row schedule")

        from storage import Database
        db = Database()
        entries = db.get_incomplete_entries()
        paused = not self.is_enabled()

        if paused:
            print("[SCHEDULER] Bot is paused (/disable): schedule loaded, no jobs scheduled. Use /enable to resume.")

        if not entries and not sched_cfg:
            print("[SCHEDULER] No schedule found in DB.")

        # If no entries yet, create from old schedule row
        elif not entries and sched_cfg:
            next_cnr = db.next_cycle_number()
            repeat = sched_cfg.get("repeat_interval_days", 7)
            join_dt, pairs_dt = self._advance_schedule(
                _parse_dt(sched_cfg["join_start"]),
                _parse_dt(sched_cfg["pairs_time"]),
                repeat
            )
            db.add_schedule_entry(next_cnr, sched_cfg["join_start"], sched_cfg["pairs_time"], repeat)
            entries = [{
                "cycle_number": next_cnr,
                "join_start": sched_cfg["join_start"],
                "pairs_time": sched_cfg["pairs_time"],
                "repeat_interval_days": repeat,
                "status": "upcoming"
            }]
            if not paused:
                await self.add_job_for_cycle(
                    next_cnr, sched_cfg["join_start"], sched_cfg["pairs_time"], repeat
                )
            print(f"[SCHEDULER] Created entry #{next_cnr} from old schedule")
        else:
            for entry in entries:
                if entry["status"] == "active":
                    # Registration already open: restore only the pairing job,
                    # keep the current window (no advance), never re-open start.
                    if not paused:
                        await self.add_job_for_cycle(
                            entry["cycle_number"],
                            entry["join_start"],
                            entry["pairs_time"],
                            entry["repeat_interval_days"],
                            add_start=False,
                            advance=False,
                        )
                else:
                    if not paused:
                        # advance=False: a series cycle's dates are fixed on
                        # its grid — rolling them forward here drifted whole
                        # series by +N intervals after long outages. Past-dated
                        # triggers are handled by _catch_up_missed instead.
                        await self.add_job_for_cycle(
                            entry["cycle_number"],
                            entry["join_start"],
                            entry["pairs_time"],
                            entry["repeat_interval_days"],
                            advance=False,
                        )

        # Always start the scheduler, even with zero jobs, so that later
        # /schedule calls can register jobs into a running scheduler.
        self.scheduler.add_listener(self._on_job_missed, EVENT_JOB_MISSED)
        self.scheduler.start()
        if not paused:
            # Periodically resume any pair-summary publish that failed earlier
            # due to a network outage (also covers a restart during the outage).
            if not any(j.id == "pairing_publish_retry" for j in self.scheduler.get_jobs()):
                self.scheduler.add_job(
                    func=self._retry_due_publishes,
                    trigger=IntervalTrigger(minutes=1),
                    id="pairing_publish_retry",
                    misfire_grace_time=_MISFIRE_GRACE,
                )
        jobs = [j.id for j in self.scheduler.get_jobs()]
        print(f"[SCHEDULER] Started with {len(entries) if entries else 0} entries, {len(jobs)} jobs: {jobs}")

        if not paused:
            await self._catch_up_missed()
        await self._sweep_orphan_polls()
        await self._retry_due_publishes()

    async def _catch_up_missed(self):
        """Recover triggers whose window elapsed while the process was down.

        Without this, APScheduler drops past-dated one-shot jobs (misfire) and
        a series silently stalls: a missed pairing never runs, so the sliding
        window never advances. We instead run the missed action now, keeping the
        series on its original grid (next cycles derive from the stored dates).

        Only triggers whose delay exceeds misfire_grace_time are recovered here:
        anything still inside the grace window APScheduler fires by itself, and
        touching both paths would duplicate the poll/pairs message."""
        from storage import Database
        db = Database()
        now = datetime.now()
        for entry in db.get_incomplete_entries():
            cn = entry["cycle_number"]
            try:
                join_dt = _parse_dt(entry["join_start"])
                pairs_dt = _parse_dt(entry["pairs_time"])
            except (ValueError, KeyError):
                continue

            pairs_expired = (now - pairs_dt).total_seconds() > _MISFIRE_GRACE
            join_expired = (now - join_dt).total_seconds() > _MISFIRE_GRACE

            if entry["status"] == "active":
                # Registration opened but the pairing trigger was dropped while
                # we were down. Recover it (resuming an in-flight publish if one
                # was already stored before the outage).
                if pairs_expired:
                    print(f"[SCHEDULER] Catch-up: running lost pairing for active cycle #{cn} "
                          f"(was due {entry['pairs_time']})")
                    audit_log("catch_up_pairing", cycle=cn, was_due=entry["pairs_time"])
                    await self._drop_job(f"pairing_{cn}")
                    await self._drop_job(f"start_{cn}")
                    await self._publish_and_close_or_pair(cn)
            elif entry["status"] == "upcoming":
                if join_expired and not pairs_expired:
                    # Registration window partially elapsed but pairs are still
                    # ahead: open the poll late so people can still join, and
                    # keep the (future) pairing trigger untouched.
                    print(f"[SCHEDULER] Catch-up: opening late registration for cycle #{cn} "
                          f"(start was {entry['join_start']}, pairs at {entry['pairs_time']})")
                    audit_log("catch_up_start", cycle=cn, was_due=entry["join_start"])
                    await self._drop_job(f"start_{cn}")
                    await self.send_start_message(cn)
                elif pairs_expired:
                    # Both windows gone while offline: pair whoever managed to
                    # register and close the cycle properly.
                    print(f"[SCHEDULER] Catch-up: pairing overdue cycle #{cn} "
                          f"(pairs were due {entry['pairs_time']})")
                    audit_log("catch_up_pairing_overdue", cycle=cn, was_due=entry["pairs_time"])
                    await self._drop_job(f"start_{cn}")
                    await self._drop_job(f"pairing_{cn}")
                    await self._publish_and_close_or_pair(cn)

    async def _drop_job(self, job_id: str):
        try:
            if self.scheduler and self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
        except Exception:
            pass

    async def _publish_and_close_or_pair(self, cycle_number: int):
        """Run pairing recovery: resume an in-flight publish if one exists,
        otherwise compute and publish pairs normally."""
        from storage import Database
        db = Database()
        if db.get_pending_publish(cycle_number):
            await self._publish_pending(cycle_number)
        else:
            await self.execute_pairing(cycle_number)

    async def _sweep_orphan_polls(self):
        """Delete join polls left in the chat by cycles that already
        completed/published but still hold a start_message_id (legacy bug or a
        crash mid-publish). Otherwise pressing their stale button wrongly
        answers 'Цикл уже завершён'."""
        from storage import Database
        db = Database()
        try:
            from bot import CHAT_ID, get_bot_instance
            bot = get_bot_instance()
        except Exception:
            return
        for orphan in db.get_orphaned_start_messages():
            try:
                await bot.delete_message(chat_id=CHAT_ID, message_id=orphan["start_message_id"])
                print(f"[SCHEDULER] Swept orphan join poll cycle #{orphan['cycle_number']}")
            except Exception as e:
                print(f"[SCHEDULER] Could not sweep orphan poll cycle #{orphan['cycle_number']}: {e}")
            db.set_start_message_id(orphan["cycle_number"], None)

    def _on_job_missed(self, event):
        """A trigger's window elapsed without firing — never silent."""
        job_id = getattr(event, "job_id", None) or "?"
        # Misfire events are JobSubmissionEvent with scheduled_run_times (list);
        # other event types may carry a single scheduled_run_time.
        run_time = getattr(event, "scheduled_run_time", None)
        if run_time is None:
            run_times = getattr(event, "scheduled_run_times", None)
            if run_times:
                run_time = run_times[0]
        try:
            missed_by = datetime.now().astimezone() - run_time
            window = f"просрочено на {missed_by}"
        except Exception:
            window = f"запланировано на {run_time}"
        print(f"[SCHEDULER] MISSED job {job_id}: {window}. The job was dropped.")

        async def notify():
            try:
                from bot import CHAT_ID, get_bot_instance, _get_admin_ids
                from storage import Database
                bot = get_bot_instance()
                admin_ids = await _get_admin_ids(bot)
                if bot.id in admin_ids:
                    admin_ids = {i for i in admin_ids if i != bot.id}

                db = Database()
                entry, cycle_num, kind = _missed_job_context(db, job_id)
                text = _missed_alert_text(job_id, kind, cycle_num, entry, window)

                for admin_id in admin_ids:
                    try:
                        await bot.send_message(chat_id=admin_id, text=text)
                    except Exception as e:
                        print(f"[SCHEDULER] Failed to DM admin {admin_id}: {e}")
            except Exception as e:
                print(f"[SCHEDULER] Failed to notify admins about missed job: {e}")

        import asyncio
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(notify())
        except RuntimeError:
            print("[SCHEDULER] No running loop to notify about missed job")

    async def load_old_schedule(self):
        from storage import Database
        db = Database()
        conn = db._get_connection()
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

    def shutdown(self):
        if self.scheduler:
            self.scheduler.shutdown(wait=False)
