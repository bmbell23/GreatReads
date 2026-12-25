"""#442: the duplicate badge must agree with the list it links to."""
import re
from pathlib import Path

import pytest

from greatreads.models.book import Book
from greatreads.models.inventory import Inventory
from greatreads.services import dedup_service as dd


@pytest.fixture(autouse=True)
def _no_background(monkeypatch):
    dd.invalidate_count_cache()
    monkeypatch.setattr(dd.threading.Thread, "start", lambda self: None)
    yield
    dd.invalidate_count_cache()
    dd._refreshing = False


def _owned(db, title, first="Ann", second="Author"):
    b = Book(title=title, author_name_first=first, author_name_second=second)
    db.add(b)
    db.flush()
    db.add(Inventory(book_id=b.id, owned_ebook=True))
    db.commit()
    return b


def _prime(db):
    fp = dd.data_fingerprint(db)
    dd.set_count_cache(len(dd.find_duplicates(db)), fp)


def test_count_is_served_while_library_is_unchanged(db):
    _owned(db, "The Whole Brain Child")
    _owned(db, "The Whole Brain Child")
    _prime(db)
    assert dd.cached_count(db) == {"count": 1, "computing": False}


def test_import_makes_count_unknown_not_stale(db):
    _owned(db, "The Whole Brain Child")
    _prime(db)
    assert dd.cached_count(db)["count"] == 0
    _owned(db, "The Whole Brain Child")
    assert dd.cached_count(db) == {"count": None, "computing": True}


def test_edit_and_delete_make_count_unknown(db):
    _owned(db, "The Whole Brain Child")
    b = _owned(db, "The Whole Brain Child")
    _prime(db)
    b.title = "Something Else Entirely"
    db.commit()
    assert dd.cached_count(db)["count"] is None
    dd._refreshing = False
    _prime(db)
    db.delete(b)
    db.commit()
    assert dd.cached_count(db)["count"] is None


def test_change_during_compute_is_not_masked(db):
    _owned(db, "The Whole Brain Child")
    fp = dd.data_fingerprint(db)
    n = len(dd.find_duplicates(db))
    _owned(db, "The Whole Brain Child")   # lands while the count was being computed
    dd.set_count_cache(n, fp)
    assert dd.cached_count(db)["count"] is None


def test_banner_loads_the_list_before_opening_the_queue():
    html = (Path(dd.__file__).parents[1] / "templates" / "settings.html").read_text()
    banner = html[html.index('id="dd-banner"'):][:600]
    assert re.search(r'onclick="openDupQueueLoaded\(0\)"', banner)
