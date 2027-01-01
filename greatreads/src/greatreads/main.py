"""Main FastAPI application."""

import asyncio
import logging
import os
import threading
from fastapi import FastAPI, Request, Depends
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware, DEFAULT_EXCLUDED_CONTENT_TYPES
from starlette.middleware.base import BaseHTTPMiddleware
from contextlib import asynccontextmanager
from pathlib import Path
from sqlalchemy.orm import Session

from .config import settings
from .database import create_tables, get_db, SessionLocal
from .routes import books, readings, chains, library, settings as settings_routes, stats, auth, inventory, reports, import_routes, bookshelves, news, enrichment, libby, events
from . import ereader_api  # absorbed Ereader backend (:8091), routes carry /api/... (#22)
from .auth import get_current_user_from_cookie

# The app never configured logging, so every logger.info/error from the scheduler
# jobs went nowhere and a stalled sweep was invisible in `docker logs` (#341).
# uvicorn's own loggers don't propagate, so this doesn't double its access log.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# APScheduler logs every run at INFO; keep only its misfire / max-instances warnings.
logging.getLogger("apscheduler").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


class CachedStaticFiles(StaticFiles):
    """StaticFiles that adds a Cache-Control header so browsers cache assets
    (e.g. book covers) and don't re-request them on every page refresh."""

    def __init__(self, *args, max_age: int = 86400, **kwargs):
        self.max_age = max_age
        super().__init__(*args, **kwargs)

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = f"public, max-age={self.max_age}"
        return response


class ForwardedPrefixMiddleware(BaseHTTPMiddleware):
    """Middleware to handle X-Forwarded-Prefix header for proper URL generation."""

    async def dispatch(self, request: Request, call_next):
        # Skip middleware for static files to avoid interfering with static file serving
        if request.url.path.startswith("/static/"):
            response = await call_next(request)
            return response

        # Get the forwarded prefix from nginx
        forwarded_prefix = request.headers.get("X-Forwarded-Prefix", "")
        if forwarded_prefix:
            # Set the root path for this request
            request.scope["root_path"] = forwarded_prefix

        response = await call_next(request)
        # Dynamic HTML pages + API JSON must never be served stale (recurring stale-page
        # issue). Static assets/covers are excluded above and keep their own long cache.
        # A route that sets its own Cache-Control (cover thumbs, Calibre/ABS covers,
        # audio tracks) keeps it: overwriting those made every cover re-download (#420).
        if "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
        return response


# Scheduled jobs raise on failure; services.job_status.tracked() logs the traceback,
# records the run and writes a scheduler/job_failed event (#341).

def _ambient_scan():
    """Scheduled job (#418): register new YouTube background-music downloads."""
    from .ereader_api import ambient_scan
    res = ambient_scan()
    if res["created"]:
        logger.info("Ambient scan: %d new track(s): %s", res["created"], ", ".join(res["names"]))
        from .services.event_log_service import log_event
        log_event("ambient", "tracks_added", level="success",
                  title=f"{res['created']} background track(s)", detail=res)
    return res


def _midnight_recalculate():
    """Scheduled job: recalculate all reading chains at midnight MT."""
    db = SessionLocal()
    try:
        from .services.chain_calculator import ChainCalculator
        ChainCalculator(db).recalculate_all_chains()
    finally:
        db.close()


# Safety-net full sync cadence (minutes). The watcher below handles the fast path;
# this only backstops a missed filesystem event. Env-tunable.
AUTO_SYNC_INTERVAL_MINUTES = int(os.environ.get("AUTO_SYNC_INTERVAL_MINUTES", "15"))
# Coalesce a burst of Calibre writes (metadata.db + WAL + checkpoint) into one sync.
SYNC_DEBOUNCE_SECONDS = float(os.environ.get("SYNC_DEBOUNCE_SECONDS", "3"))

_watch_timer_lock = threading.Lock()
_watch_timer: "threading.Timer | None" = None


def _run_sync(reason: str):
    """Import new Calibre/ABS items into GreatReads (own session per run)."""
    db = SessionLocal()
    try:
        from .services.sync_service import sync_all
        summary = sync_all(db)
        logger.info("Auto-sync (%s): %s", reason, summary)
    except Exception as exc:
        logger.error("Auto-sync failed (%s): %s", reason, exc)
    finally:
        db.close()


def _auto_sync():
    """Scheduled safety-net full sync (the watcher covers the instant path)."""
    _run_sync("scheduled")


