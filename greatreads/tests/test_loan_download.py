"""#556: downloading never returns a loan on the spot, and a stuck loan gets a button that helps."""
import asyncio
import json
import sqlite3
from datetime import datetime

import pytest
from fastapi.responses import JSONResponse

from greatreads.config import settings
from greatreads.routes import libby
from greatreads.services import libby_autofulfill_service as af
from greatreads.services import loan_reconcile_service as lr

from .test_audiobook_queue import Engine as AudioEngine
from .test_hold_buttons import Libby
from .test_loan_reconcile import engine, enqueue, loan, own  # noqa: F401
from .test_session_fold import browser, phone  # noqa: F401


class WebEngine(AudioEngine):
    """The engine as the routes see it: audiobook jobs, ebook downloads and the loans."""

    def __init__(self, loans):
        super().__init__()
        self.loans, self.ok, self.downloads, self.during = loans, True, [], None

    async def get(self, path, params=None, timeout=None):
        if path == "/api/loans":
            return JSONResponse({"loans": [dict(l) for l in self.loans]})
        return await super().get(path)


@pytest.fixture()
def web(db, monkeypatch):
    e = WebEngine([loan("1", "Dune", card="11", author="Frank Herbert")])

    class Client:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass

        async def post(self, url, json=None):
            e.downloads.append(json)
            e.during = (await states())["1"]
            code, body = (200, {"success": True}) if e.ok else (500, {"error": "no"})

            class R:
                status_code = code
                def json(self): return body
            return R()
    monkeypatch.setattr(libby.httpx, "AsyncClient", Client)
    monkeypatch.setattr(libby, "_engine_get", e.get)
    monkeypatch.setattr(libby, "_engine_post", e.post)
    monkeypatch.setattr(libby, "_AUDIOBOOK_POLL_SECONDS", 0.01)
    libby.audio_watchers.clear()
    libby.audio_results.clear()

    async def states():
        class Req:
            query_params = {}
        out = json.loads((await libby.libby_loans(Req(), current_user=None, db=db)).body)["loans"]
        return {l["id"]: l["state"] for l in out}
    e.states = states
    return e


def queue(db):
    db.expire_all()
    return af._get_json(db, af.SETTING_PENDING, [])


async def settle():
    for _ in range(100):
        await asyncio.sleep(0.01)
        if not libby._bg_downloads:
            return
    raise AssertionError("still running")


def ebook():
    async def go():
        await libby.libby_download_async(libby.DownloadRequest(title_id="1", card_id="10", title="Dune"), current_user=None)
        await settle()
    asyncio.run(go())


def test_an_ebook_download_keeps_the_loan_and_queues_it(web, db):
    ebook()
    assert web.downloads[0]["no_return"] is True and web.during == "downloading"
    [q] = queue(db)      # on the card Libby really lent it to
    assert (q["title_id"], q["card_id"], q["author"], q.get("confirmed_at")) == ("1", "11", "Frank Herbert", None)
    assert asyncio.run(web.states()) == {"1": "importing"}


def test_a_failed_ebook_download_queues_nothing(web, db):
    web.ok = False
    ebook()
    assert queue(db) == [] and asyncio.run(web.states()) == {"1": "not_here"}


def test_a_loan_libby_does_not_list_is_left_to_the_reconcile_pass(web, db):
    web.loans = [loan("9", "Emma")]
    asyncio.run(libby._track_loan("1", "10", "Dune", datetime.utcnow()))
    assert queue(db) == []


@pytest.mark.parametrize("phase", ["done", "error"])
def test_an_audiobook_waits_its_days_once_downloaded(web, db, phase):
    web.loans = [loan("1", "Dune", loanType="audiobook")]

    async def go():
        await libby.libby_audiobook_download(
            libby.AudiobookDownloadRequest(title_id="1", card_id="10", title="Dune"), current_user=None)
        assert web.started == [{"title_id": "1", "card_id": "10", "borrow": False, "return_after": False}]
        assert await web.states() == {"1": "downloading"}
        web.finish(phase)
        await settle()
        assert await web.states() == {"1": "returning" if phase == "done" else "not_here"}
    asyncio.run(go())
    assert len(queue(db)) == (phase == "done")


