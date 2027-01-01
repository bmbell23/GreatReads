"""#544: owned formats and better libraries on the Holds page, and one message when they turn up."""
import asyncio
import json
from datetime import datetime, timedelta

import pytest
from fastapi.responses import JSONResponse

from greatreads.models.book import Book
from greatreads.models.event_log import EventLog
from greatreads.models.inventory import Inventory
from greatreads.models.user_settings import UserSettings
from greatreads.routes import libby
from greatreads.services import bookworm_service as bw
from greatreads.services import hold_watch_service as hw
from greatreads.services import wishlist_acquire_service as wa

from .test_hold_buttons import Libby, card, hold
from .test_session_fold import browser, phone  # noqa: F401


def a_card(cid, name, **kw):
    return {"cardId": cid, "name": name, "loans": 0, "loanLimit": 5, "holds": 0, "holdLimit": 5,
            "can_harvest": True, "hasCredentials": True, **kw}


def lib(cid, wait=None, tid="1", **kw):
    return {"cardId": cid, "titleId": tid, "estimatedWaitDays": wait, "isAvailable": wait == 0, **kw}


def cards(*rows):
    out = wa._card_usage(list(rows), [], [])
    for c in rows:
        out[c["cardId"]]["login"] = c["hasCredentials"]
    return out


HOME = a_card("10", "Boston")
HOLD = hold("1", "10", "Redwall", estimatedWaitDays=30)


def find(*libs, other=None, **h):
    row = {"id": "1", "title": "Redwall", "author": "A. Writer", "libraries": list(libs)}
    b = hw.better_library({**HOLD, **h}, [row], cards(HOME, other or a_card("20", "Ohio"), a_card("30", "Iowa")))
    return b and (b["library"], b["available"], b["wait_days"])


def test_picks_available_first_then_the_shortest_wait():
    assert find(lib("10", 30), lib("20", 20), lib("30", 10)) == ("Iowa", False, 10)
    assert find(lib("20", 1), lib("30", 0)) == ("Iowa", True, 0)
    assert find(lib("20", 24)) is None                         # 6 days saved: not worth a move
    assert find(lib("20", 23)) == ("Ohio", False, 23)
    assert find(lib("20", None)) is None
    assert find(lib("20", 5), estimatedWaitDays=None) is None  # nothing to compare with
    assert find(lib("10", 0)) is None                          # the library it's already at


@pytest.mark.parametrize("kw,wait", [({"card_expired": True}, 0), ({"hasCredentials": False}, 0),
                                     ({"loans": 5}, 0), ({"holds": 5}, 3), ({"holdLimit": None}, 3)])
def test_a_card_that_could_not_finish_the_job_is_no_find(kw, wait):
    assert find(lib("20", wait), other=a_card("20", "Ohio", **kw)) is None


def test_audiobooks_need_a_card_that_can_harvest():
    no = a_card("20", "Ohio", can_harvest=False)
    assert find(lib("20", 0), other=no, holdType="audiobook") is None
    assert find(lib("20", 0), other=no) == ("Ohio", True, 0)


def test_another_book_is_not_a_match():
    row = {"id": "9", "title": "Mossflower", "author": "A. Writer", "libraries": [lib("20", 0, tid="9")]}
    assert hw.better_library(HOLD, [row], cards(HOME, a_card("20", "Ohio"))) is None


@pytest.fixture()
def engine(db, monkeypatch):
    class E:
        holds = [HOLD, hold("2", "10", "Emma", isAvailable=True)]
        wait, down, searched = 20, False, 0

        def search(self, q, media):
            self.searched += 1
            if self.down:
                raise RuntimeError("timeout")
            return [{"id": "1", "title": "Redwall", "author": "A. Writer", "libraries": [lib("20", self.wait)]}]
    e = E()
    monkeypatch.setattr(hw, "PAUSE_S", 0)
    monkeypatch.setattr(wa, "_libby_cards", lambda: [HOME, a_card("20", "Ohio")])
    monkeypatch.setattr(wa, "_libby_holds", lambda: e.holds)
    monkeypatch.setattr(wa, "_libby_search", e.search)
    return e


def messages(db):
    db.expire_all()
    return [json.loads(r.detail)["lines"] for r in db.query(EventLog).filter(EventLog.event == "shorter_waits")]


