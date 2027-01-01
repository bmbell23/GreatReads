"""Book management API routes."""

import os
import json
from datetime import date
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File, Request, Body
from sqlalchemy.orm import Session
import shutil
from pathlib import Path
import httpx
from pydantic import BaseModel

from ..database import get_db
from ..models.book import Book, BookCreate, BookUpdate, BookResponse
from ..models.reading import Reading
from ..models.tag import Tag, book_tags
from ..models.inventory import Inventory
from ..models.external_import import ExternalImport
from ..models.book_contributor import BookContributor  # noqa: F401 — register table for create_tables (#192)
from ..models.content_anchor_auto import ContentAnchorAuto  # #359
from ..models.user import User
from ..config import settings
from ..auth import get_current_user
from ._book_enrich import enrich_book_dict

router = APIRouter()


def get_or_create_tags(db: Session, tag_names: List[str]) -> List[Tag]:
    """Get existing tags or create new ones."""
    tags = []
    for tag_name in tag_names:
        tag_name = tag_name.strip()
        if not tag_name:
            continue
        # Try to find existing tag (case-insensitive)
        tag = db.query(Tag).filter(Tag.name.ilike(tag_name)).first()
        if not tag:
            # Create new tag
            tag = Tag(name=tag_name)
            db.add(tag)
            db.flush()  # Flush to get the ID
        tags.append(tag)
    return tags


@router.get("/")
async def get_books(
    request: Request,
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=10000),
    search: Optional[str] = Query(None),
    author: Optional[str] = Query(None),
    series: Optional[str] = Query(None),
    genre: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get books with optional filtering."""
    query = db.query(Book)

    if search:
        query = query.filter(Book.title.ilike(f"%{search}%"))

    if author:
        query = query.filter(
            (Book.author_name_first.ilike(f"%{author}%")) |
            (Book.author_name_second.ilike(f"%{author}%"))
        )

    if series:
        query = query.filter(Book.series.ilike(f"%{series}%"))

    if genre:
        query = query.filter(Book.genre.ilike(f"%{genre}%"))

    books = query.offset(skip).limit(limit).all()

    # Enrich with reading information
    enriched_books = []
    for book in books:
        book_data = book.to_dict()
        # Check if book has been read
        readings = db.query(Reading).filter(Reading.book_id == book.id).all()
        book_data["is_read"] = any(r.date_finished_actual for r in readings)

        # Add cover version for cache busting
        if book.cover:
            cover_path = settings.covers_dir / f"{book.id}.jpg"
            if cover_path.exists():
                book_data["cover_version"] = int(os.path.getmtime(cover_path))
            else:
                book_data["cover_version"] = 0
        else:
            book_data["cover_version"] = 0

        enriched_books.append(book_data)

    return enriched_books


# Static paths MUST be declared before the dynamic /{book_id} route below, or
# FastAPI parses e.g. "backfill-status" as a book_id (422). (#166)
@router.get("/backfill-status")
async def backfill_status(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Metadata backfill sweep status for Settings (#166): how many library books still
    need fields, plus the current (UI-configurable) cadence/batch config."""
    import os
    from ..services.metadata_backfill_service import candidate_query, effective_batch, effective_interval
    from ..services.job_status import snapshot
    job = snapshot(getattr(request.app.state, "scheduler", None))["jobs"].get("metadata_backfill", {})
    return {
        "candidates": candidate_query(db).count(),
        "batch_size": effective_batch(db),
        "interval_min": effective_interval(db),
        "google_key": bool(os.environ.get("GOOGLE_BOOKS_API_KEY")),
        # Last scheduled run + next one, so a stalled sweep shows in Settings (#341).
        "last_end": job.get("last_end"),
        "last_ok": job.get("last_ok"),
        "last_error": job.get("last_error"),
        "last_result": job.get("last_result"),
        "next_run": job.get("next_run"),
    }