def _schedule_watch_sync():
    """Debounce filesystem events into a single sync a few seconds after writes settle."""
    global _watch_timer
    with _watch_timer_lock:
        if _watch_timer is not None:
            _watch_timer.cancel()
        _watch_timer = threading.Timer(SYNC_DEBOUNCE_SECONDS, _run_sync, args=("file change",))
        _watch_timer.daemon = True
        _watch_timer.start()


def _start_library_watcher():
    """Watch the Calibre (and ABS) DB directories and sync shortly after any change (#16).
    Returns the running Observer, or None if watchdog/the dirs are unavailable — the
    scheduled safety-net sync still covers that case. /calibre is a local bind mount,
    so inotify fires on host-side Calibre writes."""
    try:
        from watchdog.observers import Observer
        from watchdog.events import FileSystemEventHandler
    except Exception as exc:
        logger.warning("watchdog unavailable (%s); relying on scheduled sync only.", exc)
        return None

    class _DBChangeHandler(FileSystemEventHandler):
        def on_any_event(self, event):
            if getattr(event, "is_directory", False):
                return
            name = os.path.basename(getattr(event, "src_path", "") or "")
            # Calibre (metadata.db*) AND Audiobookshelf (absdatabase.sqlite*) SQLite DBs,
            # including their WAL/journal/shm sidecars.
            if ".db" in name or ".sqlite" in name:
                _schedule_watch_sync()

    observer = Observer()
    watched = []
    for path in {settings.calibre_library_path, os.path.dirname(settings.abs_db_path)}:
        if path and os.path.isdir(path):
            observer.schedule(_DBChangeHandler(), path, recursive=False)
            watched.append(path)
    if not watched:
        logger.warning("No watchable library dirs; relying on scheduled sync only.")
        return None
    observer.daemon = True
    observer.start()
    logger.info("Library watcher started on %s (debounce %.1fs).", ", ".join(watched), SYNC_DEBOUNCE_SECONDS)
    return observer


def _poll_news():
    """Scheduled job: poll Google Books for new/upcoming releases by watched authors (#68)."""
    db = SessionLocal()
    try:
        from .services.news_service import poll_releases, reprocess, enrich_with_openlibrary
        logger.info("Daily news poll starting…")
        result = poll_releases(db)
        reprocess(db)                          # re-clean titles/junk + drop stale junk leftovers
        enrich = enrich_with_openlibrary(db)   # cross-reference OpenLibrary (no Google quota)
        try:   # one line in /logs per daily poll, so a dead poll is noticed (#341)
            from .services.event_log_service import log_event
            log_event("scheduler", "news_poll", level="warning" if isinstance(result, dict) and result.get("ok") is False else "success",
                      detail={"result": result, "enrich": enrich})
        except Exception:
            pass
        return {"poll": result, "enrich": enrich}
    finally:
        db.close()


def _mediaforge_answers():
    """Post MediaForge's finished chapter/sync-map answers (#326)."""
    db = SessionLocal()
    try:
        from .services.mediaforge_service import poll_answers
        return poll_answers(db)
    finally:
        db.close()


def _metadata_backfill():
    """Scheduled sweep (#159): fill empty synopsis/genre/public-rating/date/pages on
    library books from Apple/Google/OpenLibrary, spending a bounded slice of the daily
    Google quota. Backfill-only — never clobbers Calibre/user values."""
    db = SessionLocal()
    try:
        from .services.metadata_backfill_service import backfill_batch
        return backfill_batch(db)
    finally:
        db.close()


def _libby_autofulfill():
    """Scheduled auto-fulfill of ready Libby holds (#179): borrow → download →
    confirm import → return. Opt-in (no-op unless the Settings toggle is on)."""
    db = SessionLocal()
    try:
        from .services.libby_autofulfill_service import run_autofulfill
        return run_autofulfill(db)
    finally:
        db.close()


def _wishlist_acquire():
    """Scheduled wishlist auto-acquire (#297): one Wishlist book per run -> borrow /
    hold / record why. Opt-in (no-op unless its Settings toggle is on)."""
    db = SessionLocal()
    try:
        from .services.wishlist_acquire_service import run_once
        return run_once(db)
    finally:
        db.close()


def _hold_watch():
    """Scheduled look for a better library for each Libby hold (#544). Wakes every half
    hour but only checks once CHECK_HOURS have passed, so restarts don't repeat it."""
    from .services.hold_watch_service import run_check
    return run_check()


