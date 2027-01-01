"""Wishlist auto-acquire (#297).

Every N minutes, walk the Wishlist and, per (book, format), reach exactly one outcome.
A run keeps going past misses (up to MAX_TRIES_PER_RUN tries, #349) and stops at the first
real borrow / new hold or at an engine outage; every try is recorded and logged:

  (a) available on a usable card  -> borrow + download, hand the loan to #179's
      confirm-import -> return tail (``enqueue_borrowed``);
  (b) not available               -> place a hold on the card with the most hold
      headroom (never past HALF that card's hold limit; #179 claims it when ready);
  (c) neither possible            -> record WHY, with a backoff, so it is never retried
      blindly (the #282 lesson: a sweep without a cursor re-picks the queue head forever).

Decisions (#297, resolved 2026-10-14):
  * ebook first; audiobook only on cards that can harvest (the prbn:v chip, #296/#298 —
    the engine's per-card ``can_harvest`` flag on /api/cards/status);
  * automatic holds are capped at half of each card's hold limit;
  * order: books in a series with an in-progress or finished reading first, then the
    highest book id (most recently wishlisted);
  * unpublished books (no date / future date) are never borrowed, only held (#349);
  * loans are returned after a CONFIRMED import (ebook and audiobook) by #179's tail.

Opt-in, default OFF (it acts on a real Libby account). Every external call sits behind a
small ``_libby_*`` / ``_start_*`` function so tests can replace them. Logging is honest
(#238): an event is written after the engine answered, never before.
"""

import logging
import os
import re
import threading
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from ..models.book import Book
from ..models.external_import import ExternalImport
from ..models.inventory import Inventory
from ..models.reading import Reading
from ..models.wishlist_acquire import WishlistAcquireState
from ..routes.libby import (LIBBY_ENGINE_URL, _build_owned_index, _core_tokens, _match_owned,
                            _title_sim, _tokens)
from . import audiobook_queue_service
from . import card_budget as cb          # (#357) shared library-card borrow budget
from . import libby_autofulfill_service as af
from .event_log_service import log_event

logger = logging.getLogger(__name__)

SETTING_ENABLED = "wishlist_acquire_enabled"
SETTING_INTERVAL = "wishlist_acquire_interval_min"
SETTING_TRIES = "wishlist_acquire_tries_per_run"      # (#349)

DEFAULT_INTERVAL_MIN = int(os.environ.get("WISHLIST_ACQUIRE_INTERVAL_MIN", "10"))
# (#349) A run keeps going past misses: up to this many (book, format) tries per run.
MAX_TRIES_PER_RUN = int(os.environ.get("WISHLIST_ACQUIRE_MAX_TRIES", "5"))

# Statuses (#297).
NEVER_TRIED = "never_tried"
ACQUIRED = "acquired"
ON_HOLD = "on_hold"
UNAVAILABLE = "unavailable"
AT_HOLD_LIMIT = "at_hold_limit"
AT_LOAN_LIMIT = "at_loan_limit"          # available, but every card is at its loan limit (#297)
FORMAT_BLOCKED = "format_blocked"
FAILED = "failed"
NO_MATCH = "no_match"
ENGINE_UNREACHABLE = "engine_unreachable"   # (#349) the Libby engine didn't answer; short backoff
BUDGET_WAIT = "budget_wait"                 # (#357) available, but no card has borrow budget left; not the book's fault
OWNED = "owned"                             # (#415) GreatReads already owns it in this format; skipped
STATUSES = [NEVER_TRIED, ACQUIRED, ON_HOLD, UNAVAILABLE, AT_HOLD_LIMIT, AT_LOAN_LIMIT,
            FORMAT_BLOCKED, FAILED, NO_MATCH, ENGINE_UNREACHABLE, BUDGET_WAIT, OWNED]

FORMATS = ["ebook", "audiobook"]          # ebook first (#297)

# Backoffs.
UNAVAILABLE_BACKOFF = timedelta(days=21)
NO_MATCH_BACKOFF = timedelta(days=30)
OWNED_RECHECK = timedelta(days=30)      # (#415) re-check in case ownership drifts
AT_LIMIT_BACKOFF = timedelta(days=1)
FORMAT_BLOCKED_BACKOFF = timedelta(days=3)
FAILED_BACKOFF_BASE = timedelta(hours=1)
FAILED_BACKOFF_CAP = timedelta(days=7)
ENGINE_UNREACHABLE_BACKOFF = timedelta(minutes=30)   # does NOT feed the failure backoff (#349)
BUSY_RETRY = timedelta(minutes=20)
BUDGET_WAIT_MAX = timedelta(days=1)       # (#357) budget_wait backoff ceiling
BUDGET_WAIT_MIN = timedelta(minutes=10)   # ... and floor, so a run is never re-picked instantly
# "acquired" is permanently terminal (#297): a book we ever borrowed is never borrowed again.
# "on_hold" re-opens after this long if it is still a Wishlist book and no longer on
# hold/loan on any card (checked at pick time).
ON_HOLD_REOPEN = timedelta(days=30)
MIN_AUTHOR_TOKEN = 3

