"""#552: a loan only goes back when its file is really there, and the Loans page says what's next."""
import asyncio
import json
from datetime import datetime, timedelta

import pytest
from fastapi.responses import JSONResponse

from greatreads.models.book import Book
from greatreads.models.external_import import ExternalImport
from greatreads.routes import libby
from greatreads.services import libby_autofulfill_service as af
from greatreads.services import loan_reconcile_service as lr

from .test_hold_buttons import Libby
from .test_loan_reconcile import engine, enqueue, loan, own  # noqa: F401
from .test_session_fold import browser, phone  # noqa: F401


def ago(**kw):
    return (datetime.utcnow() - timedelta(**kw)).isoformat()


@pytest.fixture()
def skysworn(engine, db, monkeypatch):  # noqa: F811
    """Borrowed four days ago; Calibre has a record, and answers ``engine.file``."""
    own(db, "Skysworn")
    db.add(ExternalImport(source="calibre", external_id="7999", book_id=db.query(Book).one().id,
                          action="linked", imported_at=datetime.utcnow() - timedelta(days=4)))
    db.commit()
    engine.loans, engine.file = [loan("1", "Skysworn")], True

    def serves(i):
        assert i == "7999"
        if engine.file is None:
            raise ConnectionError("Calibre is restarting")
        return engine.file
    monkeypatch.setattr(lr, "_calibre_serves", serves)
    return engine


@pytest.mark.parametrize("confirmed", [True, False])
def test_it_goes_back_once_the_file_is_there(skysworn, db, confirmed):
    enqueue(db, "1", "Skysworn", borrowed_at=ago(days=4), **({"confirmed_at": ago(days=4)} if confirmed else {}))
    skysworn.run()
    assert skysworn.returned == ["1"]


@pytest.mark.parametrize("confirmed", [True, False])
def test_an_empty_record_is_not_an_import(skysworn, db, confirmed):
    skysworn.file = False
    enqueue(db, "1", "Skysworn", borrowed_at=ago(days=4), **({"confirmed_at": ago(days=4)} if confirmed else {}))
    skysworn.run()
    skysworn.run(hours=1)
    assert skysworn.returned == [] and skysworn.kicked == ["1"]      # tried again instead
    for _ in range(4):
        skysworn.run(hours=13)
    assert skysworn.returned == [] and "failed 3 times" in skysworn.needs()[0]


@pytest.mark.parametrize("confirmed", [True, False])
def test_calibre_not_answering_changes_nothing(skysworn, db, confirmed):
    skysworn.file = None
    enqueue(db, "1", "Skysworn", borrowed_at=ago(days=4), **({"confirmed_at": ago(days=4)} if confirmed else {}))
    skysworn.run()
    assert skysworn.returned == skysworn.kicked == [] and skysworn.queue() == {"1": confirmed}
    skysworn.file = True
    skysworn.run()
    assert skysworn.returned == ["1"]


def test_an_import_from_before_the_loan_does_not_count(skysworn, db):
    enqueue(db, "1", "Skysworn", borrowed_at=ago(hours=5))
    skysworn.run()
    assert skysworn.queue() == {"1": False}


def test_loans_carry_what_happens_next(engine, db, monkeypatch):  # noqa: F811
    enqueue(db, "1", "Redwall", borrowed_at="2027-01-01T10:00:00", confirmed_at="2027-01-01T10:05:00")
    enqueue(db, "2", "Emma")
    loans = [loan("1", "Redwall"), loan("2", "Emma"), loan("3", "Dune"), loan("1", "Redwall", card="99")]

    async def get(path, params=None, timeout=None):
        return JSONResponse({"loans": loans})
    monkeypatch.setattr(libby, "_engine_get", get)

    class Req:
        query_params = {}
    out = json.loads(asyncio.run(libby.libby_loans(Req(), current_user=None, db=db)).body)["loans"]
    assert [(l["state"], l.get("returnsAt")) for l in out] == [
        ("returning", "2027-01-04T10:00:00"), ("importing", None), ("not_here", None), ("not_here", None)]


def test_the_page_says_so(phone):  # noqa: F811
    page, pretend = phone[0](), Libby()
    loans = [loan("1", "Redwall", state="returning", returnsAt="2099-01-04T18:00:00"),
             loan("2", "Emma", state="returning", returnsAt="2020-01-04T18:00:00"),
             loan("3", "Skysworn", state="importing"), loan("4", "Wild Reverence", state="not_here", loanType="audiobook")]
    page.route("**/api/libby/**", pretend.handle)
    page.route("**/api/libby/loans*", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps({"loans": loans})))
    page.goto(page.url.replace("/journal", "/books"), wait_until="domcontentloaded")
    page.evaluate("setStatus('loans')")

    def card(t):
        return page.locator("#booksGrid .card", has_text=t)
    card("Redwall").wait_for()
    assert "Goes back by itself Jan 4." in card("Redwall").inner_text()
    assert card("Redwall").get_by_role("button", name="Download").count() == 0
    assert "Goes back by itself soon." in card("Emma").inner_text()
    assert "Importing" in card("Skysworn").inner_text()
    assert card("Skysworn").get_by_role("button", name="Download").count() == 1
    assert "Not downloaded" in card("Wild Reverence").inner_text()
    assert "2 in your library, going back by themselves · 1 still importing · 1 not downloaded" in page.inner_text("#booksGrid")
    page.screenshot(path="/tmp/agentbus/ginger/loans.png")
    assert page.errors == []
