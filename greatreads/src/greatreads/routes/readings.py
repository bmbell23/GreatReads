"""Reading session management API routes."""

import json
from datetime import date, datetime
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import and_, or_, func

from ..database import get_db
from ..models.reading import Reading, ReadingCreate, ReadingUpdate, ReadingResponse
from ..models.book import Book
from ..services.chain_calculator import ChainCalculator
from ._book_enrich import enrich_book_dict

router = APIRouter()


def normalize_media_type(media: Optional[str]) -> Optional[str]:
    """Normalize legacy media types to standard values."""
    if not media:
        return media

    normalized = {
        'hardcover': 'Physical',
        'audiobook': 'Audio'
    }

    return normalized.get(media.lower(), media)


def _reading_dict_with_enriched_book(reading: Reading, db: Session) -> dict:
    """Serialize a reading and enrich its embedded book with source/inventory
    fields (calibre_id, abs_id, inventory, media_owned) for the shared popup."""
    data = reading.to_dict()
    if data.get("book") and reading.book_id is not None:
        enrich_book_dict(data["book"], reading.book_id, db)
    return data


@router.get("/")
async def get_readings(
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=10000),
    status: Optional[str] = Query(None),
    media: Optional[str] = Query(None),
    db: Session = Depends(get_db)
):
    """Get readings with optional filtering."""
    query = db.query(Reading).options(
        joinedload(Reading.book)
    )

    if status:
        if status == "finished":
            query = query.filter(Reading.date_finished_actual.isnot(None))
        elif status == "dnf":
            query = query.filter(Reading.date_dnf.isnot(None))
        elif status == "in_progress":
            query = query.filter(
                and_(
                    Reading.date_started.isnot(None),
                    Reading.date_finished_actual.is_(None),
                    Reading.date_paused.is_(None),  # Exclude paused books
                    Reading.date_dnf.is_(None)  # Exclude abandoned (DNF) books (#271)
                )
            )
        elif status == "not_started":
            query = query.filter(Reading.date_started.is_(None))

    if media:
        query = query.filter(Reading.media.ilike(f"%{media}%"))

    readings = query.offset(skip).limit(limit).all()
    # In-progress readings power the Home page, which wants owned-format icons —
    # enrich those with inventory/source fields (superset of to_dict; #65).
    if status == "in_progress":
        return [_reading_dict_with_enriched_book(r, db) for r in readings]
    return [reading.to_dict() for reading in readings]


@router.get("/tbr")
async def get_tbr_readings(
    fields: Optional[str] = Query(None),  # "card" = slim TBR-list payload (#411); default = full
    db: Session = Depends(get_db),
):
    """Get TBR (To Be Read) readings in chain order.

    ``fields=card`` drops each book's description / tags / inventory (the popup
    fetches those per book via ``/books/{id}/details``) and fills the source and
    owned-media fields from batched queries instead of ~4 queries per reading.
    """
    # Get TBR readings: not-started OR paused (active in-progress books live on the
    # Home page now, #65). Active in-progress = started AND not paused AND not finished.
    book_load = joinedload(Reading.book)
    if fields == "card":
        book_load = book_load.defer(Book.description)
    readings = db.query(Reading).options(book_load).filter(
        Reading.date_finished_actual.is_(None),
        Reading.date_dnf.is_(None),              # abandoned (DNF) books are not TBR (#271)
        or_(
            Reading.date_started.is_(None),      # not started
            Reading.date_paused.isnot(None),     # or paused
        )
    ).all()

    # Sort by chain order
    # IP books (date_started is not None) should always come before NS books
    # Within each group, sort by date (date_started for IP, date_est_start for NS)
    readings.sort(key=lambda r: (
        0 if r.date_started else 1,  # IP books (0) before NS books (1)
        r.date_started or r.date_est_start or date(2099, 1, 1),  # Then by date
        r.id  # Then by ID for stable sort
    ))

    if fields == "card":
        return _slim_reading_dicts(readings, db)

    # Convert to dict, enriching each book with source links + owned media so the
    # shared cover-tap popup can offer Read/Listen and show shelf location.
    return [_reading_dict_with_enriched_book(r, db) for r in readings]


def _slim_reading_dicts(readings: List[Reading], db: Session) -> List[dict]:
    """Reading dicts whose book omits description / tags / inventory, with
    read_count, media_owned, calibre_id and abs_id from the Library's batched
    card queries (#405) rather than per-reading lookups (#411)."""
    from .library import _card_payload

    books = list({r.book.id: r.book for r in readings if r.book}.values())
    cards = {c["id"]: c for c in _card_payload(books, db)}
    out = []
    for r in readings:
        d = r.to_dict(include_book=False)
        if r.book:
            c = cards[r.book.id]
            book = r.book.to_dict(heavy=False)
            for k in ("read_count", "media_owned", "calibre_id", "abs_id"):
                book[k] = c[k]
            d["book"] = book
        else:
            d["book"] = None
        out.append(d)
    return out


@router.get("/journal")
async def get_journal_readings(db: Session = Depends(get_db)):
    """Get finished + DNF readings sorted by end date (most recent first).

    DNF readings are shown here too (marked DNF in the UI) — abandoning a book is a
    real reading event worth keeping in the journal (#271). Ordered by the effective
    end date: the finish date, or the DNF date when there's no finish.
    """
    readings = db.query(Reading).options(
        joinedload(Reading.book)
    ).filter(
        or_(
            Reading.date_finished_actual.isnot(None),
            Reading.date_dnf.isnot(None),
        )
    ).order_by(
        func.coalesce(Reading.date_finished_actual, Reading.date_dnf).desc()
    ).all()

    # Convert to dict, enriching each book with source links + owned media so the
    # shared cover-tap popup can offer Read/Listen and show shelf location.
    return [_reading_dict_with_enriched_book(r, db) for r in readings]