# Title similarity needed (on top of MANDATORY author agreement) before we act on a
# Libby row. Stricter than the ownership matcher's 0.6 because this one spends loans.
TITLE_SIM_MIN = 0.8
AUTHOR_SIM_MIN = 0.34
# Don't borrow while this many loans are already waiting on #179's confirm/return tail.
MAX_PENDING = int(os.environ.get("WISHLIST_ACQUIRE_MAX_PENDING", "6"))

_ENGINE_TIMEOUT = 25.0
_SEARCH_TIMEOUT = 45.0

# (#297) One pass at a time, process-wide (scheduler job + manual route share it).
_RUN_LOCK = threading.Lock()


# ── settings ──────────────────────────────────────────────────────────────────

def is_enabled(db: Session) -> bool:
    return str(af._get(db, SETTING_ENABLED, "0")) in ("1", "true", "True")


def effective_interval(db: Session) -> int:
    return max(1, af._get_int(db, SETTING_INTERVAL, DEFAULT_INTERVAL_MIN))


def effective_max_tries(db: Session) -> int:
    return max(1, af._get_int(db, SETTING_TRIES, MAX_TRIES_PER_RUN))


# ── external Libby calls (the injectable boundary) ────────────────────────────
# Reads go straight to the engine (GET). The three that ACT on the real account are
# _borrow_ebook, _start_audiobook and _place_hold — tests replace all of them.

def _engine_get(path: str, params=None, timeout: float = _ENGINE_TIMEOUT) -> dict:
    with httpx.Client(timeout=timeout) as c:
        r = c.get(f"{LIBBY_ENGINE_URL}{path}", params=params)
    r.raise_for_status()
    return r.json()


def _libby_cards() -> list:
    """Cards with usage, limits, ``can_harvest`` (prbn:v chip) and auth state."""
    return (_engine_get("/api/cards/status") or {}).get("cards", [])


def _libby_holds() -> list:
    return (_engine_get("/api/holds") or {}).get("holds", [])


def _libby_loans() -> list:
    return (_engine_get("/api/loans") or {}).get("loans", [])


def _libby_search(title: str, media: str) -> list:
    """Search every credentialed library; rows carry ``libraries`` [{cardId, titleId,
    isAvailable, holdsCount, key}]."""
    return (_engine_get("/api/search", {"q": title, "media": media, "per_page": 50},
                        timeout=_SEARCH_TIMEOUT) or {}).get("results", [])


def _borrow_ebook(title_id: str, card_id: str, title: str) -> tuple:
    """REAL borrow + .acsm download (no_return — the #179 tail returns it). Same engine
    call #179 uses. Returns (ok, detail)."""
    return af.kick_download(title_id, card_id, title)


def _audiobook_busy() -> bool:
    """The engine runs ONE audiobook job at a time (global status). Downloads Brandon
    queued by hand go first (#539)."""
    try:
        if audiobook_queue_service.jobs():
            return True
        return bool((_engine_get("/api/audiobook/download/status") or {}).get("active"))
    except Exception:
        return True      # unknown -> assume busy; never start a second job blind


def _start_audiobook(title_id: str, card_id: str) -> tuple:
    """REAL borrow + headless harvest kick-off (background job on the engine). Returns
    (accepted, detail). ``accepted`` only means the job started — files landing is
    confirmed later by the ABS import (#179 tail)."""
    status, data = af._engine_post(
        "/api/audiobook/download",
        {"title_id": title_id, "card_id": card_id, "borrow": True, "return_after": False},
        timeout=45.0,
    )
    if status >= 400:
        return False, (data or {}).get("error", f"HTTP {status}")
    if str((data or {}).get("title_id") or "") != str(title_id):
        return False, "engine is running a different audiobook job"
    return True, str((data or {}).get("message") or "started")


def _place_hold(title_id: str, card_id: str) -> tuple:
    """REAL hold. Returns (ok, detail)."""
    status, data = af._engine_post("/api/holds/place", {"title_id": title_id, "card_id": card_id})
    if status < 400 and (data or {}).get("success"):
        return True, ""
    return False, (data or {}).get("error", f"HTTP {status}")


# ── matcher ───────────────────────────────────────────────────────────────────