def _align_refresh():
    """Scheduled sweep (#266): rebuild the dense ebook↔audiobook chapter-alignment
    maps for every dual-format book whose ebook chapter list has been uploaded (i.e.
    opened at least once). Keeps cross-format progress sync tight as ABS chapters or
    the match logic change. Reader-assisted, so never-opened books are skipped."""
    from .ereader_api import refresh_all_alignments
    return refresh_all_alignments()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    # Startup
    create_tables()

    # Record the deploy/version as an event (#184) + prune the log so it stays bounded.
    try:
        from .services.event_log_service import log_event, prune_events
        from .ereader_api import _read_version, _read_build_stamp
        log_event("system", "deploy", level="success",
                  detail={"version": _read_version(), "build": _read_build_stamp(),
                          "modified": os.environ.get("GREATREADS_BUILD_MODIFIED", "")})
        prune_events()
    except Exception as _e:
        logger.warning("startup event-log write failed: %s", _e)

    # Background schedulers are opt-out so a vendored/second copy of GreatReads
    # (e.g. the isolated :8092 instance inside the Ereader repo) doesn't auto-sync
    # or write the DB behind our back. Default stays enabled for production.
    if os.environ.get("ENABLE_SCHEDULERS", "true").lower() != "true":
        logger.info("Schedulers disabled (ENABLE_SCHEDULERS=false); skipping background jobs.")
        yield
        return

    # ── Midnight chain-recalculation scheduler (Mountain Time) ──────────
    try:
        from datetime import datetime, timedelta
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.cron import CronTrigger
        from apscheduler.triggers.interval import IntervalTrigger

        from .services.job_status import tracked
        # misfire_grace_time: APScheduler's default is 1 s, so a cron run (the 05:30
        # news poll) is silently skipped if the scheduler wakes even a second late.
        # coalesce: a backlog of missed runs fires once, not N times (#341).
        scheduler = BackgroundScheduler(
            timezone="America/Denver",
            job_defaults={"misfire_grace_time": 3600, "coalesce": True},
        )
        scheduler.add_job(
            tracked("midnight_chain_recalc", _midnight_recalculate),
            CronTrigger(hour=0, minute=0, timezone="America/Denver"),
            id="midnight_chain_recalc",
            replace_existing=True,
        )
        # Poll Calibre/ABS for new items and import them automatically.
        # Runs once shortly after startup, then on a fixed interval.
        scheduler.add_job(
            tracked("auto_sync_libraries", _auto_sync, quiet=True),
            IntervalTrigger(minutes=AUTO_SYNC_INTERVAL_MINUTES),
            id="auto_sync_libraries",
            replace_existing=True,
            next_run_time=datetime.now(),
            coalesce=True,
            max_instances=1,
        )
        # Daily News poll (#68) — Google Books is keyed; off-hours to spread quota.
        scheduler.add_job(
            tracked("daily_news_poll", _poll_news),
            CronTrigger(hour=5, minute=30, timezone="America/Denver"),
            id="daily_news_poll",
            replace_existing=True,
        )
        # Metadata backfill sweep (#159) — keeps the daily Google quota busy filling
        # empty synopsis/genre/rating/date/pages on library books, a small batch each run.
        # Interval is UI-configurable (#166), persisted in user_settings.
        _bf_db = SessionLocal()
        try:
            from .services.metadata_backfill_service import effective_interval
            _bf_interval = effective_interval(_bf_db)
        except Exception:
            _bf_interval = int(os.environ.get("METADATA_BACKFILL_INTERVAL_MIN", "60"))
        finally:
            _bf_db.close()
        scheduler.add_job(
            tracked("metadata_backfill", _metadata_backfill),
            IntervalTrigger(minutes=_bf_interval),
            id="metadata_backfill",
            replace_existing=True,
            next_run_time=datetime.now() + timedelta(minutes=3),
            coalesce=True,
            max_instances=1,
        )
        # Libby auto-fulfill sweep (#179) — borrows ready holds, confirms the import,
        # then returns. No-op unless the Settings toggle is on; interval UI-configurable.
        _af_db = SessionLocal()
        try:
            from .services.libby_autofulfill_service import effective_interval as _af_effective_interval
            _af_interval = _af_effective_interval(_af_db)
        except Exception:
            _af_interval = int(os.environ.get("LIBBY_AUTOFULFILL_INTERVAL_MIN", "30"))
        finally:
            _af_db.close()
        scheduler.add_job(
            tracked("libby_autofulfill", _libby_autofulfill, quiet=True),
            IntervalTrigger(minutes=_af_interval),
            id="libby_autofulfill",
            replace_existing=True,
            next_run_time=datetime.now() + timedelta(minutes=5),
            coalesce=True,
            max_instances=1,
        )
        # Wishlist auto-acquire (#297) — one wishlist book per run: borrow / hold / record
        # why. No-op unless its own Settings toggle is on; interval UI-configurable.
        _wa_db = SessionLocal()
        try:
            from .services.wishlist_acquire_service import effective_interval as _wa_effective_interval
            _wa_interval = _wa_effective_interval(_wa_db)
        except Exception:
            _wa_interval = int(os.environ.get("WISHLIST_ACQUIRE_INTERVAL_MIN", "10"))
        finally:
            _wa_db.close()
        scheduler.add_job(
            tracked("wishlist_acquire", _wishlist_acquire, quiet=True),
            IntervalTrigger(minutes=_wa_interval),
            id="wishlist_acquire",
            replace_existing=True,
            next_run_time=datetime.now() + timedelta(minutes=7),
            coalesce=True,
            max_instances=1,
        )
        scheduler.add_job(
            tracked("hold_watch", _hold_watch, quiet=True),
            IntervalTrigger(minutes=30),
            id="hold_watch",
            replace_existing=True,
            next_run_time=datetime.now() + timedelta(minutes=9),
            coalesce=True,
            max_instances=1,
        )
        # Chapter-alignment refresh sweep (#266) — re-match the dense ebook↔audiobook
        # per-chapter maps for opened dual-format books, ~every 30 min.
        scheduler.add_job(
            tracked("chapter_alignment_refresh", _align_refresh, quiet=True),
            IntervalTrigger(minutes=int(os.environ.get("ALIGN_REFRESH_INTERVAL_MIN", "30"))),
            id="chapter_alignment_refresh",
            replace_existing=True,
            next_run_time=datetime.now() + timedelta(minutes=4),
            coalesce=True,
            max_instances=1,
        )
        # Background-music downloads (#418): register new long YouTube audio files.
        scheduler.add_job(
            tracked("ambient_scan", _ambient_scan, quiet=True),
            IntervalTrigger(minutes=int(os.environ.get("AMBIENT_SCAN_INTERVAL_MIN", "30"))),
            id="ambient_scan",
            replace_existing=True,
            next_run_time=datetime.now() + timedelta(minutes=2),
            coalesce=True,
            max_instances=1,
        )
        # MediaForge answers (#326): its worker runs */10, so 2 min is plenty.
        scheduler.add_job(
            tracked("mediaforge_answers", _mediaforge_answers, quiet=True),
            IntervalTrigger(minutes=2),
            id="mediaforge_answers",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        scheduler.start()
        app.state.scheduler = scheduler   # so /books/backfill-config can reschedule live (#166)
        logger.info(
            "Scheduler started with %d jobs: %s",
            len(scheduler.get_jobs()), ", ".join(j.id for j in scheduler.get_jobs()),
        )
    except Exception as exc:
        logger.exception("Failed to start scheduler: %s", exc)
        scheduler = None

    # Instant Calibre/ABS change watcher (#16) — near-real-time imports.
    library_watcher = _start_library_watcher()

    # Starts queued audiobook downloads when the Libby engine is free (#539).
    from .services.audiobook_queue_service import run_loop
    audiobook_queue = asyncio.create_task(run_loop())

    yield

    # Shutdown
    audiobook_queue.cancel()
    if scheduler and scheduler.running:
        scheduler.shutdown(wait=False)
    if library_watcher is not None:
        library_watcher.stop()


# Create FastAPI app
app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="Interactive Reading Tracker",
    lifespan=lifespan,
)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # In production, specify your domain
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Add middleware for handling forwarded prefix
app.add_middleware(ForwardedPrefixMiddleware)