@router.get("/{reading_id}")
async def get_reading(reading_id: int, db: Session = Depends(get_db)):
    """Get a specific reading."""
    reading = db.query(Reading).options(
        joinedload(Reading.book)
    ).filter(Reading.id == reading_id).first()
    if not reading:
        raise HTTPException(status_code=404, detail="Reading not found")
    return reading.to_dict()


@router.post("/")
async def create_reading(reading: ReadingCreate, db: Session = Depends(get_db)):
    """Create a new reading."""
    reading_data = reading.dict()
    # Normalize media type
    if reading_data.get('media'):
        reading_data['media'] = normalize_media_type(reading_data['media'])

    # Infer reread server-side (#404): an explicit True is kept; otherwise it's a
    # reread when a finished reading of the same book already exists.
    if not reading_data.get('reread') and reading_data.get('book_id') is not None:
        already_finished = db.query(Reading.id).filter(
            Reading.book_id == reading_data['book_id'],
            Reading.date_finished_actual.isnot(None)
        ).first() is not None
        reading_data['reread'] = already_finished

    # Find the last unfinished reading of the same media type to link to
    media = reading_data.get('media')
    if media:
        # Get all unfinished readings of the same media type
        same_media_readings = db.query(Reading).filter(
            and_(
                Reading.media == media,
                Reading.date_finished_actual.is_(None)
            )
        ).all()

        # Abandoned (DNF) readings are terminal — never chain a new read onto one (#271).
        same_media_readings = [r for r in same_media_readings if r.date_dnf is None]

        if same_media_readings:
            # Sort by date_est_start to find the last one in the chain
            same_media_readings.sort(key=lambda r: (
                r.date_est_start or r.date_started or date(2099, 1, 1),
                r.id
            ))

            # Find the last reading in the chain (one that no other reading points to)
            reading_ids = {r.id for r in same_media_readings}
            last_reading = None

            for r in same_media_readings:
                # Check if any other reading points to this one
                has_next = any(other.id_previous == r.id for other in same_media_readings)
                if not has_next:
                    last_reading = r
                    break

            # If we found a last reading, link to it
            if last_reading:
                reading_data['id_previous'] = last_reading.id

    db_reading = Reading(**reading_data)
    db.add(db_reading)
    db.commit()
    db.refresh(db_reading)

    # Recalculate chains after creating new reading
    calculator = ChainCalculator(db)
    calculator.recalculate_all_chains()

    # Reload with book data
    db.refresh(db_reading)
    db_reading = db.query(Reading).options(
        joinedload(Reading.book)
    ).filter(Reading.id == db_reading.id).first()

    return db_reading.to_dict()


@router.put("/{reading_id}")
async def update_reading(reading_id: int, reading: ReadingUpdate, db: Session = Depends(get_db)):
    """Update a reading."""
    from datetime import date
    import math

    db_reading = db.query(Reading).filter(Reading.id == reading_id).first()
    if not db_reading:
        raise HTTPException(status_code=404, detail="Reading not found")

    # Store old media type before updating
    old_media = db_reading.media

    update_data = reading.dict(exclude_unset=True)
    # Normalize media type if present
    if 'media' in update_data and update_data['media']:
        update_data['media'] = normalize_media_type(update_data['media'])

    for field, value in update_data.items():
        setattr(db_reading, field, value)

    # If current_percent was updated, recalculate days_estimate
    if 'current_percent' in update_data and db_reading.current_percent is not None:
        # Reload with book data for calculation
        db.refresh(db_reading)
        db_reading = db.query(Reading).options(joinedload(Reading.book)).filter(Reading.id == reading_id).first()

        if db_reading.date_started and db_reading.book and db_reading.current_percent > 0 and db_reading.current_percent < 100:
            today = date.today()
            days_elapsed = (today - db_reading.date_started).days + 1

            from ..services.settings_service import get_wpd_for_media
            wpd = get_wpd_for_media(db, db_reading.media)

            total_words = db_reading.book.word_count
            words_read = total_words * (db_reading.current_percent / 100.0)
            words_remaining = total_words - words_read

            days_remaining = math.ceil(words_remaining / wpd)
            new_days_estimate = days_elapsed + days_remaining

            db_reading.days_estimate = new_days_estimate
            db_reading.days_estimate_override = True
            db_reading.current_percent_manual_override = True
            db_reading.date_progress_set = datetime.now()

    db.commit()
    db.refresh(db_reading)

    # Check if media type changed
    calculator = ChainCalculator(db)
    if 'media' in update_data and old_media != db_reading.media:
        # Handle format change - this will rebuild chains and recalculate
        calculator.handle_format_change(reading_id, old_media, db_reading.media)
    else:
        # Just recalculate chains
        calculator.recalculate_all_chains()

    # Reload with book data
    db_reading = db.query(Reading).options(
        joinedload(Reading.book)
    ).filter(Reading.id == reading_id).first()

    return db_reading.to_dict()


def _position_set_on_paper(db: Session, book_id: int) -> bool:
    """True unless the book's shared position was last saved by the ebook or audiobook."""
    from sqlalchemy import text as _sql
    row = db.execute(_sql(
        "SELECT p.data FROM ereader_progress p JOIN external_imports e ON p.book_key = "
        "CASE e.source WHEN 'calibre' THEN e.external_id ELSE 'abs:' || e.external_id END "
        "WHERE e.book_id=:b AND e.source IN ('calibre','audiobookshelf') "
        "ORDER BY p.updated DESC LIMIT 1"), {"b": book_id}).fetchone()
    try:
        return row is None or json.loads(row[0]).get("mediaType") == "physical"
    except (ValueError, AttributeError):
        return False