_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "phd", "md"}
_HONORIFICS = {"dr", "mr", "mrs", "ms", "prof"}
_AUTHOR_SEP = re.compile(r"\s*(?:&|;|/|\band\b)\s*", re.I)
# (#349) Summary / study-guide style knock-offs ride on the real title ("A Dream of Spring"
# by "A.I. Martin"). A Libby row whose title or subtitle says so is never a match, unless
# the book we want is itself called that.
_KNOCKOFF_RE = re.compile(r"\b(summary|summaries|study\s+guide|analysis|workbook)\b", re.I)


def _name_tokens(person: str) -> list:
    toks = re.sub(r"[^\w\s]", " ", (person or "").lower()).split()
    return [t for t in toks if t not in _HONORIFICS]


def _split_authors(s: str) -> list:
    """An author string -> list of persons, each a lower-case token list in 'first ... last'
    order. Handles '&' / 'and' / ';' / '/' / comma lists and a single 'Last, First'."""
    s = (s or "").strip()
    if not s:
        return []
    parts = [p for p in _AUTHOR_SEP.split(s) if p and p.strip()]
    persons = []
    for p in parts:
        pieces = [c.strip() for c in p.split(",") if c.strip()]
        pieces = [c for c in pieces if re.sub(r"[^\w]", "", c.lower()) not in _SUFFIXES]
        if len(parts) == 1 and len(pieces) == 2:
            pieces = [f"{pieces[1]} {pieces[0]}"]          # 'Last, First' (one person only)
        persons.extend(pieces)
    return [t for t in (_name_tokens(x) for x in persons) if t]


def _person_agrees(x: list, y: list) -> bool:
    """Same surname (a shared token >= 3 chars that is the last name of one side), enough
    overlap, AND the first letters of the first names/initials agree when both sides have
    one ('George RR Martin' vs 'A.I. Martin' -> no; 'J.K.' vs 'Joanne' Rowling -> yes)."""
    cx = {t for t in x if len(t) >= MIN_AUTHOR_TOKEN}
    cy = {t for t in y if len(t) >= MIN_AUTHOR_TOKEN}
    shared = cx & cy
    if not shared or not ({x[-1], y[-1]} & shared):
        return False
    if len(shared) / len(cx | cy) < AUTHOR_SIM_MIN:
        return False
    if len(x) >= 2 and len(y) >= 2 and x[0][0] != y[0][0]:
        return False
    return True


def _authors_agree(a: str, b: str) -> bool:
    """Any author of ``a`` agrees with any author of ``b`` (surname + first initial)."""
    pa, pb = _split_authors(a), _split_authors(b)
    return any(_person_agrees(x, y) for x in pa for y in pb)


def _is_knockoff(title: str, row: dict) -> bool:
    text = f"{row.get('title') or ''} {row.get('subtitle') or ''}"
    wanted = {re.sub(r"\s+", " ", m.lower()) for m in _KNOCKOFF_RE.findall(title or "")}
    found = {re.sub(r"\s+", " ", m.lower()) for m in _KNOCKOFF_RE.findall(text)}
    return bool(found - wanted)


def _is_unpublished(book: Book, today: date | None = None) -> bool:
    """No publish date, or one in the future (#349): such a book may only be HELD."""
    d = book.date_published
    return d is None or d > (today or date.today())


def _exact_title(title: str, row: dict) -> bool:
    return bool(_tokens(title)) and _tokens(title) == _tokens(row.get("title") or "")


def _match_row(title: str, author: str, row: dict) -> bool:
    """Title AND author must agree. This is the #135/#172 ownership matcher's logic
    (``routes.libby._title_sim`` Jaccard, subtitle-tolerant #204) with its escape hatches
    removed: no title-only pass at sim >= 0.9 and no pass when either author is blank.
    Title bar raised to 0.8 because a false positive here spends a real loan/hold.
    Author (#349): surname AND first initial must agree (see ``_authors_agree``), and
    summary / study-guide knock-off rows never match."""
    if _is_knockoff(title, row):
        return False
    if not _authors_agree(author, row.get("author") or row.get("firstCreatorName") or ""):
        return False
    in_t = _tokens(title)
    if not in_t:
        return False
    sim = _title_sim(in_t, _core_tokens(title), _tokens(row.get("title") or ""),
                     _core_tokens(row.get("title") or ""))
    return sim >= TITLE_SIM_MIN


# ── candidate selection ───────────────────────────────────────────────────────

def _reading_series(db: Session) -> set:
    """Lower-cased series names with an in-progress or finished reading."""
    today = date.today()
    rows = (
        db.query(func.lower(Book.series))
        .join(Reading, Reading.book_id == Book.id)
        .filter(Book.series.isnot(None), func.trim(Book.series) != "",
                Reading.date_started.isnot(None), Reading.date_started <= today,
                or_(Reading.date_finished_actual.isnot(None),                      # finished
                    (Reading.date_finished_actual.is_(None) & Reading.date_dnf.is_(None))))  # in progress
        .distinct().all()
    )
    return {r[0].strip() for r in rows if r[0]}