# gzip text responses (#420): the TBR list goes 787 KB -> ~58 KB on the wire.
# Starlette already skips images/audio/video; ebook and binary downloads are
# excluded too so Range requests and Content-Length stay intact.
app.add_middleware(
    GZipMiddleware,
    minimum_size=1024,
    compresslevel=6,
    exclude_content_types=DEFAULT_EXCLUDED_CONTENT_TYPES + (
        "application/epub+zip",
        "application/octet-stream",
        "application/pdf",
        "application/x-mobipocket-ebook",
        "application/vnd.amazon.ebook",
    ),
)

# Mount static files
# In Docker mode, mount covers directory separately since it's in /app/data
# IMPORTANT: Mount covers BEFORE general static to ensure it takes precedence
if settings.is_docker:
    from pathlib import Path
    covers_path = Path("/app/data/covers")
    covers_path.mkdir(parents=True, exist_ok=True)
    # Covers rarely change for a given book_id; cache them in the browser for a day
    # so refreshing the bookshelves/library views doesn't re-request every image.
    app.mount("/static/covers", CachedStaticFiles(directory=str(covers_path), max_age=86400), name="covers")

# Mount general static files (CSS, JS, etc.)
app.mount("/static", StaticFiles(directory=str(settings.static_dir)), name="static")

