"""Keep Libby loans from getting stuck, and tell Brandon when one needs him (#403).

Runs inside every auto-fulfill pass, against what Libby really has on loan:
  * queue entries whose loan is gone are dropped (their return would fail forever);
  * a loan nobody tracks is adopted: already in the library -> queued for return;
    not there yet -> the download is tried again, MAX_TRIES times;
  * whatever still needs a person becomes a "needs you" item: listed on the Holds and
    Loans pages, and sent once to #greatreads with a mention.
  * a hold on a format that is provably in the library is cancelled (#548).
An unimported loan is never returned.
"""

import json
import logging
import os
import re
from datetime import date, datetime, timedelta

from .event_log_service import log_event

logger = logging.getLogger(__name__)

SETTING_LOANS = "libby_loan_watch"     # {"<title>|<card>": {first_seen, tries, last_try, error}}
SETTING_NEEDS = "libby_needs_you"      # {"items": [{key, title, text}], "told": {key: {at, seen}}}

GRACE = timedelta(minutes=30)          # a borrow in progress isn't an orphan yet
AUDIO_GRACE = timedelta(hours=24)      # audiobook downloads queue up and return themselves
RETRY_EVERY = timedelta(hours=6)
RETURN_FAILING = timedelta(hours=24)
FORGET_TOLD = timedelta(days=3)        # a problem that comes back after this is news again
REMIND_EVERY = timedelta(days=7)       # still unsolved (or the post got lost): say it again
MAX_TRIES = int(os.environ.get("LIBBY_LOAN_MAX_TRIES", "3"))
SETTING_KEEP = "libby_holds_keep"      # ["<title id>"] placed with "Hold anyway": never cancelled
MAX_CANCELS_PER_DAY = 10               # a matching bug must not be able to empty his holds
MAX_KICKS_PER_RUN = 2                  # each download can take minutes
EXPIRES_SOON_DAYS = 2
_GENERIC_SUBTITLE = re.compile(r":\s*an?\s+(\w+\s+)?(novel|novella|memoir)\s*$", re.I)


def _key(title_id, card_id) -> str:
    return f"{title_id}|{card_id}"


def _plain(title: str) -> frozenset:
    """Title words without a throwaway subtitle (': A Novel')."""
    from ..routes.libby import _tokens
    return _tokens(_GENERIC_SUBTITLE.sub("", title or ""))


def _owned(db, title: str, author: str, fmt: str) -> str | None:
    """"yes" when this very title is in the library in this format; "maybe" when only a
    near match is (owning Mistborn is not owning Mistborn: Secret History). Only "yes" may
    lead to a return: a false one would send back a book he doesn't have."""
    exact, near = _matches(db, title, author, fmt)
    return "yes" if exact else "maybe" if near else None


def _matches(db, title: str, author: str, fmt: str) -> tuple:
    """(books that are this very title, near matches) owned in this format."""
    from ..models.book import Book
    from ..models.inventory import Inventory
    from .wishlist_acquire_service import _match_row
    col = Inventory.owned_audio if fmt == "audiobook" else Inventory.owned_ebook
    near = [b for b in db.query(Book).join(Inventory, Inventory.book_id == Book.id).filter(col.is_(True)).all()
            if b.title and _match_row(title, author, {"title": b.title, "author": b.author})]
    return [b for b in near if _plain(b.title) == _plain(title)], near


def _calibre_serves(cal_id: str) -> bool:
    """Calibre hands over a real file for this book. Asked over HTTP because most of the
    library is links to the NAS, which this container can't see."""
    import httpx
    from ..ereader_api import CALIBRE_LIBRARY, CALIBRE_URL
    from .import_service import _ro_connect
    from ..config import settings
    conn = _ro_connect(settings.calibre_db_path)
    if conn is None:
        return False
    try:
        formats = [r[0] for r in conn.execute("SELECT format FROM data WHERE book = ?", (int(cal_id),))]
    finally:
        conn.close()
    for f in formats:
        with httpx.stream("GET", f"{CALIBRE_URL}/get/{f}/{int(cal_id)}/{CALIBRE_LIBRARY}", timeout=20) as r:
            if r.status_code == 200 and len(next(r.iter_bytes(1024), b"")) == 1024:
                return True
    return False


def _abs_has(abs_id: str) -> bool:
    """Audiobookshelf has this item with its files present."""
    from ..config import settings
    from .import_service import _ro_connect
    conn = _ro_connect(settings.abs_db_path)
    if conn is None:
        return False
    try:
        return conn.execute("SELECT 1 FROM libraryItems WHERE id = ? AND NOT isMissing AND NOT isInvalid "
                            "AND size > 0", (abs_id,)).fetchone() is not None
    finally:
        conn.close()


