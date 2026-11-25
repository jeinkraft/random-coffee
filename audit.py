import os
from datetime import datetime

_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_data")
_fh = None


def _resolve_path() -> str:
    # Follow DB_PATH so tests (and multi-instance setups) write next to their
    # own database instead of polluting the production audit log.
    db_path = os.getenv("DB_PATH")
    if db_path:
        d = os.path.dirname(os.path.abspath(db_path))
        stem = os.path.splitext(os.path.basename(db_path))[0]
        return os.path.join(d, f"{stem}.audit.log")
    return os.path.join(_DIR, "audit.log")


def _ensure():
    global _fh
    if _fh is None:
        path = _resolve_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _fh = open(path, "a", encoding="utf-8", buffering=1)
    return _fh


def log(action: str, **fields):
    """Append a structured, timestamped record of a user/system action to
    bot_data/audit.log and echo it to stdout, so every button press, command
    and scheduler trigger is reconstructable after the fact."""
    ts = datetime.now().astimezone().isoformat(timespec="seconds")
    parts = " ".join(f"{k}={v}" for k, v in fields.items() if v is not None)
    line = f"{ts} {action} {parts}".rstrip()
    print(f"[AUDIT] {line}", flush=True)
    try:
        _ensure().write(line + "\n")
    except Exception as e:
        print(f"[AUDIT] failed to write log line: {e}", flush=True)
