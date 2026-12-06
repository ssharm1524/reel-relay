import json
import sqlite3

import pytest

from conftest import requires_ffmpeg
from server import config, ingest, main, store, x

TWEET = {
    "text": "Shipping a tiny CLI today",
    "created_at": "Wed Dec 03 10:00:00 +0000 2026",
    "author": {"name": "Ada", "screen_name": "ada_builds"},
    "likes": 10, "retweets": 2, "replies": 1, "views": 500, "bookmarks": None,
    "media": {"photos": [{"url": "https://pbs.twimg.com/media/a.jpg"}]},
    "quote": {"author": {"name": "Bob", "screen_name": "bob"}, "text": "what are you shipping?"},
}
USER = {
    "name": "Ada", "screen_name": "ada_builds", "url": "https://x.com/ada_builds",
    "description": "I build small dev tools", "location": "Berlin",
    "website": {"url": "https://ada.dev", "display_url": "ada.dev"},
    "joined": "Mon Jan 01 00:00:00 +0000 2018", "followers": 1200, "following": 80,
    "tweets": 3400, "media_count": 210, "verification": {"verified": False},
    "avatar_url": "https://pbs.twimg.com/profile_images/1/a_normal.jpg",
}


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "reels.db")
    monkeypatch.setattr(config, "FRAMES_ROOT", tmp_path / "frames")
    store.init_db()
    return tmp_path


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://x.com/ada_builds/status/1864000000000000001?s=46", ("post", "1864000000000000001")),
        ("https://twitter.com/ada_builds/status/42/photo/1", ("post", "42")),
        ("https://mobile.x.com/i/web/status/42", ("post", "42")),
        ("https://fxtwitter.com/ada_builds/status/42", ("post", "42")),
        ("https://x.com/ada_builds", ("account", "ada_builds")),
        ("https://www.twitter.com/ada_builds/?lang=en", ("account", "ada_builds")),
        ("https://x.com/home", None),
        ("https://x.com/search?q=cli", None),
        ("https://x.com/ada_builds/likes", None),
        ("https://www.instagram.com/reel/ABC/", None),
        ("https://www.tiktok.com/@ada/video/1", None),
    ],
)
def test_parse_url(url, expected):
    assert x.parse_url(url) == expected


def test_post_and_account_content():
    post = x.post_content(TWEET)
    assert post["author"] == {"name": "Ada", "handle": "ada_builds", "url": "https://x.com/ada_builds"}
    assert post["images"] == ["https://pbs.twimg.com/media/a.jpg"] and post["videos"] == []
    assert post["quote"]["text"] == "what are you shipping?"
    acct = x.account_content(USER)
    assert acct["bio"] == "I build small dev tools" and acct["website"] == "https://ada.dev"
    assert acct["images"] == ["https://pbs.twimg.com/profile_images/1/a_400x400.jpg"]


def test_x_post_without_video_is_saved_with_text_and_images(tmp_db, monkeypatch):
    monkeypatch.setattr(x, "fetch_post", lambda sid: x.post_content(TWEET))
    saved = []
    monkeypatch.setattr(ingest, "save_images", lambda urls, d: saved.append(urls) or [{"file": "image_00.jpg", "t": 0}])
    reel_id = store.create_reel("https://x.com/ada_builds/status/42")

    ingest.run_pipeline(reel_id, "https://x.com/ada_builds/status/42")

    reel = store.get_reel(reel_id)
    assert reel["status"] == "ready" and reel["kind"] == "post"
    assert reel["title"] == "X post by @ada_builds" and reel["uploader"] == "Ada (@ada_builds)"
    assert reel["content"]["text"] == "Shipping a tiny CLI today"
    assert saved == [["https://pbs.twimg.com/media/a.jpg"]]
    text = main._content_text(reel)
    assert "Shipping a tiny CLI today" in text and "Quoting @bob" in text and "10 likes" in text
    assert "Transcript source" not in main._reel_header(reel)


def test_x_post_with_video_goes_through_the_video_pipeline(tmp_db, monkeypatch):
    tweet = {**TWEET, "media": {"videos": [{"url": "https://video.twimg.com/v.mp4"}]}}
    monkeypatch.setattr(x, "fetch_post", lambda sid: x.post_content(tweet))
    monkeypatch.setattr(ingest, "download_media", lambda url, out: out)
    monkeypatch.setattr(ingest, "ffprobe_duration", lambda v: 12.0)
    calls = {}
    monkeypatch.setattr(ingest, "_process_video", lambda *a, **k: calls.update(k))
    reel_id = store.create_reel("https://x.com/ada_builds/status/42")

    ingest.run_pipeline(reel_id, "https://x.com/ada_builds/status/42")

    assert calls["kind"] == "post" and calls["duration"] == 12.0
    assert calls["content"]["has_video"] is True