def _fractional(n) -> bool:
    try:
        return n is not None and float(n) != int(float(n))
    except (TypeError, ValueError, OverflowError):
        return False


def _eligible_books(db: Session, fmt: str) -> list:
    """Wishlist books (#297: the project's Wishlist definition, as dedup_service /
    metadata_backfill_service): owned in NO format and no ExternalImport; non-blank
    title. ``fmt`` doesn't narrow it — once anything is owned/imported the book is
    done for every format. Order: books in a series being/been read first, then highest id;
    fractional-series and unpublished books last (#349)."""
    owned_q = db.query(Inventory.book_id).filter(
        or_(Inventory.owned_physical == True, Inventory.owned_ebook == True,   # noqa: E712
            Inventory.owned_audio == True))
    ext_q = db.query(ExternalImport.book_id)
    books = (
        db.query(Book)
        .filter(Book.title.isnot(None), func.trim(Book.title) != "",
                ~Book.id.in_(owned_q), ~Book.id.in_(ext_q))
        .all()
    )
    series = _reading_series(db)

    today = date.today()

    def key(b):
        in_series = bool(b.series and b.series.strip().lower() in series)
        # (#349) Novellas/shorts (fractional series number) and unpublished placeholders
        # go after everything else; the old order applies within each group.
        late = _fractional(b.series_number) or _is_unpublished(b, today)
        return (1 if late else 0, 0 if in_series else 1, -b.id)

    return sorted(books, key=key)


def _due(state, now: datetime) -> bool:
    if state is None:
        return True
    if state.status == ACQUIRED:
        return False            # (#297) permanently terminal: never borrow it again
    if state.status == ON_HOLD and state.next_attempt_at is None:
        # Legacy row without a re-open time: re-open ON_HOLD_REOPEN after the attempt.
        return (state.last_attempt_at is not None
                and state.last_attempt_at + ON_HOLD_REOPEN <= now)
    return state.next_attempt_at is None or state.next_attempt_at <= now


def pick_candidates(db: Session, now: datetime | None = None, limit: int | None = None) -> list:
    """Eligible (book, format) pairs outside their backoff, in try order (all ebook
    candidates before any audiobook candidate), at most ``limit``."""
    now = now or datetime.utcnow()
    states = {(s.book_id, s.format): s for s in db.query(WishlistAcquireState).all()}
    out = []
    for fmt in FORMATS:
        for b in _eligible_books(db, fmt):
            if _due(states.get((b.id, fmt)), now):
                out.append((b, fmt))
                if limit is not None and len(out) >= limit:
                    return out
    return out


def pick_candidate(db: Session, now: datetime | None = None):
    """First (book, format) that is eligible and outside its backoff, or None."""
    c = pick_candidates(db, now, 1)
    return c[0] if c else None


# ── state recording ───────────────────────────────────────────────────────────

def _record(db: Session, book: Book, fmt: str, status: str, reason: str, *,
            card_id: str = "", library: str = "", title_id: str = "",
            next_at: datetime | None = None, count_attempt: bool = True) -> WishlistAcquireState:
    now = datetime.utcnow()
    st = (db.query(WishlistAcquireState)
          .filter_by(book_id=book.id, format=fmt).first())
    if st is None:
        st = WishlistAcquireState(book_id=book.id, format=fmt, attempts=0)
        db.add(st)
    if count_attempt:
        st.attempts = (st.attempts or 0) + 1
    st.status = status
    st.last_attempt_at = now
    st.last_reason = (reason or "")[:500]
    if card_id:
        st.card_id = card_id
    if library:
        st.library = library
    if title_id:
        st.libby_title_id = title_id
    if next_at is not None:
        st.next_attempt_at = next_at
    elif status == UNAVAILABLE:
        st.next_attempt_at = now + UNAVAILABLE_BACKOFF
    elif status == NO_MATCH:
        st.next_attempt_at = now + NO_MATCH_BACKOFF
    elif status == OWNED:
        st.next_attempt_at = now + OWNED_RECHECK
    elif status in (AT_HOLD_LIMIT, AT_LOAN_LIMIT):
        st.next_attempt_at = now + AT_LIMIT_BACKOFF
    elif status == FORMAT_BLOCKED:
        st.next_attempt_at = now + FORMAT_BLOCKED_BACKOFF
    elif status == ENGINE_UNREACHABLE:
        st.next_attempt_at = now + ENGINE_UNREACHABLE_BACKOFF
    elif status == FAILED:
        n = max(1, st.attempts or 1)
        st.next_attempt_at = now + min(FAILED_BACKOFF_BASE * (2 ** (n - 1)), FAILED_BACKOFF_CAP)
    elif status == ACQUIRED:
        st.next_attempt_at = None           # terminal forever (#297)
    elif status == ON_HOLD:
        # #179 takes over; re-open after 30d (pick time re-checks hold/loan state, and
        # eligibility re-checks that it is still a Wishlist book).
        st.next_attempt_at = now + ON_HOLD_REOPEN
    else:
        st.next_attempt_at = None
    db.commit()
    return st