def _learn_start_page(db: Session, key: str, book: Book, start_percent: float) -> None:
    """Teach the page map that `start_percent` on paper is where the ebook/audiobook was
    left. Does nothing when paper was the last thing saved."""
    from sqlalchemy import text as _sql
    from ..services import paper_map
    row = db.execute(_sql("SELECT data FROM ereader_progress WHERE book_key=:k"), {"k": key}).fetchone()
    last = json.loads(row[0]) if row else {}
    if last.get("mediaType") == "physical":
        return
    tf = paper_map.text_position(book.id, last)
    if tf is not None:
        paper_map.learn(book.id, tf, round(start_percent / 100 * book.page_count))


@router.put("/{reading_id}/progress")
async def update_reading_progress(
    reading_id: int,
    current_percent: float,
    minutes_read: Optional[float] = None,
    session_id: Optional[str] = None,
    session_start_ms: Optional[int] = None,
    session_seconds: Optional[float] = None,
    start_percent: Optional[float] = None,
    physical: Optional[bool] = False,
    client_date: Optional[str] = None,
    add_minutes: Optional[float] = None,
    flush_id: Optional[str] = None,
    start_confirmed: Optional[bool] = False,
    late: bool = False,
    request: Request = None,
    db: Session = Depends(get_db)
):
    """Realign the current progress percentage for an in-progress reading.

    ``physical=true`` marks a physical *sitting* logged from the physical popup,
    which credits physical words/minutes even when this reading's primary media is
    Audio/Ebook (#41/#183 — read the print copy of a book you're also listening to).
    ``start_confirmed=true`` means ``start_percent`` is the page the reader confirmed, so
    the sitting is credited start to finish, wherever other formats left the position (#501).
    ``late=true`` means the book moved on before this sitting arrived: it is credited as
    usual, but other formats keep their place unless it ended further on (#561).

    This will:
    1. Accept that the user is at current_percent right now
    2. Adjust date_started backwards to align with this progress
    3. Continue auto-calculating from this point forward
    """
    from datetime import date, timedelta
    from .. import flush_dedup

    # #370: an outbox replay we already applied is acknowledged, not re-applied.
    _fid = flush_id or (request.headers.get('x-flush-id') if request is not None else None)
    if flush_dedup.already(_fid):
        return {"dedup": True}
    # #370: a sitting queued offline is filed on the day it happened (the phone's
    # local date), not the day it finally syncs.
    _day = date.today().isoformat()
    if client_date:
        try:
            _day = date.fromisoformat(client_date).isoformat()
        except ValueError:
            pass

    db_reading = db.query(Reading).filter(Reading.id == reading_id).first()
    if not db_reading:
        raise HTTPException(status_code=404, detail="Reading not found")

    if not db_reading.is_started or db_reading.is_finished:
        raise HTTPException(status_code=400, detail="Can only update progress for in-progress readings")

    # Validate percentage
    if current_percent < 0 or current_percent > 100:
        raise HTTPException(status_code=400, detail="Percentage must be between 0 and 100")

    # Calculate new days_estimate based on actual progress and WPD
    if db_reading.date_started and db_reading.book and current_percent > 0 and current_percent < 100:
        import math
        today = date.today()
        days_elapsed = (today - db_reading.date_started).days + 1  # +1 for inclusive

        # Get the WPD for this media type
        from ..services.settings_service import get_wpd_for_media
        wpd = get_wpd_for_media(db, db_reading.media)

        # Calculate words read and remaining based on percentage
        total_words = db_reading.book.word_count
        words_read = total_words * (current_percent / 100.0)
        words_remaining = total_words - words_read

        # Calculate days remaining based on WPD (round up)
        days_remaining = math.ceil(words_remaining / wpd)

        # Total days = elapsed + remaining
        new_days_estimate = days_elapsed + days_remaining

        # Update days_estimate and mark it as overridden
        db_reading.days_estimate = new_days_estimate
        db_reading.days_estimate_override = True

    # Prior stored position — used to credit only THIS sitting's advance for a
    # cross-format physical sitting (#183), captured before we overwrite it below.
    prev_percent = db_reading.current_percent if db_reading.current_percent is not None else 0.0

    # Save the manual percent override and the datetime it was set
    db_reading.current_percent = current_percent
    db_reading.current_percent_manual_override = True
    db_reading.date_progress_set = datetime.now()

    # Physical books log no reading time, so derive their daily "words read" from the
    # position advance and record it to reading_activity so they appear on the stats
    # words/day chart + goal calendar (#39). Keyed per reading, so rereads and the
    # ebook edition's own activity stay separate.
    media_lower = (db_reading.media or "").lower()
    is_pure_physical = media_lower in ("physical", "hardcover", "paperback")
    # A physical SITTING can also be logged against a book that's in progress in
    # another format — the physical popup sends physical=true (#41/#183). Credit it
    # either way.
    is_phys_sitting = is_pure_physical or bool(physical)
    if is_phys_sitting and db_reading.book and db_reading.book.word_count:
        from sqlalchemy import text as _sql
        today_str = _day
        book_key = f"phys:{db_reading.id}"
        word_count = db_reading.book.word_count
        db.execute(_sql(
            "CREATE TABLE IF NOT EXISTS reading_activity ("
            " activity_date TEXT NOT NULL, book_key TEXT NOT NULL, format TEXT NOT NULL,"
            " minutes REAL NOT NULL DEFAULT 0, words INTEGER NOT NULL DEFAULT 0,"
            " wpm_mpw_sum REAL NOT NULL DEFAULT 0, wpm_n INTEGER NOT NULL DEFAULT 0,"
            " PRIMARY KEY(activity_date, book_key, format))"))
        db.execute(_sql(
            "CREATE TABLE IF NOT EXISTS reading_sessions ("
            " id TEXT PRIMARY KEY, book_key TEXT NOT NULL, format TEXT NOT NULL,"
            " started_at INTEGER NOT NULL, ended_at INTEGER, activity_date TEXT,"
            " minutes REAL NOT NULL DEFAULT 0, words INTEGER NOT NULL DEFAULT 0,"
            " start_pct REAL, end_pct REAL, wpm_mpw_sum REAL NOT NULL DEFAULT 0,"
            " wpm_n INTEGER NOT NULL DEFAULT 0, device TEXT, updated INTEGER)"))
        # #370: a sitting saved while the phone couldn't read today's total (offline)
        # sends add_minutes instead of the absolute minutes_read; fold it into the
        # day's existing total here so the minutes still land on the right day.
        if minutes_read is None and add_minutes and add_minutes > 0:
            _cur = db.execute(_sql(
                "SELECT COALESCE(SUM(minutes),0) FROM reading_activity "
                "WHERE book_key=:bk AND format='Physical' AND activity_date=:d"),
                {"bk": book_key, "d": today_str}).scalar() or 0
            minutes_read = float(_cur) + float(add_minutes)
        # Minutes only overwrite when the caller carries a value: a page-only save
        # (minutes_read=None) must NOT clobber today's logged minutes to 0. When given,
        # minutes_read is the *today total* the UI carries (via /today-minutes). (#39/#40/#44)
        # Credit only this save's advance from the last saved position (#183, #499), added
        # to the day. The ebook/audiobook moves that position too, so a total-based figure
        # would count its words a second time as paper.
        add_words = round((current_percent - prev_percent) / 100.0 * word_count)
        # A lower page corrects an earlier paper save, unless another format moved the
        # position since: then the gap says nothing about the paper words.
        if add_words < 0 and not _position_set_on_paper(db, db_reading.book_id):
            add_words = 0
        if start_confirmed and session_id and start_percent is not None:
            # Confirmed page to confirmed page (#501). A repeat save of the same sitting
            # only adds the difference.
            already = db.execute(_sql("SELECT words FROM reading_sessions WHERE id=:id"),
                                 {"id": str(session_id)}).scalar() or 0
            add_words = max(0, round((current_percent - start_percent) / 100.0 * word_count)) - already
        db.execute(_sql(
            "INSERT INTO reading_activity(activity_date,book_key,format,minutes,words,wpm_mpw_sum,wpm_n) "
            "VALUES(:d,:bk,'Physical',COALESCE(:mins,0),MAX(0,:w),0,0) "
            "ON CONFLICT(activity_date,book_key,format) DO UPDATE SET "
            "words=MAX(0,words+:w), minutes=COALESCE(:mins,minutes)"),
            {"d": today_str, "bk": book_key, "w": add_words,
             "mins": None if minutes_read is None else max(0.0, float(minutes_read))})

        # Record this sitting as a reading_sessions row too (#78), so physical
        # sittings appear in the per-session view like ebook/audio. PURELY ADDITIVE:
        # the daily reading_activity above stays the stats source — only ebook rows
        # are ever rederived from sessions, so physical sessions are never rolled up
        # and cannot double-count. minutes come from the session timer; words are
        # THIS session's position delta (end% − start%), not the daily cumulative.
        if session_id and session_start_ms:
            now_ms = int(datetime.now().timestamp() * 1000)
            sess_minutes = round(max(0.0, float(session_seconds or 0)) / 60.0, 2)
            start_pct_val = max(0.0, min(100.0,
                float(start_percent if start_percent is not None else current_percent)))
            sess_words = max(0, round((current_percent - start_pct_val) / 100.0 * word_count))
            db.execute(_sql(
                "INSERT INTO reading_sessions(id,book_key,format,started_at,ended_at,"
                " activity_date,minutes,words,start_pct,end_pct,wpm_mpw_sum,wpm_n,device,updated) "
                "VALUES(:id,:bk,'Physical',:st,:en,:d,:mins,:w,:sp,:ep,0,0,'physical',:u) "
                "ON CONFLICT(id) DO UPDATE SET ended_at=excluded.ended_at, minutes=excluded.minutes,"
                " words=excluded.words, start_pct=excluded.start_pct, end_pct=excluded.end_pct,"
                " updated=excluded.updated"),
                {"id": str(session_id), "bk": book_key, "st": int(session_start_ms),
                 "en": now_ms, "d": today_str, "mins": sess_minutes, "w": sess_words,
                 "sp": start_pct_val / 100.0, "ep": current_percent / 100.0, "u": now_ms})

    db.commit()

    # #369: reading_activity may have changed -> drop the cached auto-WPD blend.
    try:
        from ..services.settings_service import invalidate_auto_wpd_cache
        invalidate_auto_wpd_cache()
    except Exception:
        pass

    # Mirror this % into the cross-format progress store (ereader_progress) so
    # opening the ebook / audiobook resumes here — e.g. physical reading drives the
    # ebook's resume point. Keyed by the unified key (calibre id, else abs:<id>);
    # percent-based, no chapter anchor. Best-effort; never blocks the save. (#42)
    try:
        from sqlalchemy import text as _sql
        import time as _t, json as _j
        ext = db.execute(_sql(
            "SELECT source, external_id FROM external_imports WHERE book_id=:b"),
            {"b": db_reading.book_id}).fetchall()
        cal = next((e[1] for e in ext if e[0] == 'calibre'), None)
        abs_id = next((e[1] for e in ext if e[0] == 'audiobookshelf'), None)
        key = str(cal) if cal else (('abs:' + str(abs_id)) if abs_id else None)
        if key and not (late and current_percent <= prev_percent):
            from ..services import paper_map
            curve = None
            if is_phys_sitting:
                # A confirmed start page right after an ebook/audiobook session is the same
                # spot in both, so it teaches the page map (#502).
                if (start_confirmed and not late and session_id and start_percent is not None
                        and db_reading.book.page_count):
                    _learn_start_page(db, key, db_reading.book, start_percent)
                curve = paper_map.curve_for(db_reading.book_id)
            media_l = (db_reading.media or '').lower()
            # A physical sitting counts paper pages even when the reading's media is
            # Ebook/Audio (#475).
            mt = 'physical' if is_phys_sitting else (
                'audiobook' if media_l in ('audio', 'audiobook') else 'ebook')
            frac = max(0.0, min(1.0, current_percent / 100.0))
            now_ms = int(_t.time() * 1000)
            # Canonical cross-format cursor (#256): convert this native fraction to a
            # story-relative fraction through the book's anchors, so opening another
            # format resumes at the same story point. Anchors unset → linear.
            bk = db_reading.book
            s_anchor, e_anchor = 0.0, 1.0
            if mt == 'ebook':
                if bk.content_start_pct is not None: s_anchor = bk.content_start_pct / 100.0
                if bk.content_end_pct is not None:   e_anchor = bk.content_end_pct / 100.0
            elif mt == 'physical' and bk.page_count:
                if bk.content_start_page is not None: s_anchor = bk.content_start_page / bk.page_count
                if bk.content_end_page is not None:   e_anchor = bk.content_end_page / bk.page_count
            elif mt == 'audiobook' and bk.audio_duration_seconds:
                if bk.content_start_seconds is not None: s_anchor = bk.content_start_seconds / bk.audio_duration_seconds
                if bk.content_end_seconds is not None:   e_anchor = bk.content_end_seconds / bk.audio_duration_seconds
            story_frac = (frac - s_anchor) / (e_anchor - s_anchor) if e_anchor > s_anchor else frac
            story_frac = max(0.0, min(1.0, story_frac))
            rec = {'progress': frac, 'updated': now_ms, 'mediaType': mt,
                   'storyFrac': story_frac, 'storyFmt': mt, 'source': 'greatreads'}
            if curve:       # the exact spot in the text, for the ebook and audiobook (#502)
                from ..ereader_api import _gr_bounds_for, _native_to_story
                rec['textFrac'] = paper_map.text_at(curve, frac * curve[-1][1])
                rec['storyFrac'] = _native_to_story(rec['textFrac'], _gr_bounds_for(key), 'ebook')
            rec = _j.dumps(rec)
            db.execute(_sql(
                "CREATE TABLE IF NOT EXISTS ereader_progress ("
                " book_key TEXT PRIMARY KEY, data TEXT NOT NULL, progress REAL, updated INTEGER)"))
            db.execute(_sql(
                "INSERT INTO ereader_progress(book_key,data,progress,updated) "
                "VALUES(:k,:d,:p,:u) ON CONFLICT(book_key) DO UPDATE SET "
                "data=excluded.data, progress=excluded.progress, updated=excluded.updated"),
                {"k": key, "d": rec, "p": frac, "u": now_ms})
            db.commit()
    except Exception as _e:
        db.rollback()
        print(f"cross-format progress mirror failed: {_e}")

    # Recalculate chains to update estimated end date
    calculator = ChainCalculator(db)
    calculator.recalculate_all_chains()

    # Reload with book data
    db_reading = db.query(Reading).options(
        joinedload(Reading.book)
    ).filter(Reading.id == reading_id).first()

    flush_dedup.remember(_fid)   # #370: applied → a replay of this id is a no-op
    return db_reading.to_dict()


