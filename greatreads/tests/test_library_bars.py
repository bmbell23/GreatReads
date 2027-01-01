"""#554: library bars, warnings that open their fix, and moving holds, with a pretend Libby."""
import json

import pytest

from .test_hold_buttons import hold
from .test_session_fold import browser, phone  # noqa: F401  (fixtures; skips without Playwright)


def lib(cid, tid, days, available=False):
    return {"cardId": cid, "titleId": tid, "key": cid, "estimatedWaitDays": days, "isAvailable": available}


class Libby:
    def __init__(self):
        self.holds = [hold("1", "10", "Redwall", estimatedWaitDays=30), hold("2", "10", "Emma", True),
                      hold("3", "20", "Skysworn")]
        self.loans = [{"id": "9", "cardId": "30", "title": "Dune", "author": "F. H.", "libraryName": "Denver",
                       "loanType": "ebook", "daysLeft": 5}]
        card = {"loans": 0, "loanLimit": 5, "holdLimit": 10, "hasCredentials": True, "can_harvest": False}
        self.cards = [{**card, "cardId": "10", "cardLabel": "Boston", "holdLimit": 3, "holds": 2},
                      {**card, "cardId": "20", "cardLabel": "Pueblo", "holds": 1, "card_expired": True,
                       "advantageKey": "pueblo", "websiteId": "7"},
                      {**card, "cardId": "30", "cardLabel": "Denver", "loans": 1},
                      {**card, "cardId": "40", "cardLabel": "Full", "holdLimit": 0},
                      {**card, "cardId": "50", "cardLabel": "No login", "hasCredentials": False}]
        self.needs = [{"key": "card:20:the card has expired", "title": "Pueblo", "text": "The card has expired."},
                      {"key": "parked:1|10", "title": "Redwall", "text": "Borrowing failed."},
                      {"key": "return:9|30", "title": "Dune", "text": "Won't go back."}]
        self.calls, self.fail, self.late, self.down = [], set(), False, False

    def handle(self, route):
        req = route.request
        path = req.url.split("/api/libby/")[1].split("?")[0]
        status, body = 200, {}
        if path in ("holds", "loans"):
            body = {path: getattr(self, path)}
            status = 502 if self.down else 200
        elif path == "needs-you":
            body = {"items": self.needs}
        elif path == "cards/status":
            body = {"cards": self.cards}
        elif path == "search":
            tid = next(h["id"] for h in self.holds if h["title"] in req.url)
            libs = [lib("20", tid, 1), lib("30", tid, 20), lib("30", "other-edition", 1, True), lib("40", tid, 2),
                    lib("50", tid, 3)]
            body = {"results": [{"title": "x", "formats": {"ebook": {"libraries": libs}}}]}
        elif path.startswith("holds/"):
            data, action = json.loads(req.post_data), path.split("/")[1]
            tid, cid = data["title_id"], data["card_id"]
            self.calls.append((action, tid, cid))
            mine = [h for h in self.holds if (h["id"], h["cardId"]) == (tid, cid)]
            if action in self.fail:
                status, body = 500, {"error": "Libby said no"}
                if self.late and action == "place":       # Libby took it, but the reply timed out
                    self.holds.append({**next(h for h in self.holds if h["id"] == tid), "cardId": cid})
            elif action == "cancel":
                self.holds = [h for h in self.holds if h not in mine]
            elif action == "place":
                self.holds.append({**next(h for h in self.holds if h["id"] == tid), "cardId": cid, "suspended": False})
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))


@pytest.fixture()
def shelf(phone):  # noqa: F811
    page, libby = phone[0](), Libby()
    page.route("**/api/libby/**", libby.handle)
    page.goto(page.url.replace("/journal", "/books"), wait_until="domcontentloaded")
    page.evaluate("setStatus('holds')")
    page.locator(".libby-bar[data-card='10']").wait_for()
    page.locator(".libby-need").first.wait_for()
    return page, libby


def sheet(page, cid):
    page.click(f".libby-bar[data-card='{cid}']")
    page.locator("#libbyLibraryModal.show").wait_for()
    return page.locator("#libbyLibraryModal")


def move(m, title):
    row = m.locator(".libby-sheet-hold", has_text=title)
    row.get_by_text("Move to Denver").click()
    row.get_by_text("Move it").click()


def test_bars_show_used_and_free_and_fold_the_idle_ones(shelf):
    page, _ = shelf
    text = {c: " ".join(page.inner_text(f".libby-bar[data-card='{c}']").split()) for c in ("10", "20", "30")}
    assert "Loans 0 of 5 5 free" in text["10"] and "Holds 2 of 3 1 free" in text["10"] and "Free up holds" in text["10"]
    assert "Card expired" in text["20"] and "Loans 1 of 5 4 free" in text["30"]
    assert page.locator(".libby-bar").first.get_attribute("data-card") == "20"     # broken with holds on it: first
    assert "2 more libraries with nothing on them" in page.inner_text("#booksGrid")
    assert not page.locator(".libby-bar[data-card='40']").is_visible()
    page.evaluate("setStatus('loans')")
    page.locator("#booksGrid .card", has_text="Dune").wait_for()
    page.locator(".libby-bar[data-card='30']").wait_for()
    assert page.errors == []


