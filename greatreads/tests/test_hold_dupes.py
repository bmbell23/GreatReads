"""#548: a hold on a format that's already in the library is called out, and placing one asks first."""
import asyncio
import json

from fastapi.responses import JSONResponse

from greatreads.routes import libby
from greatreads.services import hold_watch_service as hw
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


def test_he_is_told_once_and_a_ready_one_is_not_told_twice(engine, db):  # noqa: F811
    own(db, "Redwall", owned_ebook=True)
    own(db, "Emma", owned_audio=True)
    engine.holds = [held("1", "Redwall"), held("2", "Emma", holdType="audiobook", isAvailable=True),
                    held("3", "Emma")]
    engine.run()
    assert engine.needs() == [
        "You already have the ebook, so your hold at Ohio is wasting a slot. Cancel it on the Holds page.",
        "You already have the audiobook, so your hold at Ohio is wasting a slot. Cancel it on the Holds page."]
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
    pretend.holds = [held("9", "Emma")]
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
    assert pretend.calls == [("place", "1", "10")]
    audio.get_by_role("button", name="Place hold").click()      # he doesn't have this one: no question
    page.wait_for_function("_libbyHoldBusy === null")
    assert pretend.calls[-1] == ("place", "2", "10") and page.errors == []