def test_a_find_is_told_once_and_again_only_when_it_is_news(engine, db):
    assert hw.run_check()["told"] == 1
    assert engine.searched == 1                                # a ready hold isn't searched
    assert hw.run_check() == {"skipped": "checked recently"}
    engine.wait = 15
    assert hw.run_check(force=True)["told"] == 0               # still Ohio, still waiting
    engine.down = True
    r = hw.run_check(force=True)
    assert (r["failed"], r["finds"], r["told"]) == (1, 1, 0)   # a failed search keeps what we knew
    engine.down, engine.wait = False, 0
    assert hw.run_check(force=True)["told"] == 1               # now it's available
    assert messages(db) == [
        ["**Redwall** (ebook): about 3 weeks at Ohio; your hold at Library 10 is about 4 weeks away"],
        ["**Redwall** (ebook): available now at Ohio; your hold at Library 10 is about 4 weeks away"]]

    s = db.query(UserSettings).filter(UserSettings.setting_key == hw.SETTING_STATE).one()
    state = json.loads(s.setting_value)
    state["told"]["1|10"]["at"] = (datetime.utcnow() - timedelta(days=15)).isoformat()
    s.setting_value = json.dumps(state)
    db.commit()
    assert hw.run_check(force=True)["told"] == 1
    engine.holds = []
    hw.run_check(force=True)
    db.expire_all()
    assert hw.load_state(db)["finds"] == hw.load_state(db)["told"] == {}


def test_holds_carry_owned_formats_and_the_find(engine, db, monkeypatch):
    book = Book(title="Redwall", author_name_first="A.", author_name_second="Writer")
    db.add(book)
    db.flush()
    db.add(Inventory(book_id=book.id, owned_audio=True, owned_physical=True))
    db.commit()
    hw.run_check()

    async def get(path, params=None, timeout=None):
        return JSONResponse({"holds": [dict(h) for h in engine.holds]})
    monkeypatch.setattr(libby, "_engine_get", get)

    class Req:
        query_params = {}
    db.expire_all()
    out = json.loads(asyncio.run(libby.libby_holds(Req(), current_user=None, db=db)).body)
    redwall, emma = out["holds"]
    assert redwall["owned"] == ["audiobook", "physical"]
    assert redwall["better"]["library"] == "Ohio"
    assert (emma["owned"], emma["better"]) == ([], None)
    assert out["checkedAt"]


def test_the_message_is_one_plain_post(monkeypatch):
    sent = []

    class Client:
        def post(self, url, json):
            sent.append(json)
            return type("R", (), {"raise_for_status": lambda self: None, "status_code": 201})()
    monkeypatch.setattr(bw, "_channel_id", "chan")
    monkeypatch.setattr(bw, "_threads", {})
    text = bw.render("libby", "shorter_waits", "info", None, {"lines": [f"book {i}" for i in range(30)]})
    bw._post(Client(), "libby", text, None, None, ("libby", "shorter_waits") in bw.STANDALONE)
    assert len(sent) == 1 and "root_id" not in sent[0]
    assert "- book 24" in text and "book 25" not in text and "5 more" in text


def test_the_page_says_so(phone):  # noqa: F811
    page, pretend = phone[0](), Libby()
    pretend.holds = [
        hold("1", "10", "Redwall", owned=["physical"], better={"library": "Ohio", "available": True, "wait_days": 0}),
        hold("2", "10", "Emma", owned=["ebook", "audiobook"], dupe="yes"),
        hold("3", "20", "Skysworn", better={"library": "Iowa", "available": False, "wait_days": 3}),
        hold("4", "20", "Destiny")]
    page.route("**/api/libby/**", pretend.handle)
    page.goto(page.url.replace("/journal", "/books"), wait_until="domcontentloaded")
    page.evaluate("setStatus('holds')")
    card(page, "Redwall").get_by_role("button", name="Available now at Ohio").wait_for()
    assert "In library: physical" in card(page, "Redwall").inner_text()
    assert card(page, "Skysworn").get_by_role("button", name="~3d wait at Iowa").count() == 1
    assert card(page, "Destiny").get_by_role("button", name="Compare libraries").count() == 1
    assert "In library" not in card(page, "Destiny").inner_text()
    page.get_by_role("button", name="Already have (1)").click()
    assert page.locator("#booksGrid .card").count() == 1 and card(page, "Emma").count() == 1
    page.get_by_role("button", name="Better library (2)").click()
    assert page.locator("#booksGrid .card").count() == 2
    assert page.errors == []
