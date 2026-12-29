"""#499: a paper sitting is credited with its own pages, not the ebook's or audiobook's."""
import itertools
import json
import time
from datetime import date, timedelta

import pytest
from sqlalchemy import text

from greatreads.models.book import Book
from greatreads.models.reading import Reading

_ids = itertools.count(49900)


@pytest.fixture()
def reading(db):
    book = Book(title="Paper", author_name_first="A", author_name_second="B",
                word_count=100000, page_count=500)
    db.add(book)
    db.flush()
    # reading_activity isn't an ORM table, so its rows outlive the per-test schema reset:
    # a fresh id per test keeps the phys:<id> keys apart.
    r = Reading(id=next(_ids), book_id=book.id, media="Physical", date_started=date.today(),
                current_percent=10)
    db.add(r)
    db.execute(text("INSERT INTO external_imports(source, external_id, book_id, action, imported_at) "
                    "VALUES('calibre', '77', :b, 'linked', '2026-01-01 00:00:00')"), {"b": book.id})
    db.commit()
    return r


def save(client, reading, pct, **params):
    r = client.put(f"/api/readings/{reading.id}/progress",
                   params={"current_percent": pct, "physical": True, **params})
    assert r.status_code == 200


def ebook_moves_to(db, reading, pct):
    db.execute(text("UPDATE read SET current_percent=:p WHERE id=:i"), {"p": pct, "i": reading.id})
    db.execute(text("INSERT OR REPLACE INTO ereader_progress(book_key,data,progress,updated) "
                    "VALUES('77',:d,:f,:u)"),
               {"d": json.dumps({"mediaType": "ebook", "progress": pct / 100}),
                "f": pct / 100, "u": int(time.time() * 1000)})
    db.commit()


def day(db, reading, d=None):
    db.rollback()
    return tuple(db.execute(text("SELECT words, minutes FROM reading_activity "
                                 "WHERE book_key=:k AND activity_date=:d"),
                            {"k": f"phys:{reading.id}", "d": d or date.today().isoformat()}).one())


@pytest.mark.parametrize("media", ["Physical", "Audio"])
def test_ebook_pages_are_not_credited_to_paper(client, db, reading, media):
    db.execute(text("UPDATE read SET media=:m WHERE id=:i"), {"m": media, "i": reading.id})
    db.commit()
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    save(client, reading, 12, client_date=yesterday)
    ebook_moves_to(db, reading, 30)
    save(client, reading, 33, minutes_read=20)
    assert day(db, reading, yesterday)[0] == 2000
    assert day(db, reading) == (3000, 20)


def test_saves_add_up_and_a_page_only_save_keeps_minutes(client, db, reading):
    save(client, reading, 12, minutes_read=15)
    save(client, reading, 15)
    save(client, reading, 15)
    assert day(db, reading) == (5000, 15)


def test_mistyped_page_is_corrected_but_never_below_zero(client, db, reading):
    save(client, reading, 80)
    save(client, reading, 13)
    assert day(db, reading)[0] == 3000
    save(client, reading, 5)
    assert day(db, reading)[0] == 0


def test_ebook_overshoot_does_not_eat_paper_words(client, db, reading):
    save(client, reading, 13)
    ebook_moves_to(db, reading, 40)
    save(client, reading, 38)
    assert day(db, reading)[0] == 3000