_LEVEL = {ACQUIRED: "success", ON_HOLD: "success", FAILED: "error", ENGINE_UNREACHABLE: "warn",
          BUDGET_WAIT: "info"}


def _outcome(db: Session, book: Book, fmt: str, status: str, reason: str, *, level: str | None = None,
             acted: bool = False, stop: bool = False, results: int | None = None,
             stop_reason: str = "", **kw) -> dict:
    """Record the state, THEN log it (#238: never log before it happened).
    ``acted``: a NEW borrow / hold really happened (ends the run, #349). ``stop``: end the
    run for another reason (engine down, deferred). ``results``: Libby rows searched."""
    _record(db, book, fmt, status, reason, **kw)
    detail = {"format": fmt, "status": status, "reason": reason, "acted": acted,
              "card_id": kw.get("card_id", ""), "library": kw.get("library", ""),
              "title_id": kw.get("title_id", "")}
    if results is not None:
        detail["results"] = results
    log_event("libby", "wishlist_acquire", level=level or _LEVEL.get(status, "info"),
              book_id=book.id, title=book.title, detail=detail)
    return {"book_id": book.id, "title": book.title, "format": fmt, "status": status,
            "reason": reason, "acted": acted, "stop": stop, "stop_reason": stop_reason}


def _engine_down(exc: Exception) -> bool:
    """A transport-level failure (refused / timeout / DNS): the engine isn't there."""
    return isinstance(exc, httpx.TransportError)


def _unreachable(db: Session, book: Book, fmt: str, exc: Exception) -> dict:
    return _outcome(db, book, fmt, ENGINE_UNREACHABLE, f"Libby engine: {exc}"[:300],
                    count_attempt=False, stop=True)


# ── the attempt ───────────────────────────────────────────────────────────────

def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _card_usage(cards: list, holds: list, loans: list) -> dict:
    """cardId -> {loans, holds, loan_limit, hold_limit, harvest, name, dead}. Counts are
    the larger of the engine's card counters and the actual holds/loans lists, because a
    capacity number must not be trusted unchecked (#297: loans once under-reported)."""
    out = {}
    for c in cards:
        cid = str(c.get("cardId", ""))
        n_loans = sum(1 for l in loans if str(l.get("cardId", "")) == cid)
        n_holds = sum(1 for h in holds if str(h.get("cardId", "")) == cid)
        out[cid] = {
            "loans": max(_int(c.get("loans")) or 0, n_loans),
            "holds": max(_int(c.get("holds")) or 0, n_holds),
            "loan_limit": _int(c.get("loanLimit")),
            "hold_limit": _int(c.get("holdLimit")),
            "harvest": bool(c.get("can_harvest")),
            "name": c.get("name") or c.get("cardLabel") or cid,
            "dead": bool(c.get("card_expired") or c.get("auth_error")),
        }
    return out


def _owned_in_format(db: Session, title: str, author: str, fmt: str) -> dict | None:
    """(#415) The owned GreatReads book matching (title, author) in ``fmt``, or None."""
    index = [b for b in _build_owned_index(db)
             if b.get("owned_audio" if fmt == "audiobook" else "owned_ebook")]
    return _match_owned(title, author, index) if index else None