def file_there(db, book_id, since: datetime) -> bool | None:
    """An import of this book at/after ``since`` has its file (#552). None = couldn't check."""
    from ..models.external_import import ExternalImport
    unsure = False
    for e in db.query(ExternalImport).filter(ExternalImport.book_id == book_id, ExternalImport.imported_at >= since):
        try:
            if (_abs_has if e.source == "audiobookshelf" else _calibre_serves)(e.external_id):
                return True
        except Exception as exc:   # noqa: BLE001 -- e.g. Calibre restarting
            unsure = True
            logger.warning("couldn't check the file of %s %s: %s", e.source, e.external_id, exc)
    return None if unsure else False


def empty_records() -> list:
    """[(title, authors)] of Calibre records with no book in them, left by an import that was
    cut short. Calibre then refuses the real book as a duplicate (#556)."""
    from ..config import settings
    from .import_service import _ro_connect
    conn = _ro_connect(settings.calibre_db_path)
    if conn is None:
        return []
    try:
        return conn.execute(
            "SELECT b.title, (SELECT group_concat(a.name, ' ') FROM books_authors_link l "
            "JOIN authors a ON a.id = l.author WHERE l.book = b.id) "
            "FROM books b WHERE NOT EXISTS (SELECT 1 FROM data d WHERE d.book = b.id)").fetchall()
    except Exception as exc:   # noqa: BLE001 -- only costs the explanation
        logger.warning("couldn't look for empty Calibre records: %s", exc)
        return []
    finally:
        conn.close()


def _blocked(loan: dict, empty: list) -> bool:
    from ..routes.libby import _tokens
    who = _tokens(loan.get("author") or "")
    return loan.get("loanType") != "audiobook" and any(
        _plain(t) == _plain(loan.get("title")) and (not who or who & _tokens(a or "")) for t, a in empty)


def loan_states(db, loans: list, busy=()) -> None:
    """Say on each loan what happens next (#552): "returning" (in the library; ``returnsAt``
    is when it goes back), "downloading" (its title id is in ``busy``), "blocked" (an empty
    Calibre record is in the way), "importing", or "not_here"."""
    from . import card_budget as cb
    from . import libby_autofulfill_service as af
    queue = {_key(p.get("title_id"), p.get("card_id")): p for p in af._get_json(db, af.SETTING_PENDING, [])}
    wait = timedelta(days=cb.min_loan_days(db))
    empty = empty_records()
    for l in loans:
        p = queue.get(_key(l.get("id"), l.get("cardId")))
        l["state"] = "not_here" if not p else "returning" if p.get("confirmed_at") else "importing"
        if l["state"] == "returning":
            l["returnsAt"] = (af._parse_dt(p.get("borrowed_at", "")) + wait).isoformat()
        elif str(l.get("id")) in busy:
            l["state"] = "downloading"
        elif _blocked(l, empty):
            l["state"] = "blocked"


def _only_graphic(db, book_id) -> bool:
    from ..models.inventory import Inventory
    return db.query(Inventory).filter(Inventory.book_id == book_id, Inventory.graphic_audio.is_(True)).first() is not None


def have_for_hold(db, hold: dict) -> tuple:
    """("yes" | "maybe" | None, books that are this very title) for a hold (#548). A
    GraphicAudio dramatization is not the audiobook he's waiting for."""
    fmt = hold.get("holdType") or "ebook"
    if fmt not in ("ebook", "audiobook"):
        return None, []
    exact, near = _matches(db, hold.get("title") or "", hold.get("author") or "", fmt)
    if fmt == "audiobook":
        exact, near = ([b for b in x if not _only_graphic(db, b.id)] for x in (exact, near))
    return ("yes" if exact else "maybe" if near else None), exact


def _whole_audiobook(db, title: str) -> bool:
    """We downloaded every part of it: Audiobookshelf can't tell half a book from a whole one."""
    from ..models.event_log import EventLog
    for (detail,) in db.query(EventLog.detail).filter(
            EventLog.category == "libby", EventLog.event == "audiobook_download", EventLog.title == title):
        try:
            d = json.loads(detail or "{}")
            if int(d["parts"]) >= int(d["parts_total"]) > 0:
                return True
        except (ValueError, KeyError, TypeError):
            continue
    return False


