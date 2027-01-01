"""Audiobook download queue (#539).

The Libby engine runs ONE audiobook job at a time and answers a second request with the
running job's state (HTTP 200), so that request used to vanish. Requests that find the
engine busy wait here, first come first served, as JSON in user_settings (survives a
restart, no migration). ``run_loop`` starts the next one when the engine is free.
"""

import asyncio
import json
import logging
import threading
from datetime import datetime, timedelta
from typing import Optional

from ..database import SessionLocal
from .event_log_service import log_event
from .libby_autofulfill_service import _get_json, _set

logger = logging.getLogger(__name__)

SETTING_QUEUE = "libby_audiobook_queue"
TICK_SECONDS = 10.0
# Ticks to let a finished job's watcher log its outcome before the next job replaces the
# engine's single status. Bounded, so a stuck watcher can't block the queue.
WATCHER_GRACE_TICKS = 3
GIVE_UP_AFTER = timedelta(hours=24)

_LOCK = threading.Lock()


def jobs() -> list:
    db = SessionLocal()
    try:
        return _get_json(db, SETTING_QUEUE, [])
    finally:
        db.close()


def enqueue(job: dict) -> tuple:
    """Add a job unless its title already waits. Returns (position from 1, title of the
    queued job just ahead or None, added)."""
    with _LOCK:
        db = SessionLocal()
        try:
            queue = _get_json(db, SETTING_QUEUE, [])
            ids = [j["title_id"] for j in queue]
            added = job["title_id"] not in ids
            if added:
                queue.append({**job, "queued_at": datetime.utcnow().isoformat()})
                ids.append(job["title_id"])
                _set(db, SETTING_QUEUE, json.dumps(queue))
            i = ids.index(job["title_id"])
            return i + 1, (queue[i - 1].get("title") if i else None), added
        finally:
            db.close()


def remove(title_id: str) -> bool:
    with _LOCK:
        db = SessionLocal()
        try:
            queue = _get_json(db, SETTING_QUEUE, [])
            keep = [j for j in queue if j["title_id"] != str(title_id)]
            if len(keep) == len(queue):
                return False
            _set(db, SETTING_QUEUE, json.dumps(keep))
            return True
        finally:
            db.close()


def _expired(job: dict) -> bool:
    try:
        return datetime.utcnow() - datetime.fromisoformat(job["queued_at"]) > GIVE_UP_AFTER
    except (KeyError, ValueError, TypeError):
        return False


async def tick(idle: int = 0) -> int:
    """Start the next queued job if the engine is free. ``idle`` counts ticks spent waiting
    for the previous job's watcher; returns its new value."""
    from ..routes import libby

    queue = await asyncio.to_thread(jobs)
    if not queue:
        return 0
    job = queue[0]
    tid = job["title_id"]
    status: Optional[dict] = await libby.audiobook_engine_status()
    active = bool(status and status.get("active"))
    if active and str(status.get("title_id") or "") == tid:
        # Ours is already running: an earlier start reply was lost.
        await asyncio.to_thread(remove, tid)
        libby.audiobook_started(job)
        return 0
    if _expired(job):
        await asyncio.to_thread(remove, tid)
        error = "Gave up after waiting 24 hours for its turn on the Libby engine"
        libby.audiobook_finished(tid, "error", f"Download failed: {error}")
        log_event("libby", "audiobook_download_failed", level="error", title=job.get("title") or "",
                  detail={"title_id": tid, "manual": True, "phase": "queued",
                          "card_id": job.get("card_id") or "", "error": error})
        return 0
    if active:
        return 0
    if status is not None:
        if libby.audio_watchers and idle < WATCHER_GRACE_TICKS:
            return idle + 1
        outcome, _ = await libby.launch_audiobook(job)
        if outcome in ("started", "failed"):
            await asyncio.to_thread(remove, tid)
            return 0
    return 0


async def run_loop() -> None:
    idle = 0
    while True:
        try:
            idle = await tick(idle)
        except Exception as exc:
            logger.warning("audiobook queue tick failed: %s", exc)
        await asyncio.sleep(TICK_SECONDS)