def _attempt(db: Session, book: Book, fmt: str) -> dict:
    title = (book.title or "").strip()
    author = book.author or ""
    if not author.strip():
        return _outcome(db, book, fmt, NO_MATCH,
                        "wishlist book has no author — refusing to match on title alone")

    # Engine state first: an outage must not burn the book's backoff.
    try:
        cards = _libby_cards()
        holds = _libby_holds()
        loans = _libby_loans()
    except Exception as exc:
        # (#349) An engine error is an attempt too: record it (short backoff) and stop the run.
        return _unreachable(db, book, fmt, exc)
    usage = _card_usage(cards, holds, loans)

    try:
        rows = _libby_search(title, fmt)
    except Exception as exc:
        if _engine_down(exc):
            return _unreachable(db, book, fmt, exc)
        return _outcome(db, book, fmt, FAILED, f"search failed: {exc}"[:300])

    if not rows:
        return _outcome(db, book, fmt, UNAVAILABLE, "not in any of our libraries' catalogues")
    matched_all = [r for r in rows if _match_row(title, author, r)]
    if not matched_all:
        return _outcome(db, book, fmt, NO_MATCH,
                        f"not found on Libby (searched {len(rows)} result(s); none match title and author)",
                        results=len(rows))
    # (#415) "Already owned" is GreatReads' own title+author match in THIS format, not the
    # engine's inLibrary flag: that's a fuzzy Calibre match that same-author lookalikes trip
    # (Grapes of Wrath read as owned off East of Eden). libby_check.js distrusts it too.
    owned = _owned_in_format(db, title, author, fmt)
    if owned:
        return _outcome(db, book, fmt, OWNED,
                        f"already in your library as {fmt} (GreatReads book {owned['book_id']}) — skipped",
                        results=len(rows), level="info")
    matched = matched_all
    # (#349) An unpublished book (no date / future date) is only ever HELD, and only on an
    # exact title match: a fuzzy hit on a placeholder is how a knock-off got borrowed.
    unpublished = _is_unpublished(book)
    if unpublished:
        matched = [r for r in matched if _exact_title(title, r)]
        if not matched:
            return _outcome(db, book, fmt, NO_MATCH,
                            "unpublished (no date or a future date) and no exact title+author match — not acting",
                            results=len(rows))
    held = [r for r in matched if r.get("onHold")]
    if held:
        return _outcome(db, book, fmt, ON_HOLD, "already on hold (search flag onHold)",
                        title_id=str(held[0].get("id", "")), level="info")

    # One entry per (library, edition) across every matching row.
    libs = []
    for r in matched:
        for lib in (r.get("libraries") or []):
            cid = str(lib.get("cardId", ""))
            tid = str(lib.get("titleId") or r.get("id") or "")
            if cid and tid and cid in usage and not usage[cid]["dead"]:
                libs.append({**lib, "cardId": cid, "titleId": tid, "u": usage[cid]})
    if not libs:
        return _outcome(db, book, fmt, UNAVAILABLE,
                        "matched, but no usable (signed-in) card carries it")

    # Already ours? Don't double up on a title we hold or have on loan.
    tids = {l["titleId"] for l in libs}
    for h in holds:
        if str(h.get("id", "")) in tids:
            return _outcome(db, book, fmt, ON_HOLD, "already on hold",
                            card_id=str(h.get("cardId", "")), title_id=str(h.get("id", "")),
                            level="info")
    for l in loans:
        if str(l.get("id", "")) in tids:
            lt, lc = str(l.get("id", "")), str(l.get("cardId", ""))
            note = ""
            if fmt == "ebook":
                # (#297) A loan we don't track would leak a slot: hand it to #179 so it
                # confirms the import and returns it (idempotent per title_id).
                note = _enqueue_safe(db, book, lt, lc, title, author)
            return _outcome(db, book, fmt, ACQUIRED, f"already on loan (not borrowed again){note}",
                            card_id=lc, title_id=lt, level="info")

    if fmt == "audiobook":
        chip = [l for l in libs if l["u"]["harvest"]]
        if not chip:
            return _outcome(db, book, fmt, FORMAT_BLOCKED,
                            "audiobook only on cards not on the prbn:v chip (cannot be harvested)")
        libs = chip

    # (a) available + loan headroom -> borrow. Never for an unpublished book (#349).
    avail = [] if unpublished else [l for l in libs if l.get("isAvailable")]
    with_room = [l for l in avail
                 if l["u"]["loan_limit"] is not None and l["u"]["loans"] < l["u"]["loan_limit"]]
    if with_room:
        # (#357) Spread borrows: only cards with budget, LEAST recently borrowed first --
        # never "most headroom" (that hammered one card until OverDrive rate-limited it).
        pick = cb.pick_card(db, with_room, card_of=lambda l: l["cardId"])
        if pick is None:
            now = datetime.utcnow()
            free = cb.earliest_free(db, [l["cardId"] for l in with_room], now)
            wait = min(max(free - now, BUDGET_WAIT_MIN), BUDGET_WAIT_MAX)
            why = "; ".join(sorted({cb.check(db, l["cardId"], now)[1] for l in with_room}))
            return _outcome(db, book, fmt, BUDGET_WAIT,
                            f"available, but no card has borrow budget ({why}); next at ~{(now + wait).isoformat(timespec='minutes')}Z",
                            next_at=now + wait, count_attempt=False, stop=True,
                            stop_reason="no card budget", level="info")
        return _borrow(db, book, fmt, pick)
    if avail:
        return _outcome(db, book, fmt, AT_LOAN_LIMIT,
                        "available, but every card carrying it is at its loan limit (or limit unknown)")

    # (b) not available -> hold.
    if fmt == "audiobook":
        # #179 only auto-claims EBOOK holds, so an audiobook hold would sit until it
        # expired. Record instead of parking a slot nothing will collect.
        return _outcome(db, book, fmt, UNAVAILABLE,
                        "not available now; audiobook holds are not auto-claimed by #179 (ebook-only)")
    roomy = []
    for l in libs:
        lim = l["u"]["hold_limit"]
        cap = (lim // 2) if lim is not None else 0       # automatic holds: at most half the limit
        if l["u"]["holds"] < cap:
            roomy.append((cap - l["u"]["holds"], l))
    if not roomy:
        return _outcome(db, book, fmt, AT_HOLD_LIMIT,
                        "every card carrying it is at half its hold limit (reserved for manual holds)")
    _, pick = max(roomy, key=lambda t: (t[0], -(_int(t[1].get("holdsCount")) or 0)))
    try:
        ok, detail = _place_hold(pick["titleId"], pick["cardId"])
    except Exception as exc:
        if _engine_down(exc):
            return _unreachable(db, book, fmt, exc)
        raise
    if not ok:
        return _outcome(db, book, fmt, FAILED, f"hold failed: {detail}",
                        card_id=pick["cardId"], library=pick["u"]["name"], title_id=pick["titleId"])
    return _outcome(db, book, fmt, ON_HOLD, "hold placed (auto-claimed by #179 when ready)",
                    acted=True, card_id=pick["cardId"], library=pick["u"]["name"], title_id=pick["titleId"])


def _borrow(db: Session, book: Book, fmt: str, pick: dict) -> dict:
    """Borrow + download on ``pick`` and hand the loan to #179's confirm->return tail."""
    kw = dict(card_id=pick["cardId"], library=pick["u"]["name"], title_id=pick["titleId"])
    # (#357) Loans that are confirmed-imported and only waiting out the minimum loan age
    # don't count against the confirm backlog (they already hold a loan slot, which the
    # loan-limit check covers).
    if sum(1 for p in af._get_json(db, af.SETTING_PENDING, []) if not p.get("confirmed_at")) >= MAX_PENDING:
        return _outcome(db, book, fmt, NEVER_TRIED,
                        f"deferred: {MAX_PENDING} loans already awaiting import confirmation",
                        next_at=datetime.utcnow() + BUSY_RETRY, count_attempt=False,
                        level="info", stop=True, **kw)
    title = book.title
    author = book.author or ""
    if fmt == "ebook":
        try:
            ok, detail = _borrow_ebook(pick["titleId"], pick["cardId"], title)
        except Exception as exc:
            if _engine_down(exc):
                return _unreachable(db, book, fmt, exc)
            raise
        if not ok:
            if cb.is_rate_limit(detail):
                return _rate_limited(db, book, fmt, pick, detail, kw)
            return _outcome(db, book, fmt, FAILED,
                            f"borrow/download failed: {detail} (a loan may be left checked out)", **kw)
        _record_budget(db, pick["cardId"], title, "wishlist")
        note = _enqueue_safe(db, book, pick["titleId"], pick["cardId"], title, author)
        return _outcome(db, book, fmt, ACQUIRED,
                        f"borrowed + .acsm downloaded ({detail or 'ok'}); awaiting import confirm, then returned{note}",
                        acted=True, **kw)
    # audiobook
    if _audiobook_busy():
        return _outcome(db, book, fmt, NEVER_TRIED, "deferred: audiobook engine is busy with another job",
                        next_at=datetime.utcnow() + BUSY_RETRY, count_attempt=False, level="info",
                        stop=True, **kw)
    try:
        ok, detail = _start_audiobook(pick["titleId"], pick["cardId"])
    except Exception as exc:
        if _engine_down(exc):
            return _unreachable(db, book, fmt, exc)
        raise
    if not ok:
        if cb.is_rate_limit(detail):
            return _rate_limited(db, book, fmt, pick, detail, kw)
        return _outcome(db, book, fmt, FAILED, f"audiobook start failed: {detail}", **kw)
    _record_budget(db, pick["cardId"], title, "wishlist")
    note = _enqueue_safe(db, book, pick["titleId"], pick["cardId"], title, author)
    # Only the JOB START is known here — the harvest takes tens of minutes. Level info,
    # not success; "returned" happens only once the ABS import is confirmed.
    return _outcome(db, book, fmt, ACQUIRED,
                    f"audiobook borrow+harvest started ({detail}); loan returned only after ABS import is confirmed{note}",
                    level="info", acted=True, **kw)


def _record_budget(db: Session, card_id: str, title: str, source: str) -> None:
    """(#357) Count a borrow that really happened. A bookkeeping failure must never turn a
    successful borrow into a retry (it would double-borrow): warn and carry on."""
    try:
        cb.record_borrow(db, card_id, title, source)
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning("wishlist_acquire: card_budget.record_borrow failed for %s: %s", title, exc)


def _rate_limited(db: Session, book: Book, fmt: str, pick: dict, detail: str, kw: dict) -> dict:
    """(#357) OverDrive refused: 'too many titles borrowed and returned'. That is the CARD's
    problem, not the book's: cool the card down 7 days, log it, put the book back to
    never_tried with no attempt counted, and stop the run (other books hit the same wall)."""
    cb.handle_rate_limit(db, pick["cardId"], pick["u"]["name"], detail, title=book.title)
    return _outcome(db, book, fmt, NEVER_TRIED,
                    f"card {pick['cardId']} ({pick['u']['name']}) rate-limited by OverDrive; "
                    f"cooling down {cb.DEFAULT_COOLDOWN_DAYS} days: {str(detail)[:150]}",
                    count_attempt=False, stop=True, stop_reason="card rate-limited",
                    level="warn", **kw)


def _enqueue_safe(db: Session, book: Book, title_id: str, card_id: str, title: str,
                  author: str) -> str:
    """(#297) Hand a loan to #179's confirm->return tail. The borrow already HAPPENED, so
    a failure here must never turn the outcome into FAILED (it would be retried and
    double-borrow): warn and carry on. Returns a note for the reason ('' on success)."""
    try:
        af.enqueue_borrowed(db, title_id=title_id, card_id=card_id, title=title, author=author)
        return ""
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning("wishlist_acquire: enqueue_borrowed failed for %s: %s", title, exc)
        log_event("libby", "wishlist_acquire", level="warn", book_id=book.id, title=title,
                  detail={"status": "enqueue_failed", "reason": str(exc)[:300],
                          "title_id": title_id, "card_id": card_id})
        return f" [WARNING: could not queue for confirm/return: {str(exc)[:120]}]"


def run_once(db: Session) -> dict:
    """One run: try up to ``effective_max_tries`` eligible (book, format) candidates in
    order, stopping at the first real borrow / newly placed hold or at an engine outage
    (#349). No-op while the toggle is off. Serialised (#297): the scheduled job and the
    manual 'Run one now' share one lock, so two runs can never pick the same book and
    double-borrow."""
    if not _RUN_LOCK.acquire(blocking=False):
        return {"skipped": "already running"}
    try:
        return _run_once_locked(db)
    finally:
        _RUN_LOCK.release()


def _run_once_locked(db: Session) -> dict:
    if not is_enabled(db):
        return {"skipped": "disabled"}
    if not af.is_enabled(db):
        # The confirm->return tail and hold claiming live in #179's run; without it a
        # borrowed loan would never be returned and a hold never claimed.
        return {"skipped": "libby auto-fulfill (#179) is off — its confirm/return tail would not run"}
    max_tries = effective_max_tries(db)
    cands = pick_candidates(db, limit=max_tries)
    if not cands:
        return {"picked": None, "reason": "nothing eligible", "tries": []}
    tries, stopped = [], "tries exhausted"
    for book, fmt in cands:
        try:
            res = _attempt(db, book, fmt)
        except Exception as exc:        # (#349) a crash is an attempt: record it, never re-pick a poison book
            logger.exception("wishlist_acquire: %s/%s crashed", book.id, fmt)
            try:
                db.rollback()
            except Exception:
                pass
            if _engine_down(exc):
                res = _unreachable(db, book, fmt, exc)
            else:
                res = _outcome(db, book, fmt, FAILED, f"unexpected error: {type(exc).__name__}: {exc}"[:300])
        res["at"] = datetime.utcnow().isoformat()
        tries.append(res)
        if res.get("acted"):
            stopped = "borrowed or placed a hold"
            break
        if res.get("stop"):
            stopped = (res.get("stop_reason")
                       or ("engine unreachable" if res.get("status") == ENGINE_UNREACHABLE
                           else "deferred (busy)"))
            break
    last = tries[-1]
    return {**last, "picked": last["book_id"], "tries": tries, "stopped": stopped}


# ── Settings card data ────────────────────────────────────────────────────────

def get_config(db: Session) -> dict:
    counts = {s: 0 for s in STATUSES}
    for status, n in db.query(WishlistAcquireState.status, func.count()).group_by(WishlistAcquireState.status):
        counts[status] = n
    recent = (
        db.query(WishlistAcquireState, Book.title)
        .join(Book, Book.id == WishlistAcquireState.book_id)
        .filter(WishlistAcquireState.last_attempt_at.isnot(None))
        .order_by(WishlistAcquireState.last_attempt_at.desc())
        .limit(10).all()
    )
    return {
        "enabled": is_enabled(db),
        "interval_min": effective_interval(db),
        "max_tries": effective_max_tries(db),
        "autofulfill_enabled": af.is_enabled(db),
        "counts": counts,
        "card_budget": cb.status(db),
        "recent": [{**s.to_dict(), "title": t} for s, t in recent],
    }