# Setup templates
templates = Jinja2Templates(directory=str(settings.templates_dir))


def _asset_ver() -> str:
    """Cache-buster for JS/CSS assets — the newest mtime among the bundled JS files,
    so a code change (baked into a fresh image) invalidates the browser cache without
    a manual version bump. Falls back to the app version."""
    try:
        js_dir = settings.static_dir / "js"
        return str(int(max(p.stat().st_mtime for p in js_dir.glob("*.js"))))
    except Exception:
        return settings.app_version


templates.env.globals["asset_ver"] = _asset_ver()


def _page_build() -> str:
    """The build that rendered this page: same value as /api/build-time, so an open page
    can tell when the server has moved on (#482)."""
    from .ereader_api import _read_build_stamp
    return _read_build_stamp()


templates.env.globals["page_build"] = _page_build

# Include routers
# Auth router includes both API routes and page routes, so include it without prefix
app.include_router(auth.router, tags=["auth"])
app.include_router(books.router, prefix="/api/books", tags=["books"])
app.include_router(readings.router, prefix="/api/readings", tags=["readings"])
app.include_router(chains.router, prefix="/api/chains", tags=["chains"])
app.include_router(library.router, prefix="/api/library", tags=["library"])
app.include_router(inventory.router, prefix="/api/inventory", tags=["inventory"])
app.include_router(settings_routes.router, prefix="/api/settings", tags=["settings"])
app.include_router(stats.router, prefix="/api/stats", tags=["stats"])
app.include_router(reports.router, prefix="/api/reports", tags=["reports"])
app.include_router(import_routes.router, prefix="/api/import", tags=["import"])
app.include_router(bookshelves.router, prefix="/api/bookshelves", tags=["bookshelves"])
app.include_router(news.router, prefix="/api/news", tags=["news"])
app.include_router(enrichment.router, prefix="/api/enrichment", tags=["enrichment"])
app.include_router(libby.router, prefix="/api/libby", tags=["libby"])  # Libby/OverDrive proxy (#142)
app.include_router(events.router, prefix="/api", tags=["events"])  # activity/event log (#184)
app.include_router(ereader_api.router, tags=["ereader"])  # no prefix — routes already carry /api/... (#22)


@app.get("/api/scheduler/status")
async def scheduler_status(request: Request):
    """Every background job: next run, last start/end/duration/result/error (#341).
    Read-only, like /api/health, so a stall can be checked with a plain curl."""
    from .services.job_status import snapshot
    return snapshot(getattr(request.app.state, "scheduler", None))


@app.get("/", response_class=HTMLResponse)
async def root(request: Request, db: Session = Depends(get_db)):
    """Main page."""
    current_user = get_current_user_from_cookie(request, db)
    return templates.TemplateResponse(request, "index.html", {"current_user": current_user})


@app.get("/tbr", response_class=HTMLResponse)
async def tbr_page(request: Request, db: Session = Depends(get_db)):
    """TBR (To Be Read) page."""
    current_user = get_current_user_from_cookie(request, db)
    return templates.TemplateResponse(request, "tbr.html", {"current_user": current_user})


@app.get("/journal", response_class=HTMLResponse)
async def journal_page(request: Request, db: Session = Depends(get_db)):
    """Reading Journal page."""
    current_user = get_current_user_from_cookie(request, db)
    return templates.TemplateResponse(request, "journal.html", {"current_user": current_user})


@app.get("/library", response_class=HTMLResponse)
async def library_page(request: Request, db: Session = Depends(get_db)):
    """Library browsing page."""
    current_user = get_current_user_from_cookie(request, db)
    return templates.TemplateResponse(request, "library.html", {"current_user": current_user})


