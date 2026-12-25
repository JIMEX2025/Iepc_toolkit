"""Keeps the app's small state files and the last send run safe inside contacts.db.

Nothing here changes how the app works. The JSON files in data/ (today's quota, warm-up step, test-email
status, DNS check, saved invitation) are still read and written exactly as before. Every time one is
written, a copy is also kept in the database. When the app starts:

  * a file that exists is copied into the database (so older installs get backed up automatically)
  * a file that is missing is restored from the database

So deleting data/*.json (or moving only contacts.db to another computer) no longer loses anything.

The same module stores the most recent send run (the queue, the log lines and the counters of the
"Send live" tab), so the page isn't empty after a restart.
"""

from __future__ import annotations

import importlib
import json
from datetime import datetime
from pathlib import Path

from pipeline import db

# key -> (module, attribute holding the file path). Looked up at call time, never cached.
FILES = {
    "quota": ("sender.engine", "QUOTA_PATH"),
    "state": ("sender.engine", "STATE_PATH"),
    "warmup": ("monitor.warmup", "STATE_PATH"),
    "dns": ("monitor.dns_check", "CACHE_PATH"),
    "invitation": ("agent.invitation", "INVITATION_PATH"),
}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- key/value
def kv_set(key: str, value: str) -> None:
    with db.session() as conn:
        conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value, _now()),
        )


def kv_get(key: str) -> str | None:
    with db.session() as conn:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------- file <-> database
def mirror_file(key: str, path) -> None:
    """Copy a state file into the database. Never raises: the file stays the primary store."""
    try:
        p = Path(path)
        if p.exists():
            kv_set(f"file:{key}", p.read_bytes().decode("utf-8"))
    except Exception:  # noqa: BLE001 - a backup problem must never stop an email from being sent
        pass


def sync_files_with_db() -> dict:
    """Run once at start-up. Returns {key: 'backed up' | 'restored' | 'nothing to do'}."""
    result: dict[str, str] = {}
    for key, (module, attr) in FILES.items():
        try:
            path = Path(getattr(importlib.import_module(module), attr))
            if path.exists():
                kv_set(f"file:{key}", path.read_bytes().decode("utf-8"))
                result[key] = "backed up"
                continue
            saved = kv_get(f"file:{key}")
            if saved is None:
                result[key] = "nothing to do"
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(saved.encode("utf-8"))
            result[key] = "restored"
        except Exception as e:  # noqa: BLE001
            result[key] = f"skipped ({str(e)[:80]})"
    return result


# ---------------------------------------------------------------- the last send run
def save_run(run_id: str, state: dict, complete: bool) -> None:
    """Store (or update) one send run. Called after every recipient and again when the run ends."""
    if not run_id:
        return
    with db.session() as conn:
        conn.execute(
            "INSERT INTO send_runs (run_id, updated_at, complete, data) VALUES (?,?,?,?) "
            "ON CONFLICT(run_id) DO UPDATE SET updated_at = excluded.updated_at, "
            "complete = excluded.complete, data = excluded.data",
            (run_id, _now(), 1 if complete else 0, json.dumps(state, default=str)),
        )


def load_last_run() -> dict | None:
    """The most recent stored run: {'state': {...}, 'complete': bool, 'updated_at': str} or None."""
    with db.session() as conn:
        row = conn.execute("SELECT data, complete, updated_at FROM send_runs ORDER BY updated_at DESC, rowid DESC LIMIT 1").fetchone()
    if not row:
        return None
    try:
        return {"state": json.loads(row[0]), "complete": bool(row[1]), "updated_at": row[2]}
    except ValueError:
        return None
