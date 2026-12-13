"""Background-music auto-registration (#418)."""
import os
import time

from greatreads import ereader_api as ea


def test_short_title_drops_leading_emoji():
    assert ea._ambient_short_title("👑 Kirby Medieval Melodies ｜ Medieval Music") == "Kirby Medieval Melodies"
    assert ea._ambient_short_title("🏯Mega Man X3 & X4 Japanese Rock 🏯 Shogun") == "Mega Man X3 & X4 Japanese Rock"


def _touch(path, size, age=3600):
    with open(path, "wb") as f:
        f.write(b"\0" * size)
    t = time.time() - age
    os.utime(path, (t, t))


def test_scan_registers_long_settled_audio_once(tmp_path, monkeypatch):
    monkeypatch.setattr(ea, "AMBIENT_TRACKS_FILE", str(tmp_path / "tracks.json"))
    ea._save_ambient({})
    d = tmp_path / "youtube" / "music"
    d.mkdir(parents=True)
    _touch(d / "👑 Kirby Medieval Melodies ｜ Medieval.mp3", 2000)
    _touch(d / "Short Song.mp3", 10)                      # too small
    _touch(d / "Fresh Mix.mp3", 2000, age=5)              # still downloading
    _touch(d / "Partial.temp.mp3", 2000)                  # yt-dlp temp
    _touch(d / "cover.webp", 2000)                        # not audio

    res = ea.ambient_scan(str(tmp_path / "youtube"), min_bytes=1000)
    assert res["created"] == 1 and res["names"] == ["Kirby Medieval Melodies"]
    assert ea.ambient_scan(str(tmp_path / "youtube"), min_bytes=1000)["created"] == 0

    tracks = ea.ambient_tracks()["tracks"]
    assert [t["name"] for t in tracks] == ["Kirby Medieval Melodies"]


def test_tracks_listed_alphabetically(tmp_path, monkeypatch):
    monkeypatch.setattr(ea, "AMBIENT_TRACKS_FILE", str(tmp_path / "tracks.json"))
    ea._save_ambient({"a": {"name": "zelda", "path": "/x"}, "b": {"name": "Age of Wonder", "path": "/y"}})
    assert [t["name"] for t in ea.ambient_tracks()["tracks"]] == ["Age of Wonder", "zelda"]
