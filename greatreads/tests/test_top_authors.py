"""#509: the authors chart ranks Books, Words and Pages each by its own totals."""
from datetime import date

from greatreads.models.book import Book
from greatreads.models.reading import Reading


def add(db, author, words, pages, times=1, dnf=False):
    book = Book(title=f"By {author}", author_name_first=author, author_name_second="X",
                word_count=words, page_count=pages)
    db.add(book)
    db.flush()
    for _ in range(times):
        end = {"date_dnf": date(2026, 1, 2)} if dnf else {"date_finished_actual": date(2026, 1, 2)}
        db.add(Reading(book_id=book.id, media="Physical", date_started=date(2026, 1, 1),
                       current_percent=50 if dnf else 100, **end))
    db.commit()


def names(client, metric):
    r = client.get("/api/stats/")
    assert r.status_code == 200
    return [a["author"].split()[0] for a in r.json()["top_authors"][metric]]


def test_each_metric_has_its_own_order(client, db):
    add(db, "Wordy", 900000, 100)
    add(db, "Prolific", 1000, 50, times=5)
    add(db, "Pagey", 2000, 5000)
    assert names(client, "books") == ["Prolific", "Wordy", "Pagey"]  # tie: more words first
    assert names(client, "words") == ["Wordy", "Prolific", "Pagey"]
    assert names(client, "pages") == ["Pagey", "Prolific", "Wordy"]


def test_author_outside_top_seven_by_words_still_makes_books(client, db):
    for i in range(7):
        add(db, f"Long{i}", 500000 + i, 900)
    add(db, "Prolific", 1000, 10, times=3)
    assert names(client, "books")[0] == "Prolific"
    assert len(names(client, "books")) == 7
    assert "Prolific" not in names(client, "words")


def test_unfinished_only_author_is_left_out_of_books(client, db):
    add(db, "Done", 1000, 100)
    add(db, "Dropped", 90000, 300, dnf=True)
    assert names(client, "books") == ["Done"]
    assert names(client, "words") == ["Dropped", "Done"]
