"""Keep Libby loans from getting stuck, and tell Brandon when one needs him (#403).

Runs inside every auto-fulfill pass, against what Libby really has on loan:
  * queue entries whose loan is gone are dropped (their return would fail forever);
  * a loan nobody tracks is adopted: already in the library -> queued for return;
    not there yet -> the download is tried again, MAX_TRIES times;
  * whatever still needs a person becomes a "needs you" item: listed on the Holds and
    Loans pages, and sent once to #greatreads with a mention.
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
    from ..models.book import Book
    from ..models.inventory import Inventory
    from .wishlist_acquire_service import _match_row
    col = Inventory.owned_audio if fmt == "audiobook" else Inventory.owned_ebook
    near = [b for b in db.query(Book).join(Inventory, Inventory.book_id == Book.id).filter(col.is_(True)).all()
            if b.title and _match_row(title, author, {"title": b.title, "author": b.author})]
    if any(_plain(b.title) == _plain(title) for b in near):
        return "yes"
    return "maybe" if near else None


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
    stuck, kicks = [], 0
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
            keep.append({**entry, "confirmed_at": now.isoformat()})
            log.append({"title": title, "event": "loan_adopted", "detail": "already in the library; will be returned"})
            continue
        if have == "maybe":
            stuck.append((l, "maybe", "a book with a very similar title is already in your library. "
                          "If it's the same one, return it from Loans; if not, tap Download there."))
            continue
        if fmt == "audiobook":
            can = (cards.get(str(l.get("cardId"))) or {}).get("can_harvest")
            stuck.append((l, "audio", "the audiobook never downloaded. Try Borrow & Download again, or listen in Libby."
                          if can else "this card can't download audiobooks here. Listen in Libby, or return it from Loans."))
            continue
        if not l.get("downloadEligible", True):
            stuck.append((l, "format", "it can't be downloaded, only read in Libby or on a Kindle."))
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


def find_problems(db, pending: list, stuck: list, holds: list, cards: dict) -> list:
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
    dupes = set()
    for h in holds:   # waiting for a book he already has in that format (#548)
        fmt = h.get("holdType") or "ebook"
        if _owned(db, h.get("title") or "", h.get("author") or "", fmt) == "yes":
            k = _key(h.get("id"), h.get("cardId"))
            dupes.add(k)
            add(f"dupe:{k}", h.get("title"),
                f"You already have the {fmt}, so your hold at {name(h.get('cardId'))} is wasting a slot. "
                "Cancel it on the Holds page.")
    for cid, mine in by_card.items():
        why = _card_problem(cards.get(cid))
        ebooks = [h for h in mine if (h.get("holdType") or "ebook") == "ebook"]
        # A missing website login only stops ebooks; an expired card stops everything.
        if why and (ebooks or "login saved" not in why):
            n = len(mine)
            add(f"card:{cid}:{why}", name(cid),
                f"{why[0].upper()}{why[1:]}, and {n} hold{' is' if n == 1 else 's are'} waiting on it. Fix it in the Libby panel.")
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
