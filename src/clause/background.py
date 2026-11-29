"""Keep the local snapshot fresh without the user running anything: one background `clause sync --loop` per database.

`clause mcp` starts it when an agent connects (unless CLAUSE_AUTOSYNC=0) and it stops when the agent goes away.
A lock file next to the database makes sure only one loop ever syncs a given database, however many agents are open.
"""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

PARENT_ENV = "CLAUSE_EXIT_WITH_PID"  # the loop exits when this process (the MCP server) is gone
DEFAULT_INTERVAL = 300  # seconds between background re-syncs: gentle on the venues' public APIs
LOG_MAX_BYTES = 1_000_000


def interval() -> int:
    """Background re-sync interval: CLAUSE_SYNC_INTERVAL seconds (minimum 60), default 5 minutes. Bots that need
    rule edits within ~1 minute run `clause sync --loop` themselves (60 s by default)."""
    try:
        return max(60, int(os.environ.get("CLAUSE_SYNC_INTERVAL", DEFAULT_INTERVAL)))
    except ValueError:
        return DEFAULT_INTERVAL


def lock_path(db: Path) -> Path:
    return db.with_name(db.name + ".sync.lock")


def log_path(db: Path) -> Path:
    return db.with_name(db.name + ".sync.log")


def autosync_enabled() -> bool:
    return os.environ.get("CLAUSE_AUTOSYNC", "1").strip().lower() not in ("0", "false", "no", "off")


@contextmanager
def sync_lock(db: Path):
    """Hold the database's sync lock for the life of a sync loop. Yields False if another loop already holds it."""
    db.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path(db), "a+")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()


def running(db: Path) -> bool:
    """Is some process keeping this database fresh right now?"""
    if not lock_path(db).exists():
        return False
    with open(lock_path(db), "a+") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False


def start(db: Path) -> subprocess.Popen | None:
    """Start a background `clause sync --loop` for this database unless one is already running."""
    if running(db):
        return None
    db.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "CLAUSE_DB": str(db), PARENT_ENV: str(os.getpid())}
    lp = log_path(db)
    if lp.exists() and lp.stat().st_size > LOG_MAX_BYTES:  # errors only, and never more than ~1 MB
        lp.write_text("")
    log = open(lp, "a")
    try:
        return subprocess.Popen(  # events are in the database (clause changes / status); only errors are logged
            [sys.executable, "-m", "clause", "sync", "--loop", "--interval", str(interval())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log, env=env, start_new_session=True,
        )
    finally:
        log.close()  # the child keeps its own copy of the handle


def exit_with_parent(stop: threading.Event) -> None:
    """If started on behalf of a process (the MCP server), stop the loop once that process is gone."""
    pid = os.environ.get(PARENT_ENV)
    if not pid or not pid.isdigit():
        return

    def watch():
        while not stop.is_set():
            try:
                os.kill(int(pid), 0)
            except ProcessLookupError:
                stop.set()
                return
            except PermissionError:
                pass  # exists, owned by someone else
            time.sleep(5)

    threading.Thread(target=watch, name="clause-parent-watch", daemon=True).start()
