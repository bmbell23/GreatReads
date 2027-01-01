"""#403: loans that fell out of the queue come back, and what needs a person reaches him once."""
import json
from datetime import date, datetime, timedelta

import pytest

from greatreads.models.book import Book
from greatreads.models.event_log import EventLog
from greatreads.models.inventory import Inventory
from greatreads.services import bookworm_service as bw
from greatreads.services import libby_autofulfill_service as af
from greatreads.services import loan_reconcile_service as lr

from .test_hold_buttons import Libby, hold
from .test_session_fold import browser, phone  # noqa: F401


def loan(tid, title, card="10", days=10, **kw):
    return {"id": tid, "cardId": card, "title": title, "author": "Ann Writer", "loanType": "ebook",
            "downloadEligible": True, "expireDate": (date.today() + timedelta(days=days)).isoformat(), **kw}


class Engine:
    def __init__(self, db):
        self.db, self.loans, self.holds, self.down, self.fail = db, [], [], False, None
        self.cards = [{"cardId": "10", "name": "Ohio", "hasCredentials": True, "can_harvest": True},
                      {"cardId": "20", "name": "Pueblo", "hasCredentials": False, "card_expired": True}]
        self.kicked, self.returned, self.refuse_return = [], [], False

    def get(self, path, timeout=None):
        if self.down:
            raise RuntimeError("engine down")
        return {"/api/loans": {"loans": self.loans}, "/api/holds": {"holds": self.holds},
                "/api/cards/status": {"cards": self.cards}}[path]

    def post(self, path, body, timeout=None):
        if path == "/api/loans/return":
            if self.refuse_return:
                return 500, {"error": "no"}
            self.returned.append(body["title_id"])
            self.loans = [l for l in self.loans if l["id"] != body["title_id"]]
            return 200, {"success": True}
        assert path == "/api/download" and body["no_return"] is True
        self.kicked.append(body["title_id"])
        return (500, {"error": self.fail}) if self.fail else (200, {"success": True, "filename": "x.acsm"})

    def run(self, hours=0):
        """One pass, ``hours`` after the last: everything remembered gets that much older."""
        from greatreads.models.user_settings import UserSettings

        def older(x):
            if isinstance(x, dict):
                return {k: older(v) for k, v in x.items()}
            if isinstance(x, list):
                return [older(v) for v in x]
            try:
                return (datetime.fromisoformat(x) - timedelta(hours=hours)).isoformat()
            except (TypeError, ValueError):
                return x
        self.db.expire_all()
        for s in self.db.query(UserSettings).filter(UserSettings.setting_key.in_(
                [af.SETTING_PENDING, lr.SETTING_LOANS, lr.SETTING_NEEDS])):
            s.setting_value = json.dumps(older(json.loads(s.setting_value)))
        self.db.commit()
        af.run_autofulfill(self.db, force=True)
        self.db.expire_all()

    def queue(self):
        return {p["title_id"]: bool(p.get("confirmed_at")) for p in af._get_json(self.db, af.SETTING_PENDING, [])}

    def needs(self):
        return [i["text"] for i in af._get_json(self.db, lr.SETTING_NEEDS, {}).get("items", [])]

    def pings(self):
        return [len(json.loads(r.detail)["items"]) for r in
                self.db.query(EventLog).filter(EventLog.event == "needs_you").order_by(EventLog.id)]


@pytest.fixture()
def engine(db, monkeypatch):
    e = Engine(db)
    monkeypatch.setattr(af, "_engine_get", e.get)
    monkeypatch.setattr(af, "_engine_post", e.post)
    return e


def own(db, title, **kw):
    b = Book(title=title, author_name_first="Ann", author_name_second="Writer")
    db.add(b)
    db.flush()
    db.add(Inventory(book_id=b.id, **kw))
    db.commit()


def enqueue(db, tid, title, **kw):
    q = af._get_json(db, af.SETTING_PENDING, [])
    at = (datetime.utcnow() - timedelta(hours=2)).isoformat()
    af._set(db, af.SETTING_PENDING, json.dumps(q + [{"title_id": tid, "card_id": "10", "title": title,
                                                     "author": "Ann Writer", "borrowed_at": at, **kw}]))


def test_an_orphan_in_the_library_is_returned_after_the_min_age(engine, db):
    own(db, "Redwall", owned_ebook=True)
    engine.loans = [loan("1", "Redwall")]
    engine.run()
    assert engine.queue() == {}                      # maybe a borrow still in progress
    engine.run(hours=1)
    assert engine.queue() == {"1": True} and engine.returned == []
    engine.run(hours=80)
    assert engine.returned == ["1"] and engine.queue() == {} and engine.kicked == []


def test_owning_another_format_or_a_lookalike_is_not_owning_it(engine, db):
    own(db, "Redwall", owned_audio=True)
    own(db, "Mariel of Redwall", owned_ebook=True)
    engine.loans = [loan("1", "Redwall")]
    engine.run()
    engine.run(hours=1)
    assert engine.kicked == ["1"] and engine.queue() == {"1": False} and engine.returned == []


def test_a_near_title_is_never_returned_he_is_asked(engine, db):
    own(db, "Mistborn", owned_ebook=True)
    own(db, "Dune: A Novel", owned_ebook=True)
    engine.loans = [loan("1", "Mistborn: Secret History"), loan("2", "Dune")]
    engine.run()
    engine.run(hours=1)
    assert engine.queue() == {"2": True} and engine.kicked == []
    assert "very similar title" in engine.needs()[0]


def test_an_empty_answer_is_not_an_empty_shelf(engine, db):
    enqueue(db, "1", "Redwall")
    engine.cards = []
    engine.run()
    assert engine.queue() == {"1": False}