@router.get("/{reading_id}/paper-start")
async def get_paper_start(reading_id: int, db: Session = Depends(get_db)):
    """Where the next paper sitting starts (#501). ``ask`` is true when the page is only a
    guess: another format moved the position since the last paper sitting, or there was none."""
    from sqlalchemy import text as _sql
    reading = db.query(Reading).filter(Reading.id == reading_id).first()
    if not reading:
        raise HTTPException(status_code=404, detail="Reading not found")
    try:
        been_on_paper = db.execute(_sql(
            "SELECT 1 FROM reading_activity WHERE book_key=:bk AND format='Physical' LIMIT 1"),
            {"bk": f"phys:{reading_id}"}).scalar()
    except Exception:       # the table is only created by the first logged reading
        been_on_paper = None
    from ..services import paper_map
    ask = not (been_on_paper and _position_set_on_paper(db, reading.book_id))
    page = reading.current_progress_page or 0
    if ask:
        # Work the guess out now: chapter pages may have been added since the last save.
        page = _guess_page(db, reading.book_id) or page
    return {"ask": ask, "percent": reading.current_progress_percent or 0, "page": page,
            "setup": paper_map.wants_setup(reading.book_id)}


def _guess_page(db: Session, book_id: int) -> Optional[int]:
    """The paper page where the ebook or audiobook was left, from the page map (#502)."""
    from sqlalchemy import text as _sql
    from ..services import paper_map
    curve = paper_map.curve_for(book_id)
    if not curve:
        return None
    rows = db.execute(_sql(
        "SELECT p.data FROM ereader_progress p JOIN external_imports e ON p.book_key = "
        "CASE e.source WHEN 'calibre' THEN e.external_id ELSE 'abs:' || e.external_id END "
        "WHERE e.book_id=:b AND e.source IN ('calibre','audiobookshelf') "
        "ORDER BY p.updated DESC LIMIT 1"), {"b": book_id}).fetchone()
    tf = paper_map.text_position(book_id, json.loads(rows[0])) if rows else None
    return round(paper_map.page_at(curve, tf)) if tf is not None else None


