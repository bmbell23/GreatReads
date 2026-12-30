"""#514: a paper sitting survives its page being rebuilt (a fold), in a real browser.

Skipped where Playwright or its Chromium isn't installed."""
import json
import socket
import threading
import time
from datetime import date

import pytest

pw = pytest.importorskip("playwright.sync_api")
import uvicorn  # noqa: E402
from sqlalchemy import text  # noqa: E402

from greatreads.main import app  # noqa: E402
from greatreads.models.book import Book  # noqa: E402
from greatreads.models.reading import Reading  # noqa: E402

TIMER = "#readingSessionModal.show"
KEPT = "JSON.parse(localStorage.getItem('gr_phys_session'))"


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as p:
        try:
            b = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        except pw.Error as e:
            pytest.skip(f"no Chromium: {e}")
        yield b
        b.close()


@pytest.fixture()
def phone(db, browser):
    """(new_page, reading_id): pages of one phone, sharing its storage."""
    book = Book(title="Murmuration", page_count=300, word_count=90000)
    db.add(book)
    db.flush()
    r = Reading(book_id=book.id, media="Physical", date_started=date.today())
    db.add(r)
    db.commit()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        assert t.is_alive()
        time.sleep(0.05)
    ctx = browser.new_context()
    ctx.set_default_timeout(10000)

    def new_page():
        page = ctx.new_page()
        page.errors = []
        page.on("pageerror", lambda e: page.errors.append(str(e)))
        page.goto(f"http://127.0.0.1:{port}/journal", wait_until="domcontentloaded")
        return page
    yield new_page, r.id
    ctx.close()
    server.should_exit = True
    t.join(10)


def begin(page, rid, start_pct=10):
    page.evaluate("""([id, pct]) => {
        grActivePhysicalReading = { id, current_progress_page: 30, current_progress_percent: 10,
                                    book: { id: 1, title: 'Murmuration', page_count: 300 } };
        _sessBegin(grActivePhysicalReading, pct);
    }""", [rid, start_pct])
    page.wait_for_selector(TIMER)


def age(page, ms):
    """Make the open sitting `ms` older, as if it had been running that long."""
    page.evaluate("ms => { _sess.startMs -= ms; _sess.origStartMs -= ms; _sessKeep(); }", ms)


def test_the_new_page_takes_the_sitting_over(phone, db):
    new_page, rid = phone
    old = new_page()
    begin(old, rid)
    age(old, 600_000)
    old.evaluate("""async () => {
        const a = document.getElementById('sessAmbientAudio'), n = 8000, v = new DataView(new ArrayBuffer(44 + n));
        [0x52494646, 0x57415645, 0x666d7420, 0x64617461].forEach((w, i) => v.setUint32([0, 8, 12, 36][i], w));
        [[4, 36 + n], [16, 16], [24, 8000], [28, 8000], [40, n]].forEach(([at, x]) => v.setUint32(at, x, true));
        [[20, 1], [22, 1], [32, 1], [34, 8]].forEach(([at, x]) => v.setUint16(at, x, true));
        a.src = URL.createObjectURL(new Blob([v], { type: 'audio/wav' }));
        await a.play();
    }""")
    playing = "!document.getElementById('sessAmbientAudio').paused"
    assert old.evaluate(playing) is True
    new = new_page()                                  # the fold: a second page, the first still alive
    new.wait_for_selector(TIMER)
    assert 600 <= new.evaluate("_sessElapsedSec()") < 630
    assert new.evaluate("_sess.running") is True
    old.wait_for_function("_sess === null")
    old.wait_for_selector(TIMER, state="detached")
    assert old.evaluate(playing) is False

    new.wait_for_timeout(500)                         # let the timer finish sliding in
    new.evaluate("grSessionDone()")
    new.wait_for_selector("#physProgressModal.show")
    assert new.input_value("#upStartPage") == "30"
    new.fill("#upPage", "36")
    with new.expect_response(lambda r: "/progress?" in r.url) as resp:
        new.click("#upSaveBtn")
    assert resp.value.status == 200
    new.wait_for_function("localStorage.getItem('gr_phys_session') === null")
    rows = db.execute(text("SELECT minutes, start_pct, end_pct FROM reading_sessions "
                           "WHERE format='Physical' AND book_key=:k"), {"k": f"phys:{rid}"}).fetchall()
    assert len(rows) == 1
    assert 10 <= rows[0][0] < 10.6
    assert rows[0][1:] == (pytest.approx(0.10), pytest.approx(0.12))
    assert old.errors == new.errors == []


def test_a_fold_that_paused_the_old_page_keeps_running(phone):
    new_page, rid = phone
    old = new_page()
    begin(old, rid)
    age(old, 60_000)
    old.evaluate("grSessionPause(); _sess.away = Date.now(); _sessKeep()")
    new = new_page()
    new.wait_for_selector(TIMER)
    assert new.evaluate("_sess.running") is True
    assert 60 <= new.evaluate("_sessElapsedSec()") < 80


def test_time_after_the_page_died_is_not_counted(phone):
    new_page, rid = phone
    old = new_page()
    begin(old, rid)
    kept = old.evaluate(KEPT)
    old.close()
    now = time.time() * 1000                          # ran 5 minutes, died an hour ago
    kept.update(beat=now - 3_600_000, startMs=now - 3_900_000, origStartMs=now - 3_900_000)
    page = new_page()
    page.evaluate("k => localStorage.setItem('gr_phys_session', k)", json.dumps(kept))
    page.reload(wait_until="domcontentloaded")
    page.wait_for_selector(TIMER)
    assert page.evaluate("_sess.running") is False
    assert page.evaluate("Math.round(_sessElapsedSec())") == 300
    assert page.is_visible("#sessResumeBtn")


def test_starting_again_brings_the_open_sitting_back(phone):
    new_page, rid = phone
    page = new_page()
    begin(page, rid)
    first = page.evaluate("_sess.id")
    page.evaluate("grStartReadingSession()")
    page.wait_for_selector(".toast")
    assert page.evaluate("_sess.id") == first


def test_a_fold_while_finishing_keeps_it_and_closing_drops_it(phone):
    new_page, rid = phone
    old = new_page()
    begin(old, rid)
    age(old, 600_000)
    old.wait_for_timeout(500)
    old.evaluate("grSessionDone()")
    old.wait_for_selector("#physProgressModal.show")
    new = new_page()
    new.wait_for_selector(TIMER)
    assert new.evaluate("_sess.running") is False
    assert 600 <= new.evaluate("_sessElapsedSec()") < 630
    new.wait_for_timeout(500)
    new.evaluate("grSessionDone()")
    new.wait_for_selector("#physProgressModal.show")
    new.wait_for_timeout(500)
    new.evaluate("bootstrap.Modal.getInstance(document.getElementById('physProgressModal')).hide()")
    new.wait_for_function("localStorage.getItem('gr_phys_session') === null")