def _proven(db, hold: dict) -> bool | None:
    """Is this hold a leftover: same title, author and format, the hold is older than the
    book's arrival, and the file is really there? A hold placed after the book arrived was
    meant (a bad copy, another edition). None = couldn't check the file just now."""
    from ..models.external_import import ExternalImport
    placed = str(hold.get("placedDate") or "")[:10]
    audio = hold.get("holdType") == "audiobook"
    unsure = False
    for b in have_for_hold(db, hold)[1]:
        if audio and not _whole_audiobook(db, hold.get("title") or ""):
            continue
        for e in db.query(ExternalImport).filter_by(book_id=b.id, source="audiobookshelf" if audio else "calibre"):
            if not placed or not e.imported_at or placed >= e.imported_at.date().isoformat():
                continue
            try:
                if (_abs_has if audio else _calibre_serves)(e.external_id):
                    return True
            except Exception as exc:   # noqa: BLE001 -- e.g. Calibre restarting
                unsure = True
                logger.warning("hold cleanup: couldn't check the file of %s: %s", b.title, exc)
    return None if unsure else False


def kept_holds(db) -> set:
    """Title ids he placed with "Hold anyway". By title, so moving the hold keeps the promise."""
    from .libby_autofulfill_service import _get_json
    return set(_get_json(db, SETTING_KEEP, []))


def keep_hold(db, title_id) -> None:
    from .libby_autofulfill_service import _get_json, _set
    t = str(title_id)
    _set(db, SETTING_KEEP, json.dumps(([x for x in _get_json(db, SETTING_KEEP, []) if x != t] + [t])[-200:]))


def cancel_dupes(db, holds: list, log: list) -> set:
    """Cancel leftover holds on books he provably has in that format (#548). What can't be
    proven or cancelled stays, and find_problems asks him, except for the returned keys:
    those couldn't be checked this time and are tried again next pass."""
    from . import audiobook_queue_service as aq
    from . import libby_autofulfill_service as af
    from ..models.event_log import EventLog
    done = db.query(EventLog).filter(EventLog.event == "hold_cancelled",
                                     EventLog.ts >= datetime.utcnow() - timedelta(days=1)).count()
    kept, later = kept_holds(db), set()
    for h in holds:
        if str(h.get("id")) in kept:
            continue
        proven = _proven(db, h)
        if proven is None or (proven and done >= MAX_CANCELS_PER_DAY):
            later.add(_key(h.get("id"), h.get("cardId")))
        if not proven or done >= MAX_CANCELS_PER_DAY:
            continue
        title, fmt = h.get("title") or "", h.get("holdType") or "ebook"
        info = {"card_id": str(h["cardId"]), "title_id": str(h["id"]), "media": fmt}
        try:
            status, data = af._engine_post("/api/holds/cancel", {"title_id": info["title_id"], "card_id": info["card_id"]})
        except Exception as exc:   # noqa: BLE001 -- it may or may not have gone through
            logger.warning("hold cleanup: no answer cancelling %s: %s", title, exc)
            log_event("libby", "hold_cancel_unsure", level="warn", title=title, detail=info)
            continue
        if status >= 400:
            logger.warning("hold cleanup: cancel refused for %s: %s", title, (data or {}).get("error", status))
            continue
        done += 1
        log.append({"title": title, "event": "hold_cancelled", "detail": f"the {fmt} is already in the library"})
        log_event("libby", "hold_cancelled", title=title, detail=info)
        try:
            aq.remove(info["title_id"])    # don't borrow it later (#539)
        except Exception as exc:   # noqa: BLE001
            logger.warning("hold cleanup: queue cleanup failed for %s: %s", title, exc)
    return later


def _card_problem(card: dict | None) -> str | None:
    if not card:
        return None
    if card.get("card_expired"):
        return "the card has expired"
    if card.get("auth_error"):
        return "the card's sign-in is failing"
    if not card.get("hasCredentials"):
        return "the card has no website login saved"
    return None