class PaperChapter(BaseModel):
    i: int
    page: int


class PaperMapUpdate(BaseModel):
    chapters: List[PaperChapter] = []
    skip: bool = False


def _paper_book_id(db: Session, reading_id: int) -> int:
    reading = db.query(Reading).filter(Reading.id == reading_id).first()
    if not reading:
        raise HTTPException(status_code=404, detail="Reading not found")
    return reading.book_id


# Plain `def`: reading the EPUB takes a second or two and must not hold up other requests.
@router.get("/{reading_id}/paper-map")
def get_paper_map(reading_id: int, db: Session = Depends(get_db)):
    """The book's chapters, with the three to ask start pages for (#502)."""
    from ..services import paper_map
    try:
        return paper_map.setup(_paper_book_id(db, reading_id))
    except HTTPException:
        raise
    except Exception as e:      # Calibre down, or an EPUB we can't read: never block reading
        print(f"paper map setup failed for reading {reading_id}: {e}")
        return {"available": False}


@router.put("/{reading_id}/paper-map")
def put_paper_map(reading_id: int, body: PaperMapUpdate, db: Session = Depends(get_db)):
    """Save chapter start pages, or remember that the reader skipped them."""
    from ..services import paper_map
    bid = _paper_book_id(db, reading_id)
    if body.skip:
        paper_map.skip(bid)
        return {"ok": True}
    try:
        paper_map.save_chapters(bid, [c.model_dump() for c in body.chapters])
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"ok": True}


