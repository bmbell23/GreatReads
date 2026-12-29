"""#501: a paper sitting runs from a confirmed page to a confirmed page."""
import pytest

from greatreads.models.book import Book
from greatreads.models.reading import Reading
from .test_paper_words import day, ebook_moves_to, reading, save  # noqa: F401


def sitting(client, reading, start, end, sid, **params):
    save(client, reading, end, start_percent=start, start_confirmed=True, session_id=sid,
         session_start_ms=1, session_seconds=600, **params)


def test_credit_runs_between_the_confirmed_pages(client, db, reading):
    ebook_moves_to(db, reading, 30)
    sitting(client, reading, 33, 35, f"a{reading.id}")       # our guess was 3% short
    assert day(db, reading)[0] == 2000
    ebook_moves_to(db, reading, 50)
    sitting(client, reading, 48, 49, f"b{reading.id}")       # our guess was past the page
    assert day(db, reading)[0] == 3000


def test_saving_a_sitting_twice_counts_it_once(client, db, reading):
    sitting(client, reading, 10, 13, f"c{reading.id}")
    sitting(client, reading, 10, 13, f"c{reading.id}")
    assert day(db, reading)[0] == 3000
    sitting(client, reading, 11, 13, f"c{reading.id}")       # start page fixed
    assert day(db, reading)[0] == 2000


def test_asks_only_when_the_page_is_a_guess(client, db, reading):
    def ask():
        return client.get(f"/api/readings/{reading.id}/paper-start").json()
    assert ask()["ask"] is True                              # never read on paper
    save(client, reading, 57.8)
    assert ask() == {"ask": False, "percent": 57.8, "page": 289, "setup": False}
    ebook_moves_to(db, reading, 60)
    assert ask() == {"ask": True, "percent": 60, "page": 300, "setup": False}


@pytest.mark.parametrize("pages", [371, 408, 625, 1201])
def test_a_saved_page_reads_back_as_itself(pages):
    from datetime import date
    r = Reading(media="Physical", date_started=date.today(),
                book=Book(title="T", page_count=pages, word_count=1000))
    for p in range(pages + 1):
        r.current_percent = p / pages * 100
        assert r.current_progress_page == p