def test_x_account_snapshot(tmp_db, monkeypatch):
    monkeypatch.setattr(x, "fetch_account", lambda h: x.account_content(USER))
    monkeypatch.setattr(ingest, "save_images", lambda urls, d: [])
    reel_id = store.create_reel("https://x.com/ada_builds")

    ingest.run_pipeline(reel_id, "https://x.com/ada_builds")

    reel = store.get_reel(reel_id)
    assert reel["kind"] == "account" and reel["title"] == "X account @ada_builds"
    text = main._content_text(reel)
    assert "Bio: I build small dev tools" in text and "1200 followers" in text


def test_x_failure_marks_the_item_failed(tmp_db, monkeypatch):
    def boom(handle):
        raise RuntimeError("X says this does not exist, or it is private")

    monkeypatch.setattr(x, "fetch_account", boom)
    reel_id = store.create_reel("https://x.com/nobody_here")
    ingest.run_pipeline(reel_id, "https://x.com/nobody_here")
    reel = store.get_reel(reel_id)
    assert reel["status"] == "failed" and "private" in reel["error"]


def test_search_finds_items_by_creator_and_words(tmp_db, monkeypatch):
    monkeypatch.setattr(x, "fetch_account", lambda h: x.account_content(USER))
    monkeypatch.setattr(ingest, "save_images", lambda urls, d: [])
    acct = store.create_reel("https://x.com/ada_builds")
    ingest.run_pipeline(acct, "https://x.com/ada_builds")
    video = store.create_reel("https://www.instagram.com/reel/A/")
    store.mark_ready(
        video, title="Video by someone", uploader="Someone", duration_s=5.0,
        transcript=[{"start": 0.0, "end": 1.0, "text": "how I price design work"}],
        transcript_source="captions", frames_dir="/f",
    )

    assert [r["id"] for r in store.search("ada")] == [acct]
    assert [r["id"] for r in store.search("dev tools")] == [acct]
    assert [r["id"] for r in store.search("PRICE design")] == [video]
    assert store.search("price tools") == []
    assert store.search("   ") == []


def test_init_db_adds_new_columns_to_an_old_database(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "reels.db")
    old = sqlite3.connect(tmp_path / "reels.db")
    old.executescript(
        "CREATE TABLE reels (id TEXT PRIMARY KEY, url TEXT NOT NULL, title TEXT, uploader TEXT, "
        "duration_s REAL, created_at TEXT NOT NULL, transcript_json TEXT, transcript_source TEXT, "
        "frames_dir TEXT, status TEXT NOT NULL DEFAULT 'pending', error TEXT);"
        "INSERT INTO reels (id, url, created_at, status, transcript_json) "
        "VALUES ('old1', 'https://i/r', '2026-01-01', 'ready', '[]');"
    )
    old.commit()
    old.close()

    store.init_db()
    store.init_db()  # second start must not try to add the columns again

    reel = store.get_reel("old1")
    assert reel["kind"] == "video" and reel["content"] is None
    assert [r["id"] for r in store.reels_missing_transcript()] == ["old1"]


def test_posts_are_not_queued_for_retranscription(tmp_db):
    post = store.create_reel("https://x.com/a/status/1")
    store.mark_ready(
        post, title="t", uploader="u", duration_s=0.0, transcript=[], transcript_source="none",
        frames_dir="/f", kind="post", content={"type": "post"},
    )
    assert store.reels_missing_transcript() == []


@requires_ffmpeg
def test_save_images_writes_jpegs_and_a_manifest(tmp_path, monkeypatch, synth_clip):
    import subprocess

    png = tmp_path / "src.png"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=1200x800",
                    "-frames:v", "1", str(png)], check=True)

    def fake_download(url, out):
        if "bad" in url:
            raise RuntimeError("404")
        out.write_bytes(png.read_bytes())
        return out

    monkeypatch.setattr(ingest, "download_media", fake_download)
    manifest = ingest.save_images(["https://a/1.png", "https://a/bad.png", "https://a/2.png"], tmp_path / "out")

    assert manifest == [{"file": "image_00.jpg", "t": 0}, {"file": "image_02.jpg", "t": 2}]
    assert json.loads((tmp_path / "out" / "manifest.json").read_text()) == manifest
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=width,codec_name", "-of", "csv=p=0",
         str(tmp_path / "out" / "image_00.jpg")], capture_output=True, text=True, check=True)
    assert probe.stdout.strip() == f"mjpeg,{config.FRAME_WIDTH}"
    assert not list((tmp_path / "out").glob("raw_*"))