@router.get("/{reading_id}/today-minutes")
async def get_reading_today_minutes(reading_id: int, db: Session = Depends(get_db)):
    """Today's logged physical reading minutes for this reading (#40). The popup
    loads this so 'Time read today' shows the running total it can edit up."""
    from sqlalchemy import text as _sql
    from datetime import date as _date
    try:
        m = db.execute(_sql(
            "SELECT COALESCE(SUM(minutes),0) FROM reading_activity "
            "WHERE book_key=:bk AND format='Physical' AND activity_date=:d"),
            {"bk": f"phys:{reading_id}", "d": _date.today().isoformat()}).scalar() or 0
    except Exception:
        m = 0
    return {"minutes": round(float(m))}


@router.delete("/{reading_id}")
async def delete_reading(reading_id: int, db: Session = Depends(get_db)):
    """Delete a reading while maintaining chain integrity."""
    db_reading = db.query(Reading).filter(Reading.id == reading_id).first()
    if not db_reading:
        raise HTTPException(status_code=404, detail="Reading not found")

    # CRITICAL: Update chain links BEFORE deleting to maintain chain integrity
    # Find all readings that point to this one
    readings_pointing_here = db.query(Reading).filter(Reading.id_previous == reading_id).all()

    # Update them to point to what this reading was pointing to
    for reading in readings_pointing_here:
        reading.id_previous = db_reading.id_previous

    # Commit the chain link updates before deletion
    db.commit()

    # Now safe to delete the reading
    db.delete(db_reading)
    db.commit()

    # Recalculate chains after deleting reading
    calculator = ChainCalculator(db)
    calculator.recalculate_all_chains()

    return {"message": "Reading deleted successfully"}


@router.post("/{reading_id}/finish")
async def finish_reading(reading_id: int, db: Session = Depends(get_db)):
    """Mark a reading as finished with today's date."""
    from datetime import date

    db_reading = db.query(Reading).filter(Reading.id == reading_id).first()
    if not db_reading:
        raise HTTPException(status_code=404, detail="Reading not found")

    if db_reading.date_finished_actual:
        raise HTTPException(status_code=400, detail="Reading is already finished")

    db_reading.date_finished_actual = date.today()
    # Finishing a previously-abandoned reading supersedes the DNF (#271).
    db_reading.date_dnf = None

    # If not started, set start date to today as well
    if not db_reading.date_started:
        db_reading.date_started = date.today()

    db.commit()
    db.refresh(db_reading)

    # Recalculate chains and start next book
    calculator = ChainCalculator(db)
    calculator.finish_reading_and_start_next(reading_id)

    # Reload with book data
    db_reading = db.query(Reading).options(
        joinedload(Reading.book)
    ).filter(Reading.id == reading_id).first()

    return db_reading.to_dict()


def _series_tbr_readings(db: Session, book_id: int) -> List[Reading]:
    """Not-started TBR readings for the OTHER books in this book's series (#271).

    'On the TBR' here = a planned, not-started reading (no start date, not finished,
    not DNF). Started/paused/finished reads of sibling books are left alone.
    """
    book = db.query(Book).filter(Book.id == book_id).first()
    if not book or not book.series:
        return []
    sibling_ids = [
        row[0] for row in db.query(Book.id).filter(
            Book.series == book.series, Book.id != book_id
        ).all()
    ]
    if not sibling_ids:
        return []
    return db.query(Reading).options(joinedload(Reading.book)).filter(
        Reading.book_id.in_(sibling_ids),
        Reading.date_started.is_(None),
        Reading.date_finished_actual.is_(None),
        Reading.date_dnf.is_(None),
    ).all()


def _delete_reading_keeping_chain(db: Session, reading: Reading):
    """Delete a reading, relinking any followers to its predecessor (chain integrity)."""
    for follower in db.query(Reading).filter(Reading.id_previous == reading.id).all():
        follower.id_previous = reading.id_previous
    db.delete(reading)


