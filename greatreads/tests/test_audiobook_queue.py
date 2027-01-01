"""Audiobook download queue (#539): a second request waits its turn instead of vanishing."""
import asyncio
import json
from datetime import datetime, timedelta

import pytest
from fastapi.responses import JSONResponse

from greatreads.models.event_log import EventLog
from greatreads.routes import libby
from greatreads.services import audiobook_queue_service as aq
from greatreads.services import wishlist_acquire_service as wa


class Engine:
    """The real engine's contract: one job; a start while busy returns the running job, 200."""

    def __init__(self):
        self.state = {"active": False, "phase": "idle", "title_id": None, "title": None}
        self.started = []
        self.refuse = None      # (status, error) for the next starts
        self.down = False

    async def get(self, path, params=None, timeout=None):
        return JSONResponse({"error": "down"}, status_code=502) if self.down else JSONResponse(self.state)

    async def post(self, path, body, timeout=None):
        if self.down:
            return JSONResponse({"error": "down"}, status_code=502)
        if path != "/api/audiobook/download":
            return JSONResponse({"success": True})
        if self.refuse:
            return JSONResponse({"error": self.refuse[1]}, status_code=self.refuse[0])
        if not self.state["active"]:
            self.started.append(body)
            self.state = {"active": True, "phase": "borrow", "title_id": body["title_id"], "title": None}
        return JSONResponse(self.state)

    def finish(self, phase="done", **kw):
        self.state = {**self.state, "active": False, "phase": phase, **kw}


@pytest.fixture()
def engine(db, monkeypatch):
    e = Engine()
    monkeypatch.setattr(libby, "_engine_get", e.get)
    monkeypatch.setattr(libby, "_engine_post", e.post)
    monkeypatch.setattr(libby, "_AUDIOBOOK_POLL_SECONDS", 0.01)
    libby.audio_watchers.clear()
    libby.audio_results.clear()
    return e


def tap(tid, title):
    return libby.libby_audiobook_download(libby.AudiobookDownloadRequest(
        title_id=tid, card_id="9", title=title, borrow=True, return_after=True), current_user=None)


def state(tid):
    return libby.libby_audiobook_download_status(title_id=tid, current_user=None)


def events(db, name):
    db.expire_all()
    return [(r.title, json.loads(r.detail)) for r in db.query(EventLog).filter(EventLog.event == name)]


def test_second_audiobook_queues_then_starts(engine, db):
    async def go():
        await tap("1", "1984")
        r = await tap("2", "Other Worlds")
        assert (r["queued"], r["position"], r["behind"]) == (True, 1, "1984")
        r3 = await tap("3", "Dune")
        assert (r3["position"], r3["behind"]) == (2, "Other Worlds")
        assert (await tap("2", "Other Worlds"))["position"] == 1      # a second tap adds nothing
        assert len(aq.jobs()) == 2

        await aq.tick()
        assert [b["title_id"] for b in engine.started] == ["1"]       # still busy
        assert (await state("2"))["phase"] == "queued"                # never 1984's progress

        engine.finish(message="ok", parts_total=25)
        await asyncio.sleep(0.05)
        await aq.tick()
        assert engine.started[-1] == {"title_id": "2", "card_id": "9", "borrow": True, "return_after": True}
        assert [j["title_id"] for j in aq.jobs()] == ["3"]
        assert json.loads(json.dumps(await state("2")))["phase"] == "borrow"
        assert (await state("1"))["phase"] == "done"                  # kept after the engine moved on
    asyncio.run(go())
    assert [t for t, _ in events(db, "audiobook_download_start")] == ["1984", "Other Worlds"]
    assert [t for t, _ in events(db, "audiobook_queued")] == ["Other Worlds", "Dune"]
    assert [t for t, _ in events(db, "audiobook_download")] == ["1984"]


def test_busy_with_a_job_we_did_not_start(engine, db):
    engine.state = {"active": True, "phase": "download", "title_id": "7", "title": "Emma"}
    r = asyncio.run(tap("2", "Other Worlds"))
    assert r["queued"] and r["behind"] == "Emma"
    assert events(db, "audiobook_download_start") == []


def test_waits_for_the_last_jobs_outcome_but_not_forever(engine):
    async def go():
        aq.enqueue({"title_id": "2", "card_id": "9", "title": "B", "borrow": True, "return_after": True})
        libby.audio_watchers["1"] = "A"
        idle = 0
        for _ in range(aq.WATCHER_GRACE_TICKS):
            idle = await aq.tick(idle)
            assert engine.started == []
        await aq.tick(idle)
        assert len(engine.started) == 1
    asyncio.run(go())


