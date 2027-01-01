"""#541: pause, resume and filter holds on the Holds page, in a real browser with a pretend Libby."""
import json

import pytest

from .test_session_fold import browser, phone  # noqa: F401  (fixtures; skips without Playwright)


def hold(tid, card, title, suspended=False, **kw):
    return {"id": tid, "cardId": card, "title": title, "author": "A. Writer", "libraryName": f"Library {card}",
            "holdType": "ebook", "holdPosition": 1, "holdsCount": 3, "estimatedWaitDays": 7,
            "isAvailable": False, "suspended": suspended, "placedDate": "2026-10-20", "cover": "", **kw}


class Libby:
    def __init__(self):
        self.holds = [hold("1", "10", "Redwall", True), hold("2", "10", "Destiny"),
                      hold("3", "20", "Skysworn", True), hold("4", "20", "Emma", isAvailable=True)]
        self.calls, self.fail = [], False

    def handle(self, route):
        req = route.request
        path = req.url.split("/api/libby/")[1].split("?")[0]
        status, body = 200, {}
        if path == "holds":
            body = {"holds": self.holds}
        elif path == "cards/status":
            body = {"cards": [{"cardId": "10", "cardLabel": "Boston", "holdLimit": 3},
                              {"cardId": "20", "cardLabel": "Pueblo", "holdLimit": 10, "card_expired": True}]}
        elif path.startswith("holds/"):
            data, action = json.loads(req.post_data), path.split("/")[1]
            self.calls.append((action, data["title_id"], data["card_id"]))
            if self.fail:
                status, body = 500, {"error": "Libby said no"}
            elif action == "cancel":
                self.holds = [h for h in self.holds if h["id"] != data["title_id"]]
            else:
                for h in self.holds:
                    if h["id"] == data["title_id"]:
                        h["suspended"] = action == "suspend"
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))


@pytest.fixture()
def shelf(phone):  # noqa: F811
    page, libby = phone[0](), Libby()
    page.route("**/api/libby/**", libby.handle)
    page.goto(page.url.replace("/journal", "/books"), wait_until="domcontentloaded")
    page.evaluate("setStatus('holds')")
    page.locator(".libby-bar[data-card='10']").wait_for()
    return page, libby


def bar(page, cid):
    return " ".join(page.inner_text(f".libby-bar[data-card='{cid}']").split())


def card(page, title):
    return page.locator("#booksGrid .card", has_text=title)


def test_resume_and_pause_from_the_card(shelf):
    page, libby = shelf
    assert page.text_content("#shelfCount") == "4 holds · 2 paused"
    assert bar(page, "10").startswith("Boston") and "Holds 2 of 3 1 free" in bar(page, "10")
    assert "Card expired" in bar(page, "20") and "Holds 2 of 10 8 free" in bar(page, "20")
    assert card(page, "Emma").get_by_text("Pause hold").count() == 0      # ready: borrow it instead

    card(page, "Redwall").get_by_text("Resume hold").click()
    card(page, "Redwall").get_by_text("Pause hold").wait_for()
    assert page.text_content("#shelfCount") == "4 holds · 1 paused"
    card(page, "Destiny").get_by_text("Pause hold").click()
    card(page, "Destiny").get_by_text("Resume hold").wait_for()
    assert libby.calls == [("unsuspend", "1", "10"), ("suspend", "2", "10")]
    assert page.errors == []


def test_paused_filter_empties_as_holds_resume(shelf):
    page, _ = shelf
    titles = page.locator("#booksGrid .card .fw-semibold.text-truncate")
    page.get_by_role("button", name="Paused (2)").click()
    assert [t.strip() for t in titles.all_inner_texts()] == ["Redwall", "Skysworn"]
    card(page, "Redwall").get_by_text("Resume hold").click()
    page.get_by_role("button", name="Paused (1)").wait_for()
    assert [t.strip() for t in titles.all_inner_texts()] == ["Skysworn"]
    card(page, "Skysworn").get_by_text("Resume hold").click()
    card(page, "Emma").wait_for()                                         # none left: back to every hold
    assert titles.count() == 4


def test_a_refused_resume_stays_paused_and_says_why(shelf):
    page, libby = shelf
    libby.fail = True
    card(page, "Redwall").get_by_text("Resume hold").click()
    page.wait_for_selector("text=Libby said no")
    card(page, "Redwall").locator("button:enabled", has_text="Resume hold").wait_for()
    assert page.text_content("#shelfCount") == "4 holds · 2 paused"


def test_a_cancelled_hold_stays_gone(shelf):
    page, libby = shelf
    page.on("dialog", lambda d: d.accept())
    card(page, "Destiny").get_by_text("Cancel hold").click()
    page.locator(".libby-bar[data-card='10']", has_text="Holds 1 of 3").wait_for()
    assert card(page, "Destiny").count() == 0
    assert libby.calls == [("cancel", "2", "10")]


def test_a_late_wishlist_reply_does_not_cover_the_holds(phone):  # noqa: F811
    page, libby, late = phone[0](), Libby(), []
    page.route("**/api/libby/**", libby.handle)
    page.route("**/api/news/shelf*", lambda r: r.continue_() if late else late.append(r))
    page.goto(page.url.replace("/journal", "/books"), wait_until="domcontentloaded")
    while not late:
        page.wait_for_timeout(20)
    page.evaluate("setStatus('holds')")
    card(page, "Redwall").wait_for()
    with page.expect_response("**/api/news/shelf*"):
        late[0].continue_()
    page.wait_for_timeout(300)
    assert card(page, "Redwall").count() == 1