def _create_tbr_entry(db: Session, book_id: int, media: Optional[str]) -> int:
    """Create a fresh not-started (TBR) reading for a book, linked to the end of its
    format's chain — used to put a DNF'd book back on the TBR (#271)."""
    media = normalize_media_type(media)
    id_previous = None
    if media:
        # Link after the last non-terminal reading of this format (skip finished + DNF).
        same_media = [
            r for r in db.query(Reading).filter(
                Reading.media == media,
                Reading.date_finished_actual.is_(None),
                Reading.date_dnf.is_(None),
            ).all()
        ]
        if same_media:
            same_media.sort(key=lambda r: (
                r.date_est_start or r.date_started or date(2099, 1, 1), r.id))
            for r in same_media:
                if not any(o.id_previous == r.id for o in same_media):
                    id_previous = r.id
                    break
    new_reading = Reading(book_id=book_id, media=media, id_previous=id_previous)
    db.add(new_reading)
    db.commit()
    db.refresh(new_reading)
    return new_reading.id


@router.get("/{reading_id}/series-tbr")
async def get_series_tbr(reading_id: int, db: Session = Depends(get_db)):
    """How many OTHER books in this reading's series are sitting on the TBR (#271).

    Drives the DNF prompt that offers to clear the rest of a series you're abandoning.
    """
    reading = db.query(Reading).filter(Reading.id == reading_id).first()
    if not reading:
        raise HTTPException(status_code=404, detail="Reading not found")
    book = db.query(Book).filter(Book.id == reading.book_id).first()
    series = book.series if book else None
    tbr = _series_tbr_readings(db, reading.book_id)
    titles = sorted({r.book.title for r in tbr if r.book})
    return {"series": series, "count": len(titles), "titles": titles}


@router.post("/{reading_id}/dnf")
async def dnf_reading(
    reading_id: int,
    re_add_tbr: bool = False,
    remove_series_from_tbr: bool = False,
    db: Session = Depends(get_db),
):
    """Mark a reading Did-Not-Finish (abandoned) (#271).

    Keeps the reading entry + its sessions, does NOT count the book as finished (it
    stays "unread"), but freezes the current position so the portion read still
    credits words/pages fractionally in the stats. Unlike finishing, a DNF does NOT
    auto-start the next book in the chain (you're not necessarily continuing — often
    it's a series you're dropping). Two optional follow-ups:

    - ``re_add_tbr``: drop a fresh not-started entry for this book back on the TBR so
      you can restart it later.
    - ``remove_series_from_tbr``: clear the OTHER books of this book's series from the
      TBR (not-started entries only) — for when you're abandoning the whole series.
    """
    from datetime import date

    db_reading = db.query(Reading).filter(Reading.id == reading_id).first()
    if not db_reading:
        raise HTTPException(status_code=404, detail="Reading not found")

    if db_reading.date_finished_actual:
        raise HTTPException(status_code=400, detail="Cannot DNF a finished reading")
    if db_reading.date_dnf:
        raise HTTPException(status_code=400, detail="Reading is already marked DNF")

    db_reading.date_dnf = date.today()

    # You can only abandon something you've begun — backfill a start if missing so
    # the reading is a coherent journal entry.
    if not db_reading.date_started:
        db_reading.date_started = date.today()

    # Freeze the position (like pause) so the fractional word/page credit is stable
    # even if nothing was ever logged.
    if db_reading.current_percent is None:
        db_reading.current_percent = db_reading.current_progress_percent or 0.0

    # DNF and paused are mutually exclusive states.
    db_reading.date_paused = None

    book_id = db_reading.book_id
    media = db_reading.media
    db.commit()

    # Optionally clear the rest of the series off the TBR (not-started siblings only).
    series_removed = 0
    if remove_series_from_tbr:
        for r in _series_tbr_readings(db, book_id):
            _delete_reading_keeping_chain(db, r)
            series_removed += 1
        db.commit()

    # Optionally put this book back on the TBR as a fresh not-started entry.
    re_added = False
    if re_add_tbr:
        _create_tbr_entry(db, book_id, media)
        re_added = True

    # Refresh chain estimates — but do NOT auto-start the next book on a DNF (#271).
    calculator = ChainCalculator(db)
    calculator.recalculate_all_chains()

    db_reading = db.query(Reading).options(
        joinedload(Reading.book)
    ).filter(Reading.id == reading_id).first()

    result = db_reading.to_dict()
    result["dnf_actions"] = {
        "re_added_to_tbr": re_added,
        "series_removed_count": series_removed,
    }
    return result


@router.post("/{reading_id}/undnf")
async def undnf_reading(reading_id: int, db: Session = Depends(get_db)):
    """Resume an abandoned (DNF) reading — clears the DNF and returns it to
    in-progress, keeping the logged position (#271)."""
    db_reading = db.query(Reading).filter(Reading.id == reading_id).first()
    if not db_reading:
        raise HTTPException(status_code=404, detail="Reading not found")

    if not db_reading.date_dnf:
        raise HTTPException(status_code=400, detail="Reading is not marked DNF")

    db_reading.date_dnf = None

    db.commit()
    db.refresh(db_reading)

    # Back in the active set — recalculate chain estimates.
    calculator = ChainCalculator(db)
    calculator.recalculate_all_chains()

    db_reading = db.query(Reading).options(
        joinedload(Reading.book)
    ).filter(Reading.id == reading_id).first()

    return db_reading.to_dict()


