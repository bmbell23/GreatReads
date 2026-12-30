"""#511: a book linked before Calibre stored its file becomes an owned ebook later."""
import sqlite3

import pytest

from greatreads.config import settings
from greatreads.models.book import Book
from greatreads.models.inventory import Inventory
from greatreads.services.import_service import import_calibre_book, refresh_calibre_metadata


@pytest.fixture()
def calibre(tmp_path, monkeypatch):
    path = tmp_path / "metadata.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, pubdate TEXT, has_cover INT,
                            path TEXT, series_index REAL);
        CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE books_authors_link (id INTEGER PRIMARY KEY, book INT, author INT);
        CREATE TABLE series (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE books_series_link (id INTEGER PRIMARY KEY, book INT, series INT);
        CREATE TABLE ratings (id INTEGER PRIMARY KEY, rating INT);
        CREATE TABLE books_ratings_link (id INTEGER PRIMARY KEY, book INT, rating INT);
        CREATE TABLE comments (id INTEGER PRIMARY KEY, book INT, text TEXT);
        CREATE TABLE identifiers (id INTEGER PRIMARY KEY, book INT, type TEXT, val TEXT);
        CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE books_tags_link (id INTEGER PRIMARY KEY, book INT, tag INT);
        CREATE TABLE custom_columns (id INTEGER PRIMARY KEY, label TEXT);
        CREATE TABLE data (id INTEGER PRIMARY KEY, book INT, format TEXT, name TEXT);
        INSERT INTO books VALUES (7, 'Murmuration', '2026-04-28', 0, '', 1.0);
        INSERT INTO authors VALUES (1, 'TJ Klune');
        INSERT INTO books_authors_link VALUES (1, 7, 1);
    """)
    conn.commit()
    monkeypatch.setattr(settings, "calibre_db_path", str(path))
    yield conn
    conn.close()


def _link_paperback(db):
    book = Book(title="Murmuration", author_name_first="TJ", author_name_second="Klune")
    db.add(book)
    db.flush()
    db.add(Inventory(book_id=book.id, owned_physical=True))
    db.commit()
    import_calibre_book(db, "7", book_id=book.id)
    return book.id


def _inv(db, book_id):
    db.expire_all()
    return db.query(Inventory).filter_by(book_id=book_id).one()


def test_file_arriving_after_the_link_marks_the_ebook_owned(db, calibre):
    book_id = _link_paperback(db)
    assert not _inv(db, book_id).owned_ebook

    calibre.execute("INSERT INTO data VALUES (1, 7, 'EPUB', 'Murmuration')")
    calibre.commit()
    refresh_calibre_metadata(db)

    inv = _inv(db, book_id)
    assert inv.owned_ebook and inv.owned_physical
    assert refresh_calibre_metadata(db)["updated"] == 0   # settled: no write every sync


def test_ghost_record_stays_unowned(db, calibre):
    book_id = _link_paperback(db)
    refresh_calibre_metadata(db)
    assert not _inv(db, book_id).owned_ebook


def test_ownership_is_not_revoked_when_calibre_has_no_file(db, calibre):
    book_id = _link_paperback(db)
    _inv(db, book_id).owned_ebook = True
    db.commit()
    refresh_calibre_metadata(db)
    assert _inv(db, book_id).owned_ebook
