"""#558: the ebook's real word count replaces a placeholder; a typed one is kept."""
import sqlite3
from pathlib import Path

from sqlalchemy import text

from greatreads.database import _ensure_columns, engine
from greatreads.models.book import Book
from greatreads.models.external_import import ExternalImport
from greatreads.services import import_service
from greatreads.services.import_service import import_calibre_book, refresh_calibre_metadata

from .test_ebook_ownership_resync import calibre  # noqa: F401 — fixture


def _count(conn, words, cal_id=7, has_file=True):
    conn.executescript("""
        INSERT OR IGNORE INTO custom_columns VALUES (1, 'word_count');
        CREATE TABLE IF NOT EXISTS custom_column_1 (id INTEGER PRIMARY KEY, book INT UNIQUE, value INT);
    """)
    conn.execute("INSERT OR REPLACE INTO custom_column_1 (book, value) VALUES (?, ?)", (cal_id, words))
    if has_file:
        conn.execute("INSERT INTO data (book, format, name) VALUES (?, 'EPUB', 'x')", (cal_id,))
    conn.commit()


def _book(db, words, source=None, cal_id="7"):
    book = Book(title="Murmuration", word_count=words, word_count_source=source)
    db.add(book)
    db.flush()
    if cal_id:
        db.add(ExternalImport(source="calibre", external_id=cal_id, book_id=book.id, action="linked"))
    db.commit()
    return book.id


def _got(db, book_id):
    db.expire_all()
    b = db.get(Book, book_id)
    return b.word_count, b.word_count_source


def test_linking_an_ebook_replaces_the_placeholder(db, calibre):  # noqa: F811
    _count(calibre, 234561)
    book_id = _book(db, 235000, cal_id=None)
    import_calibre_book(db, "7", book_id=book_id)
    assert _got(db, book_id) == (234561, "ebook")


def test_sync_replaces_a_guess_once_calibre_has_counted(db, calibre):  # noqa: F811
    book_id = _book(db, 141000, "audio")
    refresh_calibre_metadata(db)
    assert _got(db, book_id) == (141000, "audio")
    _count(calibre, 234561)
    refresh_calibre_metadata(db)
    assert _got(db, book_id) == (234561, "ebook")
    assert book_id not in refresh_calibre_metadata(db)["book_ids"]   # settled


def test_record_without_a_file_changes_nothing(db, calibre):  # noqa: F811
    _count(calibre, 10, has_file=False)
    book_id = _book(db, 235000)
    refresh_calibre_metadata(db)
    assert _got(db, book_id) == (235000, None)


def test_typed_count_survives_and_clearing_it_hands_back_to_the_ebook(db, client, calibre):  # noqa: F811
    _count(calibre, 234561)
    book_id = _book(db, 235000)
    # Saving the form without touching the count doesn't claim it as typed.
    assert client.put(f"/api/books/{book_id}", json={"word_count": 235000}).status_code == 200
    assert _got(db, book_id) == (235000, None)
    client.put(f"/api/books/{book_id}", json={"word_count": 200000})
    refresh_calibre_metadata(db)
    assert _got(db, book_id) == (200000, "typed")
    client.put(f"/api/books/{book_id}", json={"word_count": None})
    db.expire_all()   # the API wrote through its own session
    refresh_calibre_metadata(db)
    assert _got(db, book_id) == (234561, "ebook")


def test_two_linked_editions_do_not_swap_back_and_forth(db, calibre):  # noqa: F811
    calibre.execute("INSERT INTO books VALUES (8, 'Murmuration (bonus)', '2026-04-28', 0, '', 1.0)")
    _count(calibre, 100)
    _count(calibre, 120, cal_id=8)
    book_id = _book(db, 100)
    db.add(ExternalImport(source="calibre", external_id="8", book_id=book_id, action="linked"))
    db.commit()
    for _ in range(2):
        refresh_calibre_metadata(db)
        assert _got(db, book_id) == (100, "ebook")


def test_bulk_correction_backs_up_first_and_stops_if_it_cannot(db, calibre, monkeypatch):  # noqa: F811
    monkeypatch.setattr(import_service, "_WORD_COUNT_BACKUP_AT", 1)
    _count(calibre, 234561)
    book_id = _book(db, 235000)

    real = import_service._backup_db
    monkeypatch.setattr(import_service, "_backup_db", lambda label: 1 / 0)
    refresh_calibre_metadata(db)
    assert _got(db, book_id) == (235000, None)

    made = []
    monkeypatch.setattr(import_service, "_backup_db", lambda label: made.append(real(label)) or made[-1])
    refresh_calibre_metadata(db)
    assert _got(db, book_id) == (234561, "ebook")
    copy = sqlite3.connect(made[0])
    assert copy.execute("SELECT word_count FROM books WHERE id = ?", (book_id,)).fetchone() == (235000,)
    copy.close()
    Path(made[0]).unlink()


def test_merge_carries_the_source_with_the_count(db, client):
    keep, lose = _book(db, 141000, "audio", cal_id=None), _book(db, 234561, "ebook", cal_id=None)
    r = client.post("/api/books/merge", json={"survivor_id": keep, "loser_id": lose,
                                          "fields": {"word_count": 234561}})
    assert r.status_code == 200, r.text
    assert _got(db, keep) == (234561, "ebook")


def test_adding_the_column_keeps_the_two_known_good_counts(db):
    db.execute(text("ALTER TABLE books DROP COLUMN word_count_source"))
    db.execute(text("INSERT INTO books (id, title, word_count, cover) VALUES "
                    "(2038, 'Little Women', 189290, 0), (733, 'Something Else', 5, 0)"))
    db.commit()
    db.close()
    engine.dispose()   # pooled connections still remember the old schema
    _ensure_columns()
    with engine.connect() as conn:
        rows = dict(conn.execute(text("SELECT id, word_count_source FROM books")).fetchall())
    assert rows == {2038: "typed", 733: None}