# Plain `def` (not async) so FastAPI runs the ~10s find_duplicates in its threadpool instead
# of blocking the event loop (#363). The heavy work uses its own session, created in the
# worker thread, rather than the request-scoped one.
@router.get("/duplicates")
def wishlist_duplicates(
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Wishlist books that duplicate an owned book + blank-title junk rows (#216)."""
    from ..database import SessionLocal
    from ..services.dedup_service import find_duplicates, find_blank
    from ..services.dedup_service import data_fingerprint, set_count_cache
    work_db = SessionLocal()
    try:
        fp = data_fingerprint(work_db)
        pairs = find_duplicates(work_db)
        set_count_cache(len(pairs), fp)   # #346: a fresh compute refreshes the nav-badge cache
        return {"pairs": pairs, "blank": find_blank(work_db)}
    finally:
        work_db.close()


# #346: cheap count for the nav badge + Settings banner (cached in-process, ~10 min).
# #363: never computes inline -- returns the cache (None while cold) and refreshes it in a
# background thread when stale; {"count": int|None, "computing": bool}.
@router.get("/duplicates/count")
def duplicates_count(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    from ..services.dedup_service import cached_count
    return cached_count(db)


class DismissRequest(BaseModel):
    a: int
    b: int


@router.post("/duplicates/dismiss")
async def dismiss_duplicate(
    request: Request,
    body: DismissRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """'Not a duplicate' (#346): remember the pair so find_duplicates stops listing it."""
    from ..services.dedup_service import dismiss_pair
    if body.a == body.b:
        raise HTTPException(status_code=400, detail="Need two different books")
    return {"dismissed": dismiss_pair(db, body.a, body.b)}


@router.post("/purge-blank")
async def purge_blank_books(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete the deletable blank-title rows (#216). The list is recomputed server-side;
    the SQLite file is backed up first and nothing is deleted if that fails."""
    from ..database import engine
    from ..services.dedup_service import purge_blank
    from ..services.event_log_service import log_event
    try:
        res = purge_blank(db, engine.url.database)
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Purge aborted: {exc}")
    log_event("library", "purge_blank", level="success",
              detail={"deleted": res["deleted"], "backup": res["backup"]})
    return res


class BackfillConfig(BaseModel):
    batch_size: int
    interval_min: int


@router.post("/backfill-config")
async def backfill_config(
    request: Request,
    payload: BackfillConfig,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Persist the backfill batch size + interval and reschedule the live sweep (#166)."""
    from ..services.metadata_backfill_service import set_setting, SETTING_BATCH, SETTING_INTERVAL
    b = max(1, min(200, int(payload.batch_size)))
    iv = max(5, min(1440, int(payload.interval_min)))
    set_setting(db, SETTING_BATCH, b)
    set_setting(db, SETTING_INTERVAL, iv)
    rescheduled = False
    sched = getattr(request.app.state, "scheduler", None)
    if sched is not None:
        try:
            from apscheduler.triggers.interval import IntervalTrigger
            sched.reschedule_job("metadata_backfill", trigger=IntervalTrigger(minutes=iv))
            rescheduled = True
        except Exception:
            pass
    return {"batch_size": b, "interval_min": iv, "rescheduled": rescheduled}


@router.post("/backfill-run")
async def backfill_run(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Trigger one metadata backfill batch on demand from Settings (#166)."""
    from ..services.metadata_backfill_service import backfill_batch
    return backfill_batch(db)


@router.post("/upgrade-covers")
async def upgrade_covers(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Find low-resolution covers and replace them with Apple Books hi-res (#165)."""
    from ..services.cover_upgrade_service import upgrade_low_res
    return upgrade_low_res(db)


# ── Genre management (#167) — list / merge / rename / delete, on the Tag store ──
@router.get("/genres-list")
async def genres_list(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """All genres (Tag names) with how many books use each, for Settings management."""
    from sqlalchemy import func as _func
    rows = (db.query(Tag.name, _func.count(book_tags.c.book_id))
            .outerjoin(book_tags, book_tags.c.tag_id == Tag.id)
            .group_by(Tag.id).order_by(Tag.name).all())
    return {"genres": [{"name": n, "count": c} for (n, c) in rows]}


class GenreMergeRequest(BaseModel):
    from_name: str
    into_name: str


@router.post("/genres/merge")
async def genres_merge(
    request: Request,
    payload: GenreMergeRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Merge one genre into another: move every book onto the target genre, then drop
    the source genre (#167). Case-insensitive; no-op if they're the same."""
    src = db.query(Tag).filter(Tag.name.ilike(payload.from_name.strip())).first()
    if not src:
        raise HTTPException(status_code=404, detail="Genre not found")
    dst = get_or_create_tags(db, [payload.into_name.strip()])[0]
    if dst.id == src.id:
        return {"merged": 0}
    moved = 0
    for book in list(src.books):
        if dst not in book.tags:
            book.tags.append(dst)
        book.tags.remove(src)
        if book.genre and book.genre.lower() == src.name.lower():
            book.genre = dst.name
        moved += 1
    db.delete(src)
    db.commit()
    return {"merged": moved, "into": dst.name}


class GenreRenameRequest(BaseModel):
    name: str
    new_name: str


@router.post("/genres/rename")
async def genres_rename(
    request: Request,
    payload: GenreRenameRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Rename a genre. If the new name already exists, this becomes a merge (#167)."""
    tag = db.query(Tag).filter(Tag.name.ilike(payload.name.strip())).first()
    if not tag:
        raise HTTPException(status_code=404, detail="Genre not found")
    new = payload.new_name.strip()
    if not new:
        raise HTTPException(status_code=400, detail="New name required")
    existing = db.query(Tag).filter(Tag.name.ilike(new), Tag.id != tag.id).first()
    if existing:
        return await genres_merge(request, GenreMergeRequest(from_name=tag.name, into_name=new), db, current_user)
    old = tag.name
    tag.name = new
    for book in list(tag.books):
        if book.genre and book.genre.lower() == old.lower():
            book.genre = new
    db.commit()
    return {"renamed": new}


class GenreDeleteRequest(BaseModel):
    name: str


@router.post("/genres/delete")
async def genres_delete(
    request: Request,
    payload: GenreDeleteRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete a genre from all books (#167)."""
    tag = db.query(Tag).filter(Tag.name.ilike(payload.name.strip())).first()
    if not tag:
        raise HTTPException(status_code=404, detail="Genre not found")
    n = len(tag.books)
    db.delete(tag)   # cascades the book_tags rows
    db.commit()
    return {"deleted": tag.name, "books_affected": n}


class GenreMergeMultiRequest(BaseModel):
    from_names: List[str]
    into_name: str


@router.post("/genres/merge-multi")
async def genres_merge_multi(
    request: Request,
    payload: GenreMergeMultiRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Merge several genres into one target in a single pass (#167). Books move to the
    target; each source genre is removed. The target never removes itself."""
    dst = get_or_create_tags(db, [payload.into_name.strip()])[0]
    merged = 0
    for fn in payload.from_names:
        src = db.query(Tag).filter(Tag.name.ilike((fn or "").strip())).first()
        if not src or src.id == dst.id:
            continue
        for book in list(src.books):
            if dst not in book.tags:
                book.tags.append(dst)
            book.tags.remove(src)
            if book.genre and book.genre.lower() == src.name.lower():
                book.genre = dst.name
        db.delete(src)
        merged += 1
    db.commit()
    return {"genres_merged": merged, "into": dst.name}


class GenreNamesRequest(BaseModel):
    names: List[str]


@router.post("/genres/delete-multi")
async def genres_delete_multi(
    request: Request,
    payload: GenreNamesRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete several genres from all books at once (#167)."""
    deleted = 0
    for name in payload.names:
        tag = db.query(Tag).filter(Tag.name.ilike((name or "").strip())).first()
        if tag:
            db.delete(tag)
            deleted += 1
    db.commit()
    return {"genres_deleted": deleted}


@router.get("/cover-by-title")
async def cover_by_title(title: str, author: str = "", db: Session = Depends(get_db)):
    """Resolve (title, author) to OUR stored cover image (#223). Lets the
    audiobook player always show the GreatReads cover regardless of ABS artwork
    (subtitle-tolerant matching per #204). 404 when no confident match/cover —
    the caller falls back to its own art. Unauthenticated by design, like the
    /static/covers files it serves."""
    from .libby import _core_tokens, _title_sim, _tokens
    in_t, in_a, in_core = _tokens(title), _tokens(author or ""), _core_tokens(title)
    if not in_t:
        raise HTTPException(status_code=404, detail="No title")
    best, best_sim = None, 0.0
    for b in db.query(Book).filter(Book.cover == True).all():  # noqa: E712
        sim = _title_sim(in_t, in_core, _tokens(b.title), _core_tokens(b.title))
        if sim < 0.6:
            continue
        if in_a:
            at = _tokens(((b.author_name_first or "") + " " + (b.author_name_second or "")).strip())
            if at:
                au = len(in_a | at)
                asim = len(in_a & at) / au if au else 0.0
                if asim < 0.34 and sim < 0.9:
                    continue   # title-only coincidence without author agreement
        if sim > best_sim:
            best, best_sim = b, sim
    if best is None:
        raise HTTPException(status_code=404, detail="No matching cover")
    p = settings.covers_dir / f"{best.id}.jpg"
    if not p.exists():
        raise HTTPException(status_code=404, detail="Cover file missing")
    from fastapi.responses import FileResponse
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})


def _join_authors(names: list) -> str:
    """Join author display names for a single header line: 'A', 'A & B', 'A, B & C'."""
    names = [n for n in (names or []) if n]
    if len(names) <= 1:
        return names[0] if names else ""
    if len(names) == 2:
        return f"{names[0]} & {names[1]}"
    return ", ".join(names[:-1]) + f" & {names[-1]}"


@router.get("/authors-by-title")
async def authors_by_title(title: str, author: str = "", db: Session = Depends(get_db)):
    """Resolve (title, author) to the ORDERED author list of OUR matching book (#281),
    so the audiobook player can show co-authors (from book_contributors) instead of the
    single primary name it receives in the URL. Subtitle-tolerant match like
    cover-by-title; falls back to the book's denormalized author, then to the passed-in
    author. Unauthenticated by design, like cover-by-title."""
    from .libby import _core_tokens, _title_sim, _tokens
    from ..services.contributor_service import contributors_for
    fallback = (author or "").strip()
    in_t, in_a, in_core = _tokens(title), _tokens(author or ""), _core_tokens(title)
    if not in_t:
        return {"authors": [fallback] if fallback else [], "display": fallback}
    best, best_sim = None, 0.0
    for b in db.query(Book).all():
        sim = _title_sim(in_t, in_core, _tokens(b.title), _core_tokens(b.title))
        if sim < 0.6:
            continue
        if in_a:
            at = _tokens(((b.author_name_first or "") + " " + (b.author_name_second or "")).strip())
            if at:
                au = len(in_a | at)
                asim = len(in_a & at) / au if au else 0.0
                if asim < 0.34 and sim < 0.9:
                    continue   # title-only coincidence without author agreement
        if sim > best_sim:
            best, best_sim = b, sim
    names = []
    if best is not None:
        names = [a["name"] for a in contributors_for(db, best.id)["authors"] if a.get("name")]
        if not names and best.author:
            names = [best.author]
    if not names and fallback:
        names = [fallback]
    return {"authors": names, "display": _join_authors(names)}


@router.get("/{book_id}")
async def get_book(
    request: Request,
    book_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get a specific book."""
    book = db.query(Book).filter(Book.id == book_id).first()
    if not book:
        raise HTTPException(status_code=404, detail="Book not found")
    book_dict = book.to_dict()

    # Add inventory data separately to avoid circular references
    if book.inventory:
        book_dict["inventory"] = [{
            "id": inv.id,
            "book_id": inv.book_id,
            "owned_audio": inv.owned_audio,
            "owned_ebook": inv.owned_ebook,
            "owned_physical": inv.owned_physical,
            "date_purchased": inv.date_purchased.isoformat() if inv.date_purchased else None,
            "location": inv.location,
            "read_status": inv.read_status,
            "read_count": inv.read_count,
            "isbn_10": inv.isbn_10,
            "isbn_13": inv.isbn_13,
        } for inv in book.inventory]
    else:
        book_dict["inventory"] = []

    # #359: reader-detected story bounds (shown in Edit Book when there's no manual value)
    try:
        auto = db.query(ContentAnchorAuto).filter(ContentAnchorAuto.book_id == book_id).first()
    except Exception:
        auto = None   # table not created yet
    if auto:
        try:
            titles = json.loads(auto.toc_titles) if auto.toc_titles else []
        except Exception:
            titles = []
        book_dict["content_auto"] = {"start_pct": auto.start_pct, "end_pct": auto.end_pct,
                                     "titles": titles}
    else:
        book_dict["content_auto"] = None

    return book_dict


@router.get("/{book_id}/details")
async def get_book_details(
    request: Request,
    book_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Fully-enriched book for the shared book popup (#120 Phase 2): the same shape the
    Library/TBR feeds pass to GreatReads.openBookActions — book fields + author + readings
    + inventory + calibre_id/abs_id — so the popup can open ANY book by id (series siblings,
    author's other books) without the page having loaded it."""
    book = db.query(Book).filter(Book.id == book_id).first()
    if not book:
        raise HTTPException(status_code=404, detail="Book not found")
    d = book.to_dict()   # includes id/title/author/series/universe/series_number/counts
    readings = db.query(Reading).filter(Reading.book_id == book_id).all()
    d["readings"] = [r.to_dict() for r in readings]
    enrich_book_dict(d, book.id, db)   # inventory, media_owned, calibre_id, abs_id, read_count
    from ..services.contributor_service import contributors_for
    d["contributors"] = contributors_for(db, book_id)   # #192 primary + additional authors/narrators
    return d


class ContributorItem(BaseModel):
    first: Optional[str] = None
    last: Optional[str] = None
    name: Optional[str] = None


class ContributorsRequest(BaseModel):
    authors: List[ContributorItem] = []
    narrators: List[ContributorItem] = []


@router.post("/contributors/backfill")
async def contributors_backfill(db: Session = Depends(get_db),
                                current_user: User = Depends(get_current_user)):
    """One-time: seed book_contributors from existing primary author + narrator(s) (#192)."""
    from ..services.contributor_service import backfill_all
    return backfill_all(db)


class BulkAddContributorRequest(BaseModel):
    book_ids: List[int]
    role: str                # 'author' | 'narrator'
    first: Optional[str] = None
    last: Optional[str] = None


@router.post("/contributors/bulk-add")
async def bulk_add_contributor_route(payload: BulkAddContributorRequest,
                                     db: Session = Depends(get_db),
                                     current_user: User = Depends(get_current_user)):
    """Add one author/narrator to many books at once (#192 bulk)."""
    from ..services.contributor_service import bulk_add_contributor
    return bulk_add_contributor(db, payload.book_ids, payload.role, payload.first, payload.last)


@router.post("/contributors/bulk-set-primary")
async def bulk_set_primary_route(payload: BulkAddContributorRequest,
                                 db: Session = Depends(get_db),
                                 current_user: User = Depends(get_current_user)):
    """Set/replace the primary author or narrator across many books (#192 bulk)."""
    from ..services.contributor_service import bulk_set_primary
    return bulk_set_primary(db, payload.book_ids, payload.role, payload.first, payload.last)


@router.get("/{book_id}/contributors")
async def get_contributors(book_id: int, db: Session = Depends(get_db),
                           current_user: User = Depends(get_current_user)):
    """A book's authors + narrators (primary-first) for the edit modal (#192)."""
    from ..services.contributor_service import contributors_for
    return contributors_for(db, book_id)


@router.post("/{book_id}/contributors")
async def set_contributors(book_id: int, payload: ContributorsRequest,
                           db: Session = Depends(get_db),
                           current_user: User = Depends(get_current_user)):
    """Replace a book's authors + narrators (index 0 = primary), from the edit modal (#192)."""
    from ..services.contributor_service import set_book_contributors
    try:
        return set_book_contributors(
            db, book_id,
            [i.model_dump() for i in payload.authors],
            [i.model_dump() for i in payload.narrators])
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
@router.post("/", response_model=BookResponse)
async def create_book(
    request: Request,
    book: BookCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Create a new book."""
    book_data = book.model_dump(exclude={'tags'})
    db_book = Book(**book_data)

    # Handle tags
    if book.tags:
        db_book.tags = get_or_create_tags(db, book.tags)

    db.add(db_book)
    db.commit()
    db.refresh(db_book)
    # Serialize via to_dict so tags render as names — returning the ORM object would
    # make BookResponse's List[str] tags validation choke on Tag objects (500).
    return db_book.to_dict()


@router.put("/{book_id}", response_model=BookResponse)
async def update_book(
    request: Request,
    book_id: int,
    book: BookUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Update a book."""
    db_book = db.query(Book).filter(Book.id == book_id).first()
    if not db_book:
        raise HTTPException(status_code=404, detail="Book not found")

    update_data = book.model_dump(exclude_unset=True, exclude={'tags'})
    # The edit form sends every field, so only a CHANGED count is one he typed (#558).
    # Clearing it lets the next sync fill it from the ebook again.
    if "word_count" in update_data and update_data["word_count"] != db_book.word_count:
        db_book.word_count_source = "typed" if update_data["word_count"] else None
    for field, value in update_data.items():
        setattr(db_book, field, value)

    # Handle tags if provided
    if book.tags is not None:
        db_book.tags = get_or_create_tags(db, book.tags)

    db.commit()
    db.refresh(db_book)
    return db_book.to_dict()   # tags as names → avoids BookResponse List[str] 500


@router.delete("/{book_id}")
async def delete_book(
    request: Request,
    book_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete a book (cascades readings + inventory; also clears cover files)."""
    db_book = db.query(Book).filter(Book.id == book_id).first()
    if not db_book:
        raise HTTPException(status_code=404, detail="Book not found")

    db.delete(db_book)
    db.commit()
    # tidy up cover files so we don't leave orphans behind (#95)
    for p in (settings.covers_dir / f"{book_id}.jpg",
              Path("/app/data/covers_thumb") / f"{book_id}.jpg"):
        try:
            p.unlink(missing_ok=True)
        except Exception:
            pass
    return {"message": "Book deleted successfully"}


class MergeRequest(BaseModel):
    """Merge the loser book into the survivor (#131). ``fields`` optionally carries
    per-field chosen values to write onto the survivor (field-by-field compare)."""
    survivor_id: int
    loser_id: int
    fields: Optional[dict] = None


# Scalar book columns the merge can carry over / let the user pick.
# #290: the audio columns and the #10 content anchors belong here too — the loser is
# usually the ABS-created record, so narrator/audio_duration_seconds live ONLY on the
# row about to be deleted, and audio_duration_seconds is the denominator for audiobook
# progress + anchor fractions (readings.py, ereader_api.py). Dropping it left the
# survivor owning audio with no length.
_MERGE_SCALARS = (
    "title", "author_name_first", "author_name_second", "author_gender",
    "word_count", "page_count", "date_published", "universe", "series",
    "series_number", "genre", "isbn_id",
    "narrator", "audio_duration_seconds", "description", "public_rating",
    "content_start_pct", "content_end_pct", "content_start_page",
    "content_end_page", "content_start_seconds", "content_end_seconds",
)


@router.post("/merge")
async def merge_books(
    request: Request,
    body: MergeRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Merge ``loser_id`` into ``survivor_id`` (#131): OR inventory ownership, move
    external links + readings + tags + contributors onto the survivor, fill/override
    survivor scalar fields, adopt the loser's cover when the survivor lacks one, then
    delete the loser.

    reading_sessions / reading_activity / ereader_progress / ereader_highlights key off
    the external (Calibre/ABS) id, not the GreatReads book id, so they follow the moved
    external_imports automatically — no repoint needed."""
    if body.survivor_id == body.loser_id:
        raise HTTPException(status_code=400, detail="Cannot merge a book into itself")
    survivor = db.query(Book).filter(Book.id == body.survivor_id).first()
    loser = db.query(Book).filter(Book.id == body.loser_id).first()
    if not survivor or not loser:
        raise HTTPException(status_code=404, detail="Book not found")

    chosen = body.fields or {}

    # 1) Inventory — OR ownership into the survivor (create a row if it has none),
    #    coalescing ISBNs / shelf location from the loser where the survivor is blank.
    s_inv = db.query(Inventory).filter_by(book_id=survivor.id).first()
    l_inv = db.query(Inventory).filter_by(book_id=loser.id).first()
    if l_inv:
        if not s_inv:
            s_inv = Inventory(book_id=survivor.id)
            db.add(s_inv)
        s_inv.owned_audio = bool(s_inv.owned_audio or l_inv.owned_audio)
        s_inv.owned_ebook = bool(s_inv.owned_ebook or l_inv.owned_ebook)
        s_inv.owned_physical = bool(s_inv.owned_physical or l_inv.owned_physical)
        s_inv.graphic_audio = bool(getattr(s_inv, "graphic_audio", False) or getattr(l_inv, "graphic_audio", False))
        s_inv.owned_in_library = bool(getattr(s_inv, "owned_in_library", False) or getattr(l_inv, "owned_in_library", False))
        for f in ("isbn_10", "isbn_13", "location", "shelf_bookshelf",
                  "shelf_shelf", "shelf_position", "date_purchased"):
            if getattr(s_inv, f, None) in (None, "") and getattr(l_inv, f, None) not in (None, ""):
                setattr(s_inv, f, getattr(l_inv, f))
        db.delete(l_inv)

    # 2) Move external links + readings onto the survivor.
    for ext in db.query(ExternalImport).filter_by(book_id=loser.id).all():
        ext.book_id = survivor.id
        ext.action = ext.action or "linked"
    for rd in db.query(Reading).filter_by(book_id=loser.id).all():
        rd.book_id = survivor.id
    # Tags (m2m): union onto the survivor.
    for t in list(loser.tags):
        if t not in survivor.tags:
            survivor.tags.append(t)
    loser.tags = []

    # 2b) Contributors (#192): move the loser's authors/narrators over, deduped on
    #     (role, normalized name). book_contributors has no ON DELETE CASCADE and Book
    #     has no relationship for it, so anything left behind is ORPHANED — and since
    #     books.id is a plain rowid (max+1, no AUTOINCREMENT), deleting the highest id
    #     lets the NEXT new book be born into those orphans (#290). So: move what's
    #     new, hard-delete the rest. The survivor keeps its own primary.
    def _cname(c) -> str:
        return " ".join(f"{c.first or ''} {c.last or ''}".split()).lower()

    s_contribs = db.query(BookContributor).filter_by(book_id=survivor.id).all()
    seen = {(c.role, _cname(c)) for c in s_contribs}
    has_primary = {c.role for c in s_contribs if c.is_primary}
    last_pos: dict = {}
    for c in s_contribs:
        last_pos[c.role] = max(last_pos.get(c.role, -1), c.position or 0)
    for c in (db.query(BookContributor).filter_by(book_id=loser.id)
              .order_by(BookContributor.role, BookContributor.is_primary.desc(),
                        BookContributor.position, BookContributor.id).all()):
        key = (c.role, _cname(c))
        if key[1] and key not in seen:
            seen.add(key)
            last_pos[c.role] = last_pos.get(c.role, -1) + 1
            c.book_id = survivor.id
            c.position = last_pos[c.role]
            if c.role in has_primary:
                c.is_primary = False        # demote — the survivor already has one
            elif c.is_primary:
                has_primary.add(c.role)
        else:
            db.delete(c)                    # duplicate or nameless — never orphan it

    # 3) Scalar fields: apply user-chosen values, else fill survivor gaps from loser.
    #    The UI sends chosen values as JSON, so date_published arrives as a string —
    #    coerce it to a Python date or the SQLite Date column rejects it on flush.
    from ..services.import_service import _coerce_date, _split_author
    old_count = survivor.word_count
    for f in _MERGE_SCALARS:
        if f in chosen:
            val = _coerce_date(chosen[f]) if f == "date_published" else chosen[f]
            setattr(survivor, f, val)
        elif getattr(survivor, f, None) in (None, "", 0) and getattr(loser, f, None) not in (None, "", 0):
            setattr(survivor, f, getattr(loser, f))
    if survivor.word_count != old_count:   # the count's source travels with it (#558)
        survivor.word_count_source = (
            loser.word_count_source if survivor.word_count == loser.word_count else "typed")

    # 3b) Keep contributors in step with the scalars (#290): if step 3 just adopted the
    #     loser's narrator, mirror it into book_contributors too, or the merged book has
    #     a narrator on the card and none in the edit modal / contributor search (#192).
    narrator_name = " ".join((survivor.narrator or "").split())
    if narrator_name:
        rows = db.query(BookContributor).filter_by(book_id=survivor.id, role="narrator").all()
        if not any(_cname(r) == narrator_name.lower() for r in rows):
            f, l = _split_author(narrator_name)
            db.add(BookContributor(
                book_id=survivor.id, role="narrator", first=f or None, last=l or None,
                is_primary=not any(r.is_primary for r in rows),
                position=max([r.position or 0 for r in rows], default=-1) + 1))

    # 4) Cover: adopt the loser's if the survivor has none (or the user picked it).
    if (chosen.get("cover") == "loser" or not survivor.cover) and loser.cover:
        src = settings.covers_dir / f"{loser.id}.jpg"
        dst = settings.covers_dir / f"{survivor.id}.jpg"
        try:
            if src.exists():
                shutil.copyfile(src, dst)
                survivor.cover = True
        except Exception:
            pass

    # Flush the repoints, then reload the loser so its (now-empty) relationship
    # collections don't cascade-delete the rows we just moved, and delete it.
    db.flush()
    db.expire(loser)
    db.delete(loser)
    db.commit()
    from ..services.dedup_service import invalidate_count_cache
    invalidate_count_cache()   # #346: the nav-badge duplicate count is now stale

    for p in (settings.covers_dir / f"{loser.id}.jpg",
              Path("/app/data/covers_thumb") / f"{loser.id}.jpg"):
        try:
            p.unlink(missing_ok=True)
        except Exception:
            pass
    return {"message": "merged", "survivor_id": survivor.id, "removed_id": loser.id}


class BulkUpdateRequest(BaseModel):
    """Bulk-edit payload (#93): apply the given fields to every listed book.
    Only the fields present here are written; omit a field to leave it untouched."""
    ids: List[int]
    title: Optional[str] = None
    author_name_first: Optional[str] = None
    author_name_second: Optional[str] = None
    series: Optional[str] = None
    series_number: Optional[float] = None
    universe: Optional[str] = None
    genre: Optional[str] = None
    date_published: Optional[date] = None   # #221 — bulk-set the release date
    # Genres as a set (#160): union into each book's genres ('add') or overwrite them
    # ('replace'). Sent alongside/instead of the scalar fields.
    genres: Optional[List[str]] = None
    genres_mode: Optional[str] = None   # 'add' | 'replace'


class IdsRequest(BaseModel):
    ids: List[int]


@router.post("/genres-summary")
async def genres_summary(
    request: Request,
    payload: IdsRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Genres across a selection (#160): which are on ALL the books (common) vs only
    some (partial), so the bulk-edit screen can show the shared starting point."""
    books = db.query(Book).filter(Book.id.in_(payload.ids)).all()
    n = len(books)
    if not n:
        return {"count": 0, "common": [], "partial": []}
    from collections import Counter
    cnt: Counter = Counter()
    for b in books:
        for t in b.tags:
            cnt[t.name] += 1
    common = sorted([name for name, c in cnt.items() if c == n], key=str.lower)
    partial = sorted([name for name, c in cnt.items() if c < n], key=str.lower)
    return {"count": n, "common": common, "partial": partial}


@router.post("/bulk-update")
async def bulk_update_books(
    request: Request,
    payload: BulkUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Set shared field(s) across many books at once (#93). A field is applied only if
    it was sent (exclude_unset); send an empty string to deliberately clear a field.
    Genres (#160) apply as a set: 'add' unions the given names into each book, 'replace'
    overwrites each book's genres with exactly the given set (empty = clear)."""
    fields = payload.model_dump(exclude_unset=True, exclude={'ids', 'genres', 'genres_mode'})
    # treat "" as an explicit clear → None; absent fields were already dropped above
    fields = {k: (None if v == "" else v) for k, v in fields.items()}
    # genres apply when a mode was chosen (replace can legitimately clear with [] )
    apply_genres = payload.genres_mode in ("add", "replace")
    if not payload.ids or (not fields and not apply_genres):
        return {"updated": 0}
    books = db.query(Book).filter(Book.id.in_(payload.ids)).all()
    new_tags = get_or_create_tags(db, payload.genres or []) if apply_genres else []
    for b in books:
        for k, v in fields.items():
            setattr(b, k, v)
        if apply_genres:
            if payload.genres_mode == "replace":
                b.tags = list(new_tags)
                b.genre = (payload.genres or [None])[0] if payload.genres else None
            else:  # union, never removing existing
                have = {t.name.lower() for t in b.tags}
                for t in new_tags:
                    if t.name.lower() not in have:
                        b.tags.append(t)
                if not b.genre and payload.genres:
                    b.genre = payload.genres[0]
    db.commit()
    return {"updated": len(books), "fields": list(fields.keys()),
            "genres_mode": payload.genres_mode}


@router.post("/bulk-enrich")
async def bulk_enrich_books(
    request: Request,
    payload: IdsRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """On-demand metadata backfill for a selection (#159): fill ONLY empty synopsis/
    genre/public-rating/date/pages from Apple/Google/OpenLibrary — never clobbering
    existing values. Returns {processed, updated, fields_filled}."""
    from ..services.metadata_backfill_service import backfill_ids
    return backfill_ids(db, payload.ids)


class BulkDeleteRequest(BaseModel):
    """Bulk-delete payload (#102): delete every listed book."""
    ids: List[int]


@router.post("/bulk-delete")
async def bulk_delete_books(
    request: Request,
    payload: BulkDeleteRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Delete many books at once (#102). Cascades readings + inventory and clears
    cover files, same as the single-book DELETE."""
    if not payload.ids:
        return {"deleted": 0}
    books = db.query(Book).filter(Book.id.in_(payload.ids)).all()
    deleted_ids = [b.id for b in books]
    for b in books:
        db.delete(b)
    db.commit()
    # tidy up cover files so we don't leave orphans behind (#95)
    for book_id in deleted_ids:
        for p in (settings.covers_dir / f"{book_id}.jpg",
                  Path("/app/data/covers_thumb") / f"{book_id}.jpg"):
            try:
                p.unlink(missing_ok=True)
            except Exception:
                pass
    return {"deleted": len(deleted_ids)}


@router.post("/{book_id}/cover")
async def upload_book_cover(
    request: Request,
    book_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Upload a cover image for a book."""
    # Check if book exists
    db_book = db.query(Book).filter(Book.id == book_id).first()
    if not db_book:
        raise HTTPException(status_code=404, detail="Book not found")

    # Ensure covers directory exists
    covers_dir = settings.covers_dir
    covers_dir.mkdir(parents=True, exist_ok=True)

    # Save the file as {book_id}.jpg
    file_path = covers_dir / f"{book_id}.jpg"

    try:
        with file_path.open("wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        # Update book to indicate it has a cover
        db_book.cover = True
        db.commit()

        # Get file modification time for cache busting
        cover_version = int(os.path.getmtime(file_path))

        return {
            "message": "Cover uploaded successfully",
            "book_id": book_id,
            "cover_version": cover_version
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to upload cover: {str(e)}")
    finally:
        file.file.close()


class CoverUrlRequest(BaseModel):
    """Request model for downloading cover from URL."""
    url: str


@router.post("/{book_id}/cover/from-url")
async def download_cover_from_url(
    request: Request,
    book_id: int,
    cover_request: CoverUrlRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Download and save a cover image from a URL."""
    # Check if book exists
    db_book = db.query(Book).filter(Book.id == book_id).first()
    if not db_book:
        raise HTTPException(status_code=404, detail="Book not found")

    # Ensure covers directory exists
    covers_dir = settings.covers_dir
    covers_dir.mkdir(parents=True, exist_ok=True)

    # Save the file as {book_id}.jpg
    file_path = covers_dir / f"{book_id}.jpg"

    # A real browser-style User-Agent + redirect following; many image hosts
    # (Wikimedia, Amazon, Goodreads) 403 the default httpx UA, and some URLs
    # redirect to a CDN. (#98)
    headers = {
        "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 GreatReads/cover-fetch"),
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Referer": str(cover_request.url),
    }
    try:
        # Download the image
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True, headers=headers) as client:
            response = await client.get(cover_request.url)
            response.raise_for_status()

            # Guard against saving an HTML error page as a .jpg
            ctype = response.headers.get("content-type", "")
            if not ctype.lower().startswith("image/"):
                raise HTTPException(status_code=400,
                                    detail=f"URL did not return an image (got '{ctype or 'unknown'}').")

            # Save the image
            with file_path.open("wb") as f:
                f.write(response.content)

        # Update book to indicate it has a cover
        db_book.cover = True
        db.commit()

        # Get file modification time for cache busting
        cover_version = int(os.path.getmtime(file_path))

        return {
            "message": "Cover downloaded and saved successfully",
            "book_id": book_id,
            "cover_version": cover_version
        }
    except HTTPException:
        raise
    except httpx.HTTPError as e:
        raise HTTPException(status_code=400, detail=f"Failed to download image: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save cover: {str(e)}")


@router.delete("/{book_id}/cover")
async def delete_book_cover(
    request: Request,
    book_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Remove a book's cover (delete the image + thumbnail, clear the flag) so it falls
    back to the placeholder. Used to drop a wrong cover (#88)."""
    db_book = db.query(Book).filter(Book.id == book_id).first()
    if not db_book:
        raise HTTPException(status_code=404, detail="Book not found")
    for p in (settings.covers_dir / f"{book_id}.jpg",
              Path("/app/data/covers_thumb") / f"{book_id}.jpg"):
        try:
            p.unlink(missing_ok=True)
        except Exception:
            pass
    db_book.cover = False
    db.commit()
    return {"message": "Cover removed", "book_id": book_id}


@router.get("/search/authors")
async def get_authors(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get list of all authors."""
    authors = db.query(Book.author_name_first, Book.author_name_second).distinct().all()
    author_list = []
    for first, last in authors:
        if first or last:
            name_parts = [first, last]
            full_name = " ".join(filter(None, name_parts))
            author_list.append(full_name)
    return sorted(set(author_list))


@router.get("/search/author-first-names")
async def get_author_first_names(db: Session = Depends(get_db)):
    """Distinct author first names (for typeahead, #92)."""
    rows = db.query(Book.author_name_first).filter(Book.author_name_first.isnot(None)).distinct().all()
    return sorted({r[0] for r in rows if r[0] and r[0].strip()})


@router.get("/search/author-last-names")
async def get_author_last_names(db: Session = Depends(get_db)):
    """Distinct author last names (for typeahead, #92)."""
    rows = db.query(Book.author_name_second).filter(Book.author_name_second.isnot(None)).distinct().all()
    return sorted({r[0] for r in rows if r[0] and r[0].strip()})


@router.get("/search/universes")
async def get_universes(db: Session = Depends(get_db)):
    """Distinct universes (for typeahead, #92)."""
    rows = db.query(Book.universe).filter(Book.universe.isnot(None)).distinct().all()
    return sorted({r[0] for r in rows if r[0] and r[0].strip()})


@router.get("/search/titles")
async def get_titles(db: Session = Depends(get_db)):
    """Distinct titles (for dup-awareness typeahead, #92)."""
    rows = db.query(Book.title).filter(Book.title.isnot(None)).distinct().all()
    return sorted({r[0] for r in rows if r[0] and r[0].strip()})


@router.get("/search/series")
async def get_series(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get list of all series."""
    series = db.query(Book.series).filter(Book.series.isnot(None)).distinct().all()
    return sorted([s[0] for s in series if s[0]])


@router.get("/search/genres")
async def get_genres(db: Session = Depends(get_db)):
    """Get list of all genres."""
    genres = db.query(Book.genre).filter(Book.genre.isnot(None)).distinct().all()
    return sorted([g[0] for g in genres if g[0]])


@router.get("/search/tags")
async def get_tags(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get list of all tags."""
    tags = db.query(Tag).order_by(Tag.name).all()
    return [tag.name for tag in tags]
