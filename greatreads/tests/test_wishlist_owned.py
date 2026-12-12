"""Wishlist auto-acquire ownership (#415): GreatReads' own match decides "owned",
not the Libby engine's fuzzy inLibrary flag."""
from greatreads.models.book import Book
from greatreads.models.inventory import Inventory
from greatreads.services import wishlist_acquire_service as wa


def _book(db, title, first, last, **inv):
    b = Book(title=title, author_name_first=first, author_name_second=last)
    db.add(b)
    db.commit()
    if inv:
        db.add(Inventory(book_id=b.id, **inv))
        db.commit()
    return b


def _row(title, author, **flags):
    return {"id": "111", "title": title, "author": author, "libraries": [], **flags}


def test_same_author_other_title_is_not_owned(db):
    _book(db, "East of Eden", "John", "Steinbeck", owned_ebook=True)
    assert wa._owned_in_format(db, "The Grapes of Wrath", "John Steinbeck", "ebook") is None


def test_exact_title_author_is_owned(db):
    b = _book(db, "The Grapes of Wrath", "John", "Steinbeck", owned_ebook=True)
    m = wa._owned_in_format(db, "The Grapes of Wrath", "John Steinbeck", "ebook")
    assert m and m["book_id"] == b.id


def test_ownership_is_per_format(db):
    _book(db, "The Grapes of Wrath", "John", "Steinbeck", owned_ebook=True)
    assert wa._owned_in_format(db, "The Grapes of Wrath", "John Steinbeck", "audiobook") is None


def _stub_engine(monkeypatch, rows):
    monkeypatch.setattr(wa, "_libby_cards", lambda: [])
    monkeypatch.setattr(wa, "_libby_holds", lambda: [])
    monkeypatch.setattr(wa, "_libby_loans", lambda: [])
    monkeypatch.setattr(wa, "_libby_search", lambda title, fmt: rows)


def test_attempt_ignores_engine_inlibrary_flag(db, monkeypatch):
    _book(db, "East of Eden", "John", "Steinbeck", owned_ebook=True)
    want = _book(db, "The Grapes of Wrath", "John", "Steinbeck")
    _stub_engine(monkeypatch, [_row("The Grapes of Wrath", "John Steinbeck", inLibrary=True)])
    res = wa._attempt(db, want, "ebook")
    # Not skipped as owned or no_match: it got as far as looking for a card (none stubbed).
    assert res["status"] == wa.UNAVAILABLE


def test_attempt_skips_owned_with_owned_status(db, monkeypatch):
    _book(db, "The Grapes of Wrath", "John", "Steinbeck", owned_ebook=True)
    want = _book(db, "The Grapes of Wrath", "John", "Steinbeck")
    _stub_engine(monkeypatch, [_row("The Grapes of Wrath", "John Steinbeck")])
    res = wa._attempt(db, want, "ebook")
    assert res["status"] == wa.OWNED