def test_a_landed_audiobook_goes_back_after_three_days(engine, db):  # noqa: F811
    engine.loans = [loan("1", "Dune", loanType="audiobook")]
    af.enqueue_borrowed(db, title_id="1", card_id="10", title="Dune", landed=True)
    engine.run(hours=71)
    assert engine.returned == []
    engine.run(hours=2)
    assert engine.returned == ["1"]


@pytest.fixture()
def calibre(tmp_path, monkeypatch):
    path = tmp_path / "metadata.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT);
        CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE books_authors_link (book INTEGER, author INTEGER);
        CREATE TABLE data (book INTEGER, format TEXT);
        INSERT INTO books VALUES (7999, 'Skysworn'), (8000, 'Emma');
        INSERT INTO authors VALUES (1, 'Ann Writer');
        INSERT INTO books_authors_link VALUES (7999, 1), (8000, 1);
        INSERT INTO data VALUES (8000, 'EPUB');""")
    con.commit()
    monkeypatch.setattr(settings, "calibre_db_path", str(path))
    yield con
    con.close()


def test_an_empty_record_is_named_and_not_retried_until_it_is_gone(engine, db, calibre):  # noqa: F811
    engine.loans = [loan("1", "Skysworn")]
    engine.run()
    af._set(db, lr.SETTING_LOANS, json.dumps({"1|10": {"first_seen": datetime.utcnow().isoformat(), "tries": 3}}))
    engine.run(hours=1)
    assert engine.kicked == [] and "empty record in Calibre" in engine.needs()[0]
    calibre.execute("DELETE FROM books WHERE id = 7999")
    calibre.commit()
    engine.run(hours=1)
    assert engine.kicked == ["1"] and engine.needs() == []


def test_only_the_blocked_loan_says_so(web, calibre):
    web.loans = [loan("1", "Skysworn"), loan("2", "Emma"), loan("3", "Skysworn", loanType="audiobook"),
                 loan("4", "Skysworn", author="Someone Else")]
    assert asyncio.run(web.states()) == {"1": "blocked", "2": "not_here", "3": "not_here", "4": "not_here"}


def test_the_buttons(phone):  # noqa: F811
    page, pretend, posts = phone[0](), Libby(), []
    loans = [loan("1", "Skysworn", state="blocked"), loan("2", "Emma", state="downloading"),
             loan("3", "Wild Reverence", card="20", state="not_here", loanType="audiobook"),
             loan("4", "Dune", state="not_here", loanType="audiobook")]

    def reply(route, body):
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
    page.route("**/api/libby/**", pretend.handle)
    page.route("**/api/libby/loans*", lambda r: reply(r, {"loans": loans}))
    page.route("**/api/libby/cards/status*", lambda r: reply(r, {"cards": [
        {"cardId": "10", "cardLabel": "Orange", "can_harvest": True}, {"cardId": "20", "cardLabel": "Boston"}]}))

    def download(r):
        posts.append(json.loads(r.request.post_data))
        loans[3]["state"] = "downloading"
        reply(r, {"active": True})
    page.route("**/api/libby/audiobook/download", download)
    page.goto(page.url.replace("/journal", "/books"), wait_until="domcontentloaded")
    page.evaluate("window.checked = []; grCheckLibby = (t, a) => checked.push([decodeURIComponent(t), decodeURIComponent(a)]); setStatus('loans')")

    def card(t):
        return page.locator("#booksGrid .card", has_text=t)

    def buttons(t):
        return [b.strip() for b in card(t).get_by_role("button").all_inner_texts()]
    card("Dune").wait_for()
    assert "empty record" in card("Skysworn").inner_text() and buttons("Skysworn") == ["Return"]
    assert "Downloading" in card("Emma").inner_text() and buttons("Emma") == ["Return"]
    assert buttons("Wild Reverence") == ["Get it from another library", "Return"]
    assert buttons("Dune") == ["Download", "Return"]
    page.screenshot(path="/tmp/agentbus/ginger/loans556.png", full_page=True)
    card("Wild Reverence").get_by_role("button", name="Get it from").click()
    assert page.evaluate("checked") == [["Wild Reverence", "Ann Writer"]]
    card("Dune").get_by_role("button", name="Download").click()
    card("Dune").get_by_text("Downloading…").wait_for()
    assert posts == [{"title_id": "4", "card_id": "10", "title": "Dune", "borrow": False}]
    assert page.errors == []
