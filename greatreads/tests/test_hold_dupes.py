"""#548: a hold on a format that's already in the library is called out, and placing one asks first."""
import asyncio
import json
from datetime import datetime

import pytest
from fastapi.responses import JSONResponse

from greatreads.models.book import Book
from greatreads.models.event_log import EventLog
from greatreads.models.external_import import ExternalImport
from greatreads.routes import libby
from greatreads.services import bookworm_service as bw
from greatreads.services import hold_watch_service as hw
from greatreads.services import libby_autofulfill_service as af
from greatreads.services import loan_reconcile_service as lr
from greatreads.services import wishlist_acquire_service as wa

from .test_hold_buttons import Libby, card, hold
from .test_loan_reconcile import engine, own  # noqa: F401
from .test_session_fold import browser, phone  # noqa: F401


def held(tid, title, **kw):
    return hold(tid, "10", title, **{"author": "Ann Writer", **kw})


def test_the_holds_list_marks_only_the_same_format(db, monkeypatch):
    own(db, "Redwall", owned_ebook=True)
    own(db, "Mistborn", owned_ebook=True)
    holds = [held("1", "Redwall"), held("2", "Redwall", holdType="audiobook"),
             held("3", "Mistborn: Secret History"), held("4", "Emma")]
    find = {"card_id": "20", "library": "Ohio", "available": True, "wait_days": 0}
    monkeypatch.setattr(hw, "load_state", lambda db: {"at": None, "told": {}, "finds": {
        hw.key(h): find for h in holds}})

    async def get(path, params=None, timeout=None):
        return JSONResponse({"holds": holds})
    monkeypatch.setattr(libby, "_engine_get", get)

    class Req:
        query_params = {}
    out = json.loads(asyncio.run(libby.libby_holds(Req(), current_user=None, db=db)).body)["holds"]
    assert [h["dupe"] for h in out] == ["yes", None, "maybe", None]
    assert [bool(h["better"]) for h in out] == [False, True, True, True]


@pytest.fixture()
def files(engine, db, monkeypatch):  # noqa: F811
    """Libby that accepts cancels, and files that exist for the ids in the returned set."""
    there, engine.cancelled, engine.refuse = set(), [], False
    post = engine.post

    def cancel(path, body, timeout=None):
        if path != "/api/holds/cancel":
            return post(path, body, timeout)
        if engine.refuse:
            return 500, {"error": "no"}
        engine.cancelled.append(body["title_id"])
        engine.holds = [h for h in engine.holds if h["id"] != body["title_id"]]
        return 200, {}
    monkeypatch.setattr(af, "_engine_post", cancel)
    monkeypatch.setattr(lr, "_calibre_serves", lambda i: i in there)
    monkeypatch.setattr(lr, "_abs_has", lambda i: i in there)
    return there


def imported(db, title, source, ext, parts=3, **kw):
    own(db, title, **kw)
    book = db.query(Book).filter(Book.title == title).order_by(Book.id.desc()).first()
    db.add(ExternalImport(source=source, external_id=ext, book_id=book.id, action="created",
                          imported_at=datetime(2026, 12, 1)))      # the holds are from 2026-10-20
    if source == "audiobookshelf":
        db.add(EventLog(category="libby", event="audiobook_download", level="success", title=title,
                        ts=datetime(2026, 12, 1), detail=json.dumps({"parts": 3, "parts_total": parts})))
    db.commit()


def test_a_proven_duplicate_is_cancelled_and_logged(engine, files, db):  # noqa: F811
    imported(db, "Redwall", "calibre", "7", owned_ebook=True)
    imported(db, "Emma", "audiobookshelf", "abc", owned_audio=True)
    files.update({"7", "abc"})
    engine.holds = [held("1", "Redwall", isAvailable=True), held("2", "Redwall", holdType="audiobook"),
                    held("3", "Emma", holdType="audiobook"), held("4", "Emma")]
    engine.run()
    assert engine.cancelled == ["1", "3"] and engine.kicked == []     # cancelled before it could be borrowed
    assert engine.needs() == []
    rows = db.query(EventLog).filter(EventLog.event == "hold_cancelled").order_by(EventLog.id).all()
    assert [bw.render("libby", r.event, r.level, r.title, json.loads(r.detail), "Ohio") for r in rows] == [
        "🧹 Cancelled the ebook hold on **Redwall** from Ohio: it's already in the library",
        "🧹 Cancelled the audiobook hold on **Emma** from Ohio: it's already in the library"]


