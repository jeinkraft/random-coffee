import os
import sys
import fcntl
import time as _time
import signal as signal_module

# Fix SSL on pip-installed Python (macOS)
try:
    import certifi
    os.environ["SSL_CERT_FILE"] = certifi.where()
except ImportError:
    pass


def _apply_timezone():
    """Honour TZ from .env for naive datetime.now() / the scheduler."""
    tz = os.getenv("TZ")
    if tz:
        os.environ["TZ"] = tz
        _time.tzset()


class GracefulShutdown(Exception):
    pass


def _handle_graceful_shutdown(signum, frame):
    raise GracefulShutdown("SIGTERM received")


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("\"", "'"):
        return value[1:-1].strip()
    return value


def load_env_file(filename=".env"):
    if not os.path.exists(filename):
        return False
    with open(filename) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                key, value = line.split("=", 1)
                os.environ[key.strip()] = _strip_quotes(value)
    return True


_PID_FILE = ".bot.pid"
_pid_fd = None


def _try_acquire_lock():
    """Acquire the pidfile lock via flock and record our pid.

    We never send SIGTERM to whatever pid is in the file: that pid may have
    been recycled to an unrelated process, and once flock gives us the lock the
    previous holder is already gone anyway. flock is the sole single-instance
    mechanism — if another live instance holds it, we exit instead of clobbering.
    """
    global _pid_fd
    _pid_fd = open(_PID_FILE, "a+")
    try:
        fcntl.flock(_pid_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except IOError:
        _pid_fd.close()
        _pid_fd = None
        print("[MAIN] ERROR: Another bot instance is already running.", flush=True)
        return False

    _pid_fd.seek(0)
    _pid_fd.truncate()
    _pid_fd.write(str(os.getpid()))
    _pid_fd.flush()
    return True


def _release_lock():
    global _pid_fd
    if _pid_fd:
        try:
            fcntl.flock(_pid_fd, fcntl.LOCK_UN)
            _pid_fd.close()
            os.remove(_PID_FILE)
        except OSError:
            pass
        _pid_fd = None


async def main():
    load_env_file(".env")
    _apply_timezone()

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("CHAT_ID")

    if not bot_token or not chat_id:
        print("ERROR: Set TELEGRAM_BOT_TOKEN and CHAT_ID in .env file", flush=True)
        sys.exit(1)

    print(f"OK Token loaded", flush=True)
    print(f"OK Chat ID: {chat_id}", flush=True)

    import bot
    bot.setup(bot_token, chat_id)

    await bot.resolve_chat_id()

    from storage import Database
    db = Database()
    db.initialize()

    from scheduler import CycleScheduler
    sched = CycleScheduler()
    await sched.start()

    print("Starting long poll...", flush=True)
    try:
        await bot.dp.start_polling(bot.get_bot_instance())
    except Exception as e:
        print(f"POLLING ERROR: {e}", flush=True)
        raise


if __name__ == "__main__":
    import asyncio

    try:
        if not _try_acquire_lock():
            sys.exit(1)

        signal_module.signal(signal_module.SIGTERM, _handle_graceful_shutdown)

        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nBot stopped.", flush=True)
    except GracefulShutdown:
        print("\nBot stopped (SIGTERM).", flush=True)
    except Exception as e:
        print(f"FATAL ERROR: {e}", flush=True)
        sys.exit(1)
    finally:
        _release_lock()