@router.post("/{reading_id}/pause")
async def pause_reading(reading_id: int, db: Session = Depends(get_db)):
    """Pause a reading - freezes progress at current point."""
    from datetime import date

    db_reading = db.query(Reading).filter(Reading.id == reading_id).first()
    if not db_reading:
        raise HTTPException(status_code=404, detail="Reading not found")

    if not db_reading.is_started or db_reading.is_finished:
        raise HTTPException(status_code=400, detail="Can only pause in-progress readings")

    if db_reading.is_paused:
        raise HTTPException(status_code=400, detail="Reading is already paused")

    # Set pause date and freeze current progress
    db_reading.date_paused = date.today()

    # Store current progress if not already set
    if db_reading.current_percent is None:
        db_reading.current_percent = db_reading.current_progress_percent or 0.0

    db.commit()

    # Reload with book data
    db_reading = db.query(Reading).options(
        joinedload(Reading.book)
    ).filter(Reading.id == reading_id).first()

    return db_reading.to_dict()


@router.post("/{reading_id}/unpause")
async def unpause_reading(reading_id: int, db: Session = Depends(get_db)):
    """Unpause a reading - resumes progress calculation."""
    from datetime import date, timedelta

    db_reading = db.query(Reading).filter(Reading.id == reading_id).first()
    if not db_reading:
        raise HTTPException(status_code=404, detail="Reading not found")

    if not db_reading.is_paused:
        raise HTTPException(status_code=400, detail="Reading is not paused")

    # Calculate how long it was paused
    days_paused = (date.today() - db_reading.date_paused).days

    # Adjust start date forward by the paused duration
    # This makes it as if the reading started later
    db_reading.date_started = db_reading.date_started + timedelta(days=days_paused)

    # Clear pause date
    db_reading.date_paused = None

    db.commit()

    # Recalculate chains
    calculator = ChainCalculator(db)
    calculator.recalculate_all_chains()

    # Reload with book data
    db_reading = db.query(Reading).options(
        joinedload(Reading.book)
    ).filter(Reading.id == reading_id).first()

    return db_reading.to_dict()


@router.post("/{reading_id}/start")
async def start_reading(
    reading_id: int,
    start_date: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """Manually start a reading with an optional start date."""
    from datetime import date, datetime

    db_reading = db.query(Reading).filter(Reading.id == reading_id).first()
    if not db_reading:
        raise HTTPException(status_code=404, detail="Reading not found")

    if db_reading.is_started:
        raise HTTPException(status_code=400, detail="Reading is already started")

    # Parse start date or use today
    if start_date:
        try:
            parsed_date = datetime.strptime(start_date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    else:
        parsed_date = date.today()

    db_reading.date_started = parsed_date

    db.commit()

    # Recalculate chains
    calculator = ChainCalculator(db)
    calculator.recalculate_all_chains()

    # Reload with book data
    db_reading = db.query(Reading).options(
        joinedload(Reading.book)
    ).filter(Reading.id == reading_id).first()

    return db_reading.to_dict()


@router.post("/reorder")
async def reorder_readings(
    reading_id: int,
    new_position: int,
    db: Session = Depends(get_db)
):
    """Reorder a reading in the chain."""
    reading = db.query(Reading).filter(Reading.id == reading_id).first()
    if not reading:
        raise HTTPException(status_code=404, detail="Reading not found")

    calculator = ChainCalculator(db)
    calculator.reorder_reading(reading_id, new_position)

    return {"message": "Reading reordered successfully"}


@router.post("/bulk-reorder")
async def bulk_reorder_readings(
    reading_ids: List[int],
    db: Session = Depends(get_db)
):
    """Bulk reorder readings based on a new order of IDs.

    The reading_ids list should contain all unfinished reading IDs in the desired order.
    This will rebuild the chains and recalculate dates.
    """
    # Get all the readings
    readings_dict = {r.id: r for r in db.query(Reading).filter(Reading.id.in_(reading_ids)).all()}

    # Verify all IDs exist
    if len(readings_dict) != len(reading_ids):
        raise HTTPException(status_code=404, detail="Some readings not found")

    # Create ordered list
    ordered_readings = [readings_dict[rid] for rid in reading_ids]

    # Rebuild chains from this new order
    calculator = ChainCalculator(db)
    calculator._rebuild_chains_from_order(ordered_readings)
    calculator.recalculate_all_chains()

    return {"message": "Readings reordered successfully"}


class BulkFormatUpdate(BaseModel):
    reading_ids: List[int]
    new_format: str


@router.post("/bulk-update-format")
async def bulk_update_format(payload: BulkFormatUpdate, db: Session = Depends(get_db)):
    """Bulk change the format/media of multiple readings.

    Moves each reading into the chain for the new format, preserving its
    relative position (by estimated start date) within the target format.
    """
    new_format = normalize_media_type(payload.new_format)
    valid_formats = {'Ebook', 'Audio', 'Physical'}
    if new_format not in valid_formats:
        raise HTTPException(status_code=400, detail=f"Invalid format: {payload.new_format}")

    readings = db.query(Reading).filter(Reading.id.in_(payload.reading_ids)).all()
    if len(readings) != len(set(payload.reading_ids)):
        raise HTTPException(status_code=404, detail="Some readings not found")

    calculator = ChainCalculator(db)
    changed = 0
    for reading in readings:
        old_media = reading.media
        if old_media == new_format:
            continue
        reading.media = new_format
        db.commit()
        # Move the reading into the new format's chain (handles IP/NS positioning,
        # chain relinking, and WPD-based estimate recalculation).
        calculator.handle_format_change(reading.id, old_media, new_format)
        changed += 1

    return {"message": f"Updated format for {changed} readings", "changed": changed}