def reconcile(db, pending: list, loans: list, cards: dict, log: list) -> tuple:
    """(pending, stuck). ``stuck`` is [(loan, reason code, text)] for loans needing a person."""
    from . import libby_autofulfill_service as af
    now = datetime.utcnow()
    live = {_key(l.get("id"), l.get("cardId")) for l in loans}
    keep = []
    for p in pending:
        fresh = now - af._parse_dt(p.get("borrowed_at", "")) < GRACE
        if fresh or _key(p.get("title_id"), p.get("card_id")) in live:
            keep.append(p)
            continue
        log.append({"title": p.get("title"), "event": "loan_gone", "detail": "no longer on loan; dropped"})
        if not p.get("confirmed_at"):
            log_event("libby", "loan_lost", level="warn", title=p.get("title"),
                      detail={"card_id": p.get("card_id"), "reason": "the loan ended before the book imported"})
    tracked = {_key(p.get("title_id"), p.get("card_id")) for p in keep}

    seen = {k: v for k, v in af._get_json(db, SETTING_LOANS, {}).items() if k in live}
    stuck, kicks, empty = [], 0, empty_records()
    for l in loans:
        k = _key(l.get("id"), l.get("cardId"))
        if k in tracked:
            continue
        s = seen.setdefault(k, {"first_seen": now.isoformat(), "tries": 0})
        age = now - af._parse_dt(s["first_seen"])
        fmt = "audiobook" if l.get("loanType") == "audiobook" else "ebook"
        if age < (AUDIO_GRACE if fmt == "audiobook" else GRACE):
            continue
        title, author = l.get("title") or "", l.get("author") or ""
        entry = {"title_id": str(l.get("id")), "card_id": str(l.get("cardId")), "title": title,
                 "author": author, "borrowed_at": s["first_seen"]}
        have = _owned(db, title, author, fmt)
        if have == "yes":
            keep.append({**entry, "confirmed_at": now.isoformat(), "file_ok": True})
            log.append({"title": title, "event": "loan_adopted", "detail": "already in the library; will be returned"})
            continue
        if have == "maybe":
            stuck.append((l, "maybe", "a book with a very similar title is already in your library. "
                          "If it's the same one, return it from Loans; if not, tap Download there."))
            continue
        if fmt == "audiobook":
            can = (cards.get(str(l.get("cardId"))) or {}).get("can_harvest")
            stuck.append((l, "audio", "the audiobook never downloaded. Tap Download on the Loans page, or listen in Libby."
                          if can else "this card can't download audiobooks here. Get it from another library on the "
                          "Loans page, or listen in Libby."))
            continue
        if not l.get("downloadEligible", True):
            stuck.append((l, "format", "it can't be downloaded, only read in Libby or on a Kindle."))
            continue
        if _blocked(l, empty):
            s.update(tries=0, last_try=None)      # those tries never had a chance
            stuck.append((l, "empty", "an empty record in Calibre is blocking the import. Delete that record and I'll retry by myself."))
            continue
        why = _card_problem(cards.get(str(l.get("cardId"))))
        if why:
            stuck.append((l, "card", f"it can't download because {why}. Fix that in the Libby panel and I'll retry by myself."))
            continue
        if s["tries"] >= MAX_TRIES:
            err = f" ({s['error'][:120]})" if s.get("error") else ""
            stuck.append((l, "tries", f"the download failed {s['tries']} times{err}. Read it in Libby, or return it from Loans."))
            continue
        if kicks >= MAX_KICKS_PER_RUN or (s.get("last_try") and now - af._parse_dt(s["last_try"]) < RETRY_EVERY):
            continue
        kicks += 1
        # Counted before the download, which can take minutes: a restart must not forget it.
        s.update(tries=s["tries"] + 1, last_try=now.isoformat(), error="interrupted")
        af._set(db, SETTING_LOANS, json.dumps(seen))
        ok, detail = af.kick_download(entry["title_id"], entry["card_id"], title)
        s["error"] = "it never reached the library" if ok else detail
        log.append({"title": title, "event": "download_retried", "detail": detail})
        log_event("libby", "loan_retry", level="info" if ok else "warn", title=title,
                  detail={"card_id": entry["card_id"], "try": s["tries"], ("file" if ok else "error"): detail})
        if ok:
            # The confirm clock starts now. If it never imports, the give-up drops it here
            # again with its tries kept.
            keep.append({**entry, "borrowed_at": now.isoformat()})
    af._set(db, SETTING_LOANS, json.dumps(seen))
    return keep, stuck


def _expiry(loan: dict) -> tuple:
    """(" It expires Jan 5.", expires soon)"""
    try:
        d = date.fromisoformat(str(loan.get("expireDate"))[:10])
    except ValueError:
        return "", False
    return f" It expires {d:%b} {d.day}.", (d - date.today()).days <= EXPIRES_SOON_DAYS