def test_move_places_the_new_hold_first_and_offers_only_cards_that_can_take_it(shelf):
    page, libby = shelf
    m = sheet(page, "10")
    row = m.locator(".libby-sheet-hold", has_text="Redwall")
    row.get_by_text("Move to Denver").wait_for()
    assert row.get_by_role("button").all_inner_texts() == ["Move to Denver (~3w wait)", "Cancel hold"]
    row.get_by_text("Move to Denver").click()
    assert libby.calls == []                                                      # it asks first
    row.get_by_text("Move it").click()
    m.get_by_text("“Redwall” moved to Denver.").wait_for()
    assert libby.calls == [("place", "1", "30"), ("cancel", "1", "10")]
    assert m.locator(".libby-sheet-hold").count() == 1
    page.locator(".libby-bar[data-card='10']", has_text="Holds 1 of 3").wait_for()
    assert page.errors == []


def test_a_paused_hold_stays_paused_when_it_moves(shelf):
    page, libby = shelf
    m = sheet(page, "10")
    move(m, "Emma")
    m.get_by_text("“Emma” moved to Denver.").wait_for()
    assert libby.calls == [("place", "2", "30"), ("suspend", "2", "30"), ("cancel", "2", "10")]


def test_a_refused_move_keeps_the_old_hold(shelf):
    page, libby = shelf
    libby.fail = {"place"}
    m = sheet(page, "10")
    move(m, "Redwall")
    m.get_by_text("“Redwall” stayed where it was. Libby said no").wait_for()
    assert libby.calls == [("place", "1", "30")]


def test_cancel_asks_first(shelf):
    page, libby = shelf
    row = sheet(page, "10").locator(".libby-sheet-hold", has_text="Redwall")
    row.get_by_text("Cancel hold").click()
    row.get_by_text("Lose your place in line?").wait_for()
    assert libby.calls == []
    row.get_by_text("Cancel hold").click()
    page.get_by_text("Hold on “Redwall” cancelled.").wait_for()
    assert libby.calls == [("cancel", "1", "10")]


def test_a_card_warning_leads_to_its_sign_in_form(shelf):
    page, _ = shelf
    page.locator(".libby-need", has_text="The card has expired").click()
    page.get_by_role("button", name="Update this card").click()
    page.locator("#libbyModal.show #libbyCards input[type=password]").wait_for()
    assert page.locator("#libbyCards .list-group-item:has(input[type=password]) [data-card]").get_attribute("data-card") == "20"
    assert page.locator("#libbyLibraryModal.show").count() == 0
    assert page.errors == []


def test_hold_and_loan_warnings_go_to_the_book(shelf):
    page, _ = shelf
    page.locator(".libby-need", has_text="Redwall").click()
    page.wait_for_function("document.querySelector('[data-lh=\"1|10\"] .card').style.outline !== ''")
    page.locator(".libby-need", has_text="Dune").click()
    page.wait_for_function("document.querySelector('[data-lh=\"9|30\"] .card')?.style.outline")
    assert page.evaluate("shelfStatus") == "loans"


def test_a_fixed_card_drops_its_warning(shelf):
    page, libby = shelf
    libby.cards[1]["card_expired"] = False
    page.evaluate("loadLibbyLoansHolds('holds', true)")
    page.locator(".libby-need", has_text="The card has expired").wait_for(state="detached")
    assert page.locator(".libby-need").count() == 2


def test_a_move_that_timed_out_but_landed_is_finished(shelf):
    page, libby = shelf
    libby.fail, libby.late = {"place"}, True
    m = sheet(page, "10")
    move(m, "Redwall")
    m.get_by_text("“Redwall” moved to Denver.").wait_for()
    assert libby.calls == [("place", "1", "30"), ("cancel", "1", "10")]


def test_a_hold_left_in_two_places_cannot_move_again(shelf):
    page, libby = shelf
    libby.fail = {"cancel"}
    m = sheet(page, "10")
    move(m, "Redwall")
    m.get_by_text("the old hold at Boston is still there").wait_for()
    row = m.locator(".libby-sheet-hold", has_text="Redwall")
    row.get_by_text("Also on hold at Denver").wait_for()
    assert row.get_by_text("Move to").count() == 0


def test_nothing_can_change_when_the_list_could_not_be_re_read(shelf):
    page, libby = shelf
    m = sheet(page, "10")
    m.locator(".libby-sheet-hold", has_text="Emma").get_by_text("Move to Denver").wait_for()
    libby.down = True
    move(m, "Redwall")
    m.get_by_text("Couldn’t re-read your holds").wait_for()
    assert m.locator(".libby-sheet-hold button:enabled").count() == 0


def test_a_result_that_arrives_after_closing_is_a_toast(shelf):
    page, libby = shelf
    libby.fail = {"cancel"}
    m = sheet(page, "10")
    m.locator(".libby-sheet-hold", has_text="Redwall").get_by_text("Move to Denver").click()
    page.evaluate("""() => { const wait = ms => new Promise(r => setTimeout(r, ms));
        const call = GreatReads.apiCall;
        GreatReads.apiCall = async (u, o) => { if (u.includes('/holds/')) await wait(600); return call(u, o); }; }""")
    m.get_by_text("Move it").click()
    m.get_by_role("button", name="Close").click()
    page.locator(".toast", has_text="the old hold at Boston is still there").wait_for()


def test_an_empty_shelf_still_shows_the_bars(shelf):
    page, libby = shelf
    libby.loans = []
    page.evaluate("setStatus('loans')")
    page.get_by_text("No loans right now.").wait_for()
    page.locator(".libby-bar[data-card='10']").wait_for()
