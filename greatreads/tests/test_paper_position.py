"""#475: a physical sitting is shared as a paper position, whatever format the reading is."""
import json
from datetime import date

import pytest
from sqlalchemy import text

from greatreads import ereader_api
from greatreads.database import engine
from greatreads.models.book import Book
from greatreads.models.reading import Reading


@pytest.mark.parametrize("media", ["Physical", "Ebook", "Audio"])
def test_sitting_is_stamped_physical_and_reaches_the_ebook(client, db, monkeypatch, media):
    monkeypatch.setattr(ereader_api, 'GREATREADS_DB', engine.url.database)
    # Story runs over pages 40-440 of 500 on paper and 10-90 % of the ebook file.
    book = Book(title="Paper", author_name_first="A", author_name_second="B", word_count=100000,
                page_count=500, content_start_page=40, content_end_page=440,
                content_start_pct=10, content_end_pct=90)
    db.add(book)
    db.flush()
    reading = Reading(book_id=book.id, media=media, date_started=date.today())
    db.add(reading)
    db.execute(text("INSERT INTO external_imports(source, external_id, book_id, action, imported_at) "
                    "VALUES('calibre', '77', :b, 'linked', '2026-01-01 00:00:00')"), {"b": book.id})
    db.commit()

    r = client.put(f"/api/readings/{reading.id}/progress",
                   params={"current_percent": 48, "physical": True})      # page 240: halfway
    assert r.status_code == 200

    rec = json.loads(db.execute(text("SELECT data FROM ereader_progress WHERE book_key='77'")).scalar())
    assert rec["storyFmt"] == "physical"
    assert rec["storyFrac"] == pytest.approx(0.5)
    assert client.get("/api/progress/77?as=ebook").json()["progress"] == pytest.approx(0.5)