def test_an_interrupted_download_still_counts(engine, db, monkeypatch):
    engine.loans = [loan("1", "Redwall")]
    engine.run()

    def die(*a):
        raise RuntimeError("restarted")
    monkeypatch.setattr(af, "kick_download", die)
    engine.run(hours=1)
    assert af._get_json(db, lr.SETTING_LOANS, {})["1|10"]["tries"] == 1


def test_failed_downloads_are_retried_then_reach_him_once(engine, db):
    engine.loans, engine.fail = [loan("1", "Redwall")], "timed out"
    engine.run()
    for h in (1, 1, 7, 7):
        engine.run(hours=h)
    assert engine.kicked == ["1"] * 3                # not again within 6 hours
    assert engine.needs() == [] or "failed 3 times" in engine.needs()[0]
    engine.run(hours=7)
    engine.run(hours=7)
    assert engine.kicked == ["1"] * 3 and engine.returned == []
    assert "failed 3 times (timed out)" in engine.needs()[0] and "It expires" in engine.needs()[0]
    assert engine.pings() == [1]
    engine.loans[0]["expireDate"] = date.today().isoformat()
    engine.run()
    assert engine.pings() == [1, 1]                  # last call
    engine.loans = []
    engine.run()
    assert engine.needs() == []


def test_a_download_that_never_imports_keeps_its_tries(engine):
    engine.loans = [loan("1", "Redwall")]
    engine.run()
    engine.run(hours=1)
    for _ in range(6):
        engine.run(hours=13)
    assert engine.kicked == ["1"] * 3
    assert "never reached the library" in engine.needs()[0]


def test_a_card_problem_is_told_and_heals_itself(engine):
    engine.cards[0]["hasCredentials"] = False
    engine.loans = [loan("1", "Redwall")]
    engine.run()
    engine.run(hours=1)
    assert engine.kicked == [] and "no website login saved" in engine.needs()[0]
    engine.cards[0]["hasCredentials"] = True
    engine.run(hours=1)
    assert engine.kicked == ["1"] and engine.needs() == []


def test_queue_entries_whose_loan_is_gone_are_dropped(engine, db):
    enqueue(db, "1", "Blood and Bone", confirmed_at=datetime.utcnow().isoformat(), file_ok=True)
    enqueue(db, "2", "Lost")
    enqueue(db, "3", "Just borrowed", borrowed_at=datetime.utcnow().isoformat())
    engine.run()
    assert set(engine.queue()) == {"3"}
    assert [r.title for r in db.query(EventLog).filter(EventLog.event == "loan_lost")] == ["Lost"]


def test_no_answer_from_libby_changes_nothing(engine, db):
    enqueue(db, "1", "Redwall")
    engine.down = True
    engine.run()
    assert engine.queue() == {"1": False} and engine.pings() == []


def test_a_refused_return_is_told_after_a_day(engine, db):
    engine.loans, engine.refuse_return = [loan("1", "Redwall")], True
    old = (datetime.utcnow() - timedelta(days=5)).isoformat()
    enqueue(db, "1", "Redwall", borrowed_at=old, confirmed_at=old, file_ok=True)
    engine.run()
    assert engine.needs() == []
    engine.run(hours=25)
    assert "won't take it back" in engine.needs()[0]


def test_audiobook_loans_get_a_day_before_he_hears(engine):
    engine.loans = [loan("1", "Redwall", loanType="audiobook", downloadEligible=False)]
    engine.run()
    engine.run(hours=2)
    assert engine.needs() == [] and engine.kicked == []
    engine.run(hours=23)
    assert "never downloaded" in engine.needs()[0] and engine.kicked == []
    engine.cards[0]["can_harvest"] = False
    engine.run()
    assert "can't download audiobooks here" in engine.needs()[0]


def test_holds_that_wait_for_him(engine):
    engine.holds = [hold("1", "20", "Emma"), hold("2", "20", "Persuasion", isAvailable=True),
                    hold("3", "10", "Dune", isAvailable=True, holdType="audiobook"),
                    hold("4", "10", "Waiting", holdType="audiobook")]
    engine.run()
    card_text, audio = engine.needs()
    assert card_text == "The card has expired, and 2 holds are waiting on it. Tap this on the Holds page to fix it."
    assert "audiobook is ready at Ohio" in audio
    for _ in range(3):
        engine.run(hours=50)
    assert engine.pings() == [2]
    engine.run(hours=50)
    assert engine.pings() == [2, 2]                  # a week on, still waiting


def test_the_message_mentions_him_but_nobody_else():
    text = bw.render("libby", "needs_you", "warn", None, {"items": [{"title": "A @channel book", "text": "do it"}]})
    assert text.startswith("🙋 @brandon **needs you** (1)\n") and "@channel" not in text
    assert ("libby", "needs_you") in bw.STANDALONE


def test_the_pages_show_it(phone):  # noqa: F811
    page, pretend = phone[0](), Libby()
    page.route("**/api/libby/**", pretend.handle)
    page.route("**/api/libby/needs-you", lambda r: r.fulfill(
        status=200, content_type="application/json", body='{"items": [{"title": "Pueblo", "text": "The card <b>expired</b>"}]}'))
    page.route("**/api/libby/loans", lambda r: r.fulfill(
        status=200, content_type="application/json", body=json.dumps({"loans": [loan("1", "Redwall")]})))
    page.goto(page.url.replace("/journal", "/books"), wait_until="domcontentloaded")
    for shelf in ("holds", "loans"):
        page.evaluate("s => setStatus(s)", shelf)
        page.wait_for_selector("#booksGrid .card")
        page.wait_for_selector("text=Needs you (1)")
        assert "Pueblo: The card <b>expired</b>" in page.inner_text(".libby-needs")
    assert page.errors == []