def find_problems(db, pending: list, stuck: list, holds: list, cards: dict, later=()) -> list:
    """Everything that won't sort itself out: [{key, title, text}]."""
    from . import libby_autofulfill_service as af
    now, out = datetime.utcnow(), []

    def add(key, title, text):
        out.append({"key": key, "title": title, "text": text})

    def name(cid):
        c = cards.get(str(cid)) or {}
        return c.get("name") or "the library"
    for l, code, text in stuck:
        when, soon = _expiry(l)
        add(f"loan:{code}:{_key(l.get('id'), l.get('cardId'))}{':soon' if soon else ''}", l.get("title"),
            f"On loan from {name(l.get('cardId'))}, but {text}{when}")
    for p in pending:
        if p.get("return_failed_at") and now - af._parse_dt(p["return_failed_at"]) >= RETURN_FAILING:
            add(f"return:{_key(p['title_id'], p['card_id'])}", p.get("title"),
                f"It's in your library, but {name(p['card_id'])} won't take it back. Return it in the Libby app.")
    by_card: dict = {}
    for h in holds:
        by_card.setdefault(str(h.get("cardId")), []).append(h)
    fails = af._get_json(db, af.SETTING_FAILS, {})
    dupes, kept = set(), kept_holds(db)
    for h in holds:   # has it in that format, but cancel_dupes couldn't prove or cancel it (#548)
        if str(h.get("id")) in kept or _key(h.get("id"), h.get("cardId")) in later:
            continue
        fmt = h.get("holdType") or "ebook"
        if have_for_hold(db, h)[0] == "yes":
            k = _key(h.get("id"), h.get("cardId"))
            dupes.add(k)
            add(f"dupe:{k}", h.get("title"),
                f"You seem to have the {fmt} already, but I can't be sure your hold at {name(h.get('cardId'))} "
                "is a leftover. If your copy is fine, cancel it on the Holds page.")
    for cid, mine in by_card.items():
        why = _card_problem(cards.get(cid))
        ebooks = [h for h in mine if (h.get("holdType") or "ebook") == "ebook"]
        # A missing website login only stops ebooks; an expired card stops everything.
        if why and (ebooks or "login saved" not in why):
            n = len(mine)
            add(f"card:{cid}:{why}", name(cid),
                f"{why[0].upper()}{why[1:]}, and {n} hold{' is' if n == 1 else 's are'} waiting on it. Tap this on the Holds page to fix it.")
            continue
        for h in mine:
            if not h.get("isAvailable"):
                continue
            k = _key(h.get("id"), h.get("cardId"))
            if k in dupes:
                continue
            if h.get("holdType") == "audiobook":
                add(f"audio:{k}", h.get("title"),
                    f"The audiobook is ready at {name(cid)}. "
                    + ("Tap Borrow & Download on the Holds page before it lapses." if cards.get(cid, {}).get("can_harvest")
                       else "That card can't download audiobooks here, so borrow it in the Libby app."))
                continue
            f = fails.get(str(h.get("id"))) or {}
            if int(f.get("count", 0)) >= af.MAX_CONSECUTIVE_FAILS:
                add(f"parked:{k}", h.get("title"),
                    f"Ready at {name(cid)}, but borrowing it failed {f['count']} times ({str(f.get('error'))[:120]}). "
                    "Try borrowing it in the Libby app.")
    return out


def report(db, items: list) -> int:
    """Save the list for the pages, and send what he hasn't been told. Returns how many."""
    from . import libby_autofulfill_service as af
    now = datetime.utcnow()
    told = af._get_json(db, SETTING_NEEDS, {}).get("told") or {}
    told = {k: t for k, t in told.items() if now - af._parse_dt(t["seen"]) < FORGET_TOLD}
    new = [i for i in items if i["key"] not in told
           or now - af._parse_dt(told[i["key"]]["at"]) >= REMIND_EVERY]
    for i in items:
        told.setdefault(i["key"], {})["seen"] = now.isoformat()
    for i in new:
        told[i["key"]]["at"] = now.isoformat()
    af._set(db, SETTING_NEEDS, json.dumps({"items": items, "told": told}))
    if new:
        log_event("libby", "needs_you", level="warn",
                  detail={"count": len(new), "items": [{"title": i["title"], "text": i["text"]} for i in new]})
    return len(new)


def engine_state() -> tuple:
    """(loans, cards by id) as Libby has them now."""
    from . import libby_autofulfill_service as af
    loans = af._engine_get("/api/loans")["loans"]
    cards = af._engine_get("/api/cards/status")["cards"]
    if not cards:      # Libby always lists his cards: this is an empty answer, not an empty shelf
        raise RuntimeError("Libby returned no cards")
    return loans, {str(c.get("cardId")): c for c in cards}