def test_refused_start_is_logged_and_the_next_goes_on(engine, db):
    async def go():
        for t in ("2", "3"):
            aq.enqueue({"title_id": t, "card_id": "9", "title": t, "borrow": True, "return_after": True})
        engine.refuse = (400, "card expired")
        await aq.tick()
        engine.refuse = None
        assert "card expired" in (await state("2"))["message"]
        await aq.tick()
        assert engine.started[0]["title_id"] == "3"
    asyncio.run(go())
    [(title, detail)] = events(db, "audiobook_download_failed")
    assert title == "2" and detail["error"] == "card expired"


def test_queued_job_that_fails_while_running_is_logged(engine, db):
    async def go():
        aq.enqueue({"title_id": "2", "card_id": "9", "title": "B", "borrow": True, "return_after": True})
        await aq.tick()
        engine.finish("error", error="no parts", message="Download failed: no parts")
        await asyncio.sleep(0.05)
    asyncio.run(go())
    assert events(db, "audiobook_download_failed")[0][1]["error"] == "no parts"


def test_engine_down_keeps_the_job_then_gives_up(engine, db):
    engine.down = True
    job = {"title_id": "2", "card_id": "9", "title": "B", "borrow": True, "return_after": True}
    aq.enqueue(job)
    asyncio.run(aq.tick())
    assert len(aq.jobs()) == 1
    old = (datetime.utcnow() - timedelta(hours=25)).isoformat()
    aq._set(db, aq.SETTING_QUEUE, json.dumps([{**job, "queued_at": old}]))
    asyncio.run(aq.tick())
    assert aq.jobs() == []
    assert "24 hours" in events(db, "audiobook_download_failed")[0][1]["error"]


def test_lost_start_reply_does_not_start_twice(engine):
    aq.enqueue({"title_id": "2", "card_id": "9", "title": "B", "borrow": True, "return_after": True})
    engine.state = {"active": True, "phase": "borrow", "title_id": "2", "title": None}
    asyncio.run(aq.tick())
    assert aq.jobs() == [] and engine.started == []


def test_cancelling_the_hold_unqueues_it(engine):
    aq.enqueue({"title_id": "2", "card_id": "9", "title": "B", "borrow": True, "return_after": True})
    asyncio.run(libby.libby_hold_action("cancel", libby.TitleCardRequest(title_id="2", card_id="9"),
                                        current_user=None))
    assert aq.jobs() == []


def test_wishlist_lets_the_queue_go_first(engine, monkeypatch):
    monkeypatch.setattr(wa, "_engine_get", lambda *a, **k: {"active": False})
    assert wa._audiobook_busy() is False
    aq.enqueue({"title_id": "2", "card_id": "9", "title": "B", "borrow": True, "return_after": True})
    assert wa._audiobook_busy() is True


def test_retapping_the_running_book_never_queues_it(engine):
    async def go():
        await tap("1", "1984")
        await tap("2", "Other Worlds")
        assert "queued" not in await tap("1", "1984")
        libby.audio_watchers.clear()                       # as after a container restart
        assert "queued" not in await tap("1", "1984")
        assert [j["title_id"] for j in aq.jobs()] == ["2"]
    asyncio.run(go())


def test_gives_up_even_when_the_engine_is_stuck_on_another_book(engine, db):
    engine.state = {"active": True, "phase": "open", "title_id": "7", "title": "Emma"}
    old = (datetime.utcnow() - timedelta(hours=25)).isoformat()
    aq._set(db, aq.SETTING_QUEUE, json.dumps([{"title_id": "2", "card_id": "9", "title": "B", "queued_at": old}]))
    asyncio.run(aq.tick())
    assert aq.jobs() == [] and len(events(db, "audiobook_download_failed")) == 1


def test_app_startup_runs_the_queue(engine, monkeypatch):
    """The real lifespan starts the loop; the other background jobs are held still."""
    import time
    from apscheduler.schedulers.background import BackgroundScheduler
    from fastapi.testclient import TestClient
    from greatreads import main

    monkeypatch.setenv("ENABLE_SCHEDULERS", "true")
    monkeypatch.setattr(BackgroundScheduler, "start", lambda self, *a, **k: None)
    monkeypatch.setattr(main, "_start_library_watcher", lambda: None)
    monkeypatch.setattr(aq, "TICK_SECONDS", 0.02)
    url = "/api/libby/audiobook/download"
    body = {"card_id": "9", "borrow": True, "return_after": True}
    with TestClient(main.app) as c:
        assert "queued" not in c.post(url, json={**body, "title_id": "1", "title": "1984"}).json()
        assert c.post(url, json={**body, "title_id": "2", "title": "B"}).json()["behind"] == "1984"
        assert c.get(f"{url}/status?title_id=2").json()["phase"] == "queued"
        engine.finish(message="ok")
        deadline = time.time() + 5
        while len(engine.started) < 2 and time.time() < deadline:
            time.sleep(0.02)
        assert engine.started[-1]["title_id"] == "2"
        assert c.get(f"{url}/status?title_id=1").json()["phase"] == "done"
