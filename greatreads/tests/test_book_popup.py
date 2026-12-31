"""#531: the book popup's read award follows the number of FINISHED reads, in a real browser."""
from datetime import date

from greatreads.models.book import Book
from greatreads.models.reading import Reading

from .test_session_fold import browser, phone  # noqa: F401  (fixtures; skips without Playwright)


def test_award_counts_finished_reads_only(db, phone):  # noqa: F811
    new_page, _ = phone
    book = Book(title="The Hobbit", page_count=307, word_count=95356)
    db.add(book)
    db.flush()
    db.add_all([
        Reading(book_id=book.id, media="Physical", date_started=date(2003, 5, 19), date_finished_actual=date(2003, 6, 1)),
        Reading(book_id=book.id, media="Audio", date_started=date(2024, 12, 30), date_finished_actual=date(2025, 1, 2)),
        Reading(book_id=book.id, media="Ebook", date_started=date(2025, 5, 6), date_dnf=date(2025, 5, 9)),
        Reading(book_id=book.id, media="Physical", reread=True),   # planned
    ])
    unread = Book(title="Untouched", page_count=10)
    db.add(unread)
    db.commit()
    page = new_page()
    show = "async id => GreatReads.openBookActions({ id, title: 'x' }, {})"

    page.evaluate(show, book.id)   # the page's copy has no read_count or readings
    page.wait_for_selector("#gbaCover[data-tier='2']")
    assert page.text_content(".gba-seal") == "×2"
    assert page.locator(".gba-award-count").inner_text() == "Read twice"
    assert [t.strip() for t in page.locator(".gba-read-line").all_inner_texts()] == [
        "May 6 – May 9, 2025 (did not finish)",
        "Dec 30, 2024 – Jan 2, 2025",
        "May 19 – Jun 1, 2003",
    ]

    page.evaluate(show, unread.id)
    page.wait_for_selector(".gba-unread")
    assert page.get_attribute("#gbaCover", "data-tier") == "0"
    assert page.errors == []