@app.get("/bookshelves", response_class=HTMLResponse)
async def bookshelves_page(request: Request, db: Session = Depends(get_db)):
    """Physical bookshelves view."""
    current_user = get_current_user_from_cookie(request, db)
    return templates.TemplateResponse(request, "bookshelves.html", {"current_user": current_user})


@app.get("/books", response_class=HTMLResponse)
async def books_page(request: Request, db: Session = Depends(get_db)):
    """Books management page."""
    current_user = get_current_user_from_cookie(request, db)
    return templates.TemplateResponse(request, "books.html", {"current_user": current_user})


@app.get("/stats", response_class=HTMLResponse)
async def stats_page(request: Request, db: Session = Depends(get_db)):
    """Reading statistics page."""
    current_user = get_current_user_from_cookie(request, db)
    return templates.TemplateResponse(request, "stats.html", {"current_user": current_user})


@app.get("/highlights", response_class=HTMLResponse)
async def highlights_page(request: Request, db: Session = Depends(get_db)):
    """Highlights & bookmarks page (data served by the Ereader API)."""
    current_user = get_current_user_from_cookie(request, db)
    return templates.TemplateResponse(request, "highlights.html", {"current_user": current_user})


@app.get("/news")
async def news_page(request: Request):
    """Legacy /news URL — the page is now the unified Books page (#88). Redirect."""
    return RedirectResponse(url=request.url_for("books_page"))


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, db: Session = Depends(get_db)):
    """User settings page."""
    current_user = get_current_user_from_cookie(request, db)
    return templates.TemplateResponse(request, "settings.html", {"current_user": current_user})


@app.get("/logs", response_class=HTMLResponse)
async def logs_page(request: Request, db: Session = Depends(get_db)):
    """Activity / event log page (#184)."""
    current_user = get_current_user_from_cookie(request, db)
    return templates.TemplateResponse(request, "logs.html", {"current_user": current_user})


@app.get("/api/covers/thumb/{book_id}")
async def cover_thumbnail(book_id: int):
    """Serve a small JPEG thumbnail (68 × auto px) for a book cover.

    Generates the thumbnail on first request using Pillow, then caches it in
    /app/data/covers_thumb/ so subsequent requests are instant file reads.
    Returns 404 when no source cover exists.
    """
    from PIL import Image  # Pillow is a dev dependency; import lazily

    THUMB_W = 68  # 2× retina for the 34 px spine slot
    src = Path("/app/data/covers") / f"{book_id}.jpg"
    if not src.exists():
        return Response(status_code=404)

    thumb_dir = Path("/app/data/covers_thumb")
    thumb_dir.mkdir(parents=True, exist_ok=True)
    thumb_path = thumb_dir / f"{book_id}.jpg"

    if not thumb_path.exists():
        with Image.open(src) as img:
            img = img.convert("RGB")
            img.thumbnail((THUMB_W, THUMB_W * 3), Image.LANCZOS)
            img.save(thumb_path, "JPEG", quality=72, optimize=True)

    resp = FileResponse(thumb_path, media_type="image/jpeg")
    resp.headers["Cache-Control"] = "public, max-age=604800"  # 7 days
    return resp


def _grid_thumb_dirs() -> tuple[Path, Path]:
    """(source covers dir, grid thumbs dir); a function so tests can point it elsewhere."""
    covers = settings.covers_dir
    return covers, covers.parent / "covers_thumb" / "grid"


@app.get("/api/covers/grid/{book_id}")
def cover_grid_thumbnail(book_id: int):
    """Grid-sized (360 px wide) JPEG of a book cover for the Library/TBR cards (#420).

    A sync ``def`` on purpose: Pillow runs in the threadpool, not on the event
    loop (#389). Callers add ``?v=<cover_version>``, so the response can be
    cached for a year; a newer source file regenerates the thumb on disk too.
    """
    from .cover_thumbs import grid_thumb_path

    covers_dir, thumbs_dir = _grid_thumb_dirs()
    try:
        path = grid_thumb_path(book_id, covers_dir, thumbs_dir)
    except Exception:
        logger.exception("grid thumb failed for book %s; serving the original", book_id)
        src = covers_dir / f"{book_id}.jpg"
        path = src if src.exists() else None
    if path is None:
        return Response(status_code=404)
    resp = FileResponse(path, media_type="image/jpeg")
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "ok", "app": settings.app_name, "version": settings.app_version}


def main():
    """Entry point for CLI."""
    import uvicorn
    uvicorn.run(
        "greatreads.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
    )