def test_any_doubt_leaves_the_hold_alone(engine, files, db):  # noqa: F811
    imported(db, "Redwall", "calibre", "7", owned_ebook=True)                     # no file behind it
    imported(db, "Mistborn", "calibre", "8", owned_ebook=True)                    # a near title
    imported(db, "Emma", "audiobookshelf", "abc", owned_audio=True, graphic_audio=True)
    own(db, "Dune", owned_ebook=True)                                             # ticked by hand, no import
    imported(db, "Persuasion", "calibre", "9", owned_ebook=True)                  # another author's book
    imported(db, "Destiny", "audiobookshelf", "half", parts=9, owned_audio=True)  # 3 of 9 parts
    files.update({"8", "9", "abc", "half"})
    engine.holds = [held("1", "Redwall"), held("2", "Mistborn: Secret History"),
                    held("3", "Emma", holdType="audiobook"), held("4", "Dune"),
                    held("5", "Persuasion", author="Bob Other"),
                    held("6", "Persuasion", placedDate="2026-12-01"),              # placed once he had it: meant
                    held("7", "Persuasion", placedDate=None), held("8", "Destiny", holdType="audiobook")]
    engine.run()
    assert engine.cancelled == []
    asked = [i["key"] for i in af._get_json(db, lr.SETTING_NEEDS, {})["items"]]
    assert asked == [f"dupe:{i}|10" for i in "14678"]                             # not the GraphicAudio one


def test_a_file_that_cannot_be_checked_now_waits_quietly(engine, files, db, monkeypatch):  # noqa: F811
    imported(db, "Redwall", "calibre", "7", owned_ebook=True)

    def down(i):
        raise ConnectionError("Calibre is restarting")
    monkeypatch.setattr(lr, "_calibre_serves", down)
    engine.holds = [held("1", "Redwall")]
    engine.run()
    assert engine.cancelled == [] and engine.needs() == []


def test_one_cancel_without_an_answer_does_not_stop_the_rest(engine, files, db, monkeypatch):  # noqa: F811
    imported(db, "Redwall", "calibre", "7", owned_ebook=True)
    files.add("7")
    post = af._engine_post

    def flaky(path, body, timeout=None):
        if body.get("title_id") == "1":
            raise TimeoutError
        return post(path, body, timeout)
    monkeypatch.setattr(af, "_engine_post", flaky)
    engine.holds = [held("1", "Redwall"), held("2", "Redwall")]
    engine.run()
    assert engine.cancelled == ["2"]
    assert db.query(EventLog).filter(EventLog.event == "hold_cancel_unsure").count() == 1


def test_a_refused_cancel_asks_him_and_a_bug_cannot_empty_the_list(engine, files, db):  # noqa: F811
    imported(db, "Redwall", "calibre", "7", owned_ebook=True)
    files.add("7")
    engine.holds = [held(str(i), "Redwall") for i in range(12)]
    engine.refuse = True
    engine.run()
    assert len(engine.needs()) == 12 and engine.cancelled == []
    engine.refuse = False
    engine.run()
    engine.run()
    assert len(engine.cancelled) == lr.MAX_CANCELS_PER_DAY and engine.needs() == []


def test_hold_anyway_is_left_alone(engine, files, db, monkeypatch):  # noqa: F811
    imported(db, "Redwall", "calibre", "7", owned_ebook=True)
    files.add("7")

    async def ok(path, body, timeout=None):
        return JSONResponse({})
    monkeypatch.setattr(libby, "_engine_post", ok)
    asyncio.run(libby.libby_hold_action("place", libby.TitleCardRequest(title_id="1", card_id="10", keep=True),
                                        current_user=None, db=db))
    engine.holds = [held("1", "Redwall"), held("2", "Redwall")]
    engine.run()
    assert engine.cancelled == ["2"] and engine.needs() == []


def test_calibre_must_hand_over_the_file(tmp_path, monkeypatch):
    import sqlite3
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    from greatreads import ereader_api
    from greatreads.config import settings
    conn = sqlite3.connect(tmp_path / "m.db")
    conn.executescript("CREATE TABLE data (book INT, format TEXT); INSERT INTO data VALUES (7,'EPUB'),(8,'EPUB'),(9,'EPUB');")
    conn.close()

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            body = {"/get/EPUB/7/library": b"x" * 5000, "/get/EPUB/8/library": b""}.get(self.path)
            self.send_response(404 if body is None else 200)
            self.send_header("Content-Length", str(len(body or b"")))
            self.end_headers()
            self.wfile.write(body or b"")

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(settings, "calibre_db_path", str(tmp_path / "m.db"))
    monkeypatch.setattr(ereader_api, "CALIBRE_URL", f"http://127.0.0.1:{srv.server_port}")
    try:
        assert [lr._calibre_serves(i) for i in ("7", "8", "9", "10")] == [True, False, False, False]
    finally:
        srv.shutdown()


