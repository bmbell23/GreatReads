"""Look for a better library for each Libby hold, and say so (#544).

A few times a day every hold is searched across the cards. A find is a card that could
really take the book over: it has it now, or its wait is at least ``MIN_DAYS_SAVED`` days
shorter. Finds show on the Holds page, and new ones go to #greatreads as one message per
check. This only looks: moving the hold stays a tap in Compare libraries.
"""

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta

from . import wishlist_acquire_service as wa
from .event_log_service import log_event

logger = logging.getLogger(__name__)

SETTING_STATE = "libby_hold_watch"       # JSON {at, finds: {key: find}, told: {key: {card_id, available, at}}}
CHECK_HOURS = float(os.environ.get("LIBBY_HOLD_WATCH_HOURS", "6"))
MIN_DAYS_SAVED = int(os.environ.get("LIBBY_HOLD_WATCH_MIN_DAYS", "7"))
TELL_AGAIN_DAYS = 14                     # waits wobble: the same find is news once a fortnight
PAUSE_S = 1.0                            # between searches: each one asks every library

_LOCK = threading.Lock()


def key(hold: dict) -> str:
    return f"{hold.get('id')}|{hold.get('cardId')}"


def load_state(db) -> dict:
    from ..models.user_settings import UserSettings
    s = db.query(UserSettings).filter(UserSettings.setting_key == SETTING_STATE).first()
    try:
        state = json.loads(s.setting_value) if s and s.setting_value else {}
    except ValueError:
        state = {}
    return {"at": state.get("at"), "finds": state.get("finds") or {}, "told": state.get("told") or {}}


def _save_state(db, state: dict) -> None:
    from ..models.user_settings import UserSettings
    s = db.query(UserSettings).filter(UserSettings.setting_key == SETTING_STATE).first()
    if s:
        s.setting_value = json.dumps(state)
    else:
        db.add(UserSettings(setting_key=SETTING_STATE, setting_value=json.dumps(state)))
    db.commit()


def better_library(hold: dict, rows: list, cards: dict) -> dict | None:
    """The best other card for this hold, or None. ``cards`` is cardId -> usage
    (``_card_usage`` plus ``login``). A card that could not finish the job is not a find:
    expired, no login (ebooks), not harvestable (audiobooks), or no free slot."""
    audio = hold.get("holdType") == "audiobook"
    here = cards.get(str(hold.get("cardId")), {}).get("name") or hold.get("libraryName")
    now_wait = wa._int(hold.get("estimatedWaitDays"))
    best = None
    for row in rows:
        ids = {str(row.get("id"))} | {str(l.get("titleId")) for l in row.get("libraries") or []}
        if str(hold.get("id")) not in ids and not wa._match_row(hold.get("title") or "", hold.get("author") or "", row):
            continue
        for lib in row.get("libraries") or []:
            cid = str(lib.get("cardId", ""))
            c = cards.get(cid)
            if not c or c["dead"] or c["name"] == here or not (c["harvest"] if audio else c["login"]):
                continue
            available = bool(lib.get("isAvailable"))
            used, limit = (c["loans"], c["loan_limit"]) if available else (c["holds"], c["hold_limit"])
            if limit is None or used >= limit:
                continue
            wait = 0 if available else wa._int(lib.get("estimatedWaitDays"))
            if not available and (wait is None or now_wait is None or now_wait - wait < MIN_DAYS_SAVED):
                continue
            if best is None or (not available, wait) < (not best["available"], best["wait_days"]):
                best = {"card_id": cid, "library": c["name"], "available": available, "wait_days": wait}
    return best


def _is_news(find: dict, told: dict | None, now: datetime) -> bool:
    if not told or told.get("card_id") != find["card_id"] or (find["available"] and not told.get("available")):
        return True
    return now - datetime.fromisoformat(told["at"]) >= timedelta(days=TELL_AGAIN_DAYS)


def _span(days) -> str:
    days = wa._int(days)
    if days is None:
        return "unknown"
    return f"{days} day{'' if days == 1 else 's'}" if days < 14 else f"{round(days / 7)} weeks"


def _line(hold: dict, find: dict) -> str:
    what = f"**{hold.get('title')}** ({hold.get('holdType') or 'ebook'})"
    wait = wa._int(hold.get("estimatedWaitDays"))
    was = f"your hold at {hold.get('libraryName')}" + (f" is about {_span(wait)} away" if wait is not None else "")
    if find["available"]:
        return f"{what}: available now at {find['library']}; {was}"
    return f"{what}: about {_span(find['wait_days'])} at {find['library']}; {was}"


def run_check(*, force: bool = False) -> dict:
    """Check every hold if the last check is old enough. Returns a summary."""
    from ..database import SessionLocal
    from .loan_reconcile_service import _owned
    if not _LOCK.acquire(blocking=False):
        return {"skipped": "already running"}
    try:
        now = datetime.utcnow()
        with SessionLocal() as db:
            state = load_state(db)
        if not force and state["at"] and now - datetime.fromisoformat(state["at"]) < timedelta(hours=CHECK_HOURS):
            return {"skipped": "checked recently"}
        raw, holds = wa._libby_cards(), wa._libby_holds()
        with SessionLocal() as db:   # already in the library: no library is a better one (#548)
            have = {key(h) for h in holds if _owned(db, h.get("title") or "", h.get("author") or "",
                                                    h.get("holdType") or "ebook") == "yes"}
        cards = wa._card_usage(raw, holds, [])
        for c in raw:
            cards[str(c.get("cardId", ""))]["login"] = bool(c.get("hasCredentials"))

        finds, told, lines, failed = {}, {}, [], 0
        for hold in holds:
            k = key(hold)
            if k in state["told"]:
                told[k] = state["told"][k]
            if hold.get("isAvailable") or k in have:
                continue
            try:
                rows = wa._libby_search(f"{hold.get('title') or ''} {hold.get('author') or ''}".strip(),
                                        hold.get("holdType") or "ebook")
            except Exception as exc:   # noqa: BLE001 — one bad search must not end the check
                failed += 1
                logger.warning("hold watch: search failed for %s: %s", hold.get("title"), exc)
                if k in state["finds"]:
                    finds[k] = state["finds"][k]
                continue
            finally:
                time.sleep(PAUSE_S)
            find = better_library(hold, rows, cards)
            if not find:
                continue
            finds[k] = find
            if _is_news(find, told.get(k), now):
                told[k] = {"card_id": find["card_id"], "available": find["available"], "at": now.isoformat()}
                lines.append((not find["available"], _line(hold, find)))
        with SessionLocal() as db:
            _save_state(db, {"at": now.isoformat(), "finds": finds, "told": told})
        if lines:
            lines = [text for _, text in sorted(lines, key=lambda x: x[0])]
            log_event("libby", "shorter_waits", detail={"count": len(lines), "lines": lines})
        return {"holds": len(holds), "finds": len(finds), "told": len(lines), "failed": failed}
    finally:
        _LOCK.release()