def test_he_is_told_once_and_a_ready_one_is_not_told_twice(engine, db):  # noqa: F811
    own(db, "Redwall", owned_ebook=True)
    own(db, "Emma", owned_audio=True)
    engine.holds = [held("1", "Redwall"), held("2", "Emma", holdType="audiobook", isAvailable=True),
                    held("3", "Emma")]
    engine.run()
    assert engine.needs() == [
        f"You seem to have the {f} already, but I can't be sure your hold at Ohio is a leftover. "
        "If your copy is fine, cancel it on the Holds page." for f in ("ebook", "audiobook")]
    engine.run(hours=1)
    assert engine.pings() == [2]
    engine.holds = []
    engine.run(hours=1)
    assert engine.needs() == []


def test_no_better_library_is_looked_up_for_one_he_has(db, monkeypatch):
    own(db, "Redwall", owned_ebook=True)
    asked = []
    monkeypatch.setattr(hw, "PAUSE_S", 0)
    monkeypatch.setattr(wa, "_libby_cards", lambda: [])
    monkeypatch.setattr(wa, "_libby_holds", lambda: [held("1", "Redwall"), held("2", "Redwall", holdType="audiobook")])
    monkeypatch.setattr(wa, "_libby_search", lambda q, media: asked.append(media) or [])
    hw.run_check(force=True)
    assert asked == ["audiobook"]


def open_holds(page, pretend):
    page.route("**/api/libby/**", pretend.handle)
    page.goto(page.url.replace("/journal", "/books"), wait_until="domcontentloaded")
    page.evaluate("setStatus('holds')")
    page.locator("#booksGrid .card").first.wait_for()


def test_the_card_warns_and_offers_cancel(phone):  # noqa: F811
    page, pretend = phone[0](), Libby()
    pretend.holds = [held("1", "Redwall", owned=["ebook"], dupe="yes"), held("2", "Mistborn", owned=["ebook"], dupe="maybe"),
                     held("3", "Emma", owned=["audiobook"])]
    open_holds(page, pretend)
    page.evaluate("_lhNeeds = [{key: 'dupe:1|10', title: 'Redwall', text: 'wasting a slot'}]; libbyDrawNeeds()")
    redwall = card(page, "Redwall")
    assert "You already have this ebook" in redwall.inner_text()
    assert redwall.get_by_role("button", name="Compare libraries").count() == 0
    assert "You may already have this ebook" in card(page, "Mistborn").inner_text()
    assert card(page, "Mistborn").get_by_role("button", name="Compare libraries").count() == 1
    assert "In library: audiobook" in card(page, "Emma").inner_text() and "already have" not in card(page, "Emma").inner_text()
    page.screenshot(path="/tmp/agentbus/ginger/dupe-card.png")
    page.on("dialog", lambda d: d.accept())
    redwall.get_by_role("button", name="Cancel hold").click()
    page.wait_for_function("!document.querySelector('#booksGrid').innerText.includes('Redwall')")
    assert pretend.calls == [("cancel", "1", "10")] and page.errors == []


def test_placing_one_asks_first(phone):  # noqa: F811
    page, pretend = phone[0](), Libby()
    pretend.holds, sent = [held("9", "Emma")], []
    page.on("request", lambda r: sent.append(json.loads(r.post_data).get("keep")) if r.url.endswith("/holds/place") else None)
    open_holds(page, pretend)
    lib = {"cardId": "10", "titleId": "1", "key": "bpl", "isAvailable": False, "estimatedWaitDays": 9}
    page.evaluate("""lib => openLibbyDetails({title: 'Redwall', author: 'Ann Writer', grOwned: true, grOwnedEbook: true,
        grOwnedAudio: false, formats: {ebook: {titleId: '1', libraries: [lib]}, audiobook: {titleId: '2', libraries: [{...lib, titleId: '2'}]}}})""", lib)
    page.wait_for_function("_libbyHolds !== null")
    ebook = page.locator("#libbyAction > div").nth(0)
    audio = page.locator("#libbyAction > div").nth(1)
    ebook.get_by_role("button", name="Place hold").click()
    ebook.get_by_text("You already have this ebook").wait_for()
    page.screenshot(path="/tmp/agentbus/ginger/dupe-popup.png")
    ebook.get_by_role("button", name="Never mind").click()
    assert pretend.calls == []
    ebook.get_by_role("button", name="Place hold").click()
    ebook.get_by_role("button", name="Hold anyway").click()
    page.wait_for_function("_libbyHoldBusy === null")
    assert pretend.calls == [("place", "1", "10")] and sent == [True]
    audio.get_by_role("button", name="Place hold").click()      # he doesn't have this one: no question
    page.wait_for_function("_libbyHoldBusy === null")
    assert pretend.calls[-1] == ("place", "2", "10") and sent == [True, None] and page.errors == []
