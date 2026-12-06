from pathlib import Path

import pytest

from server import config, ingest, store


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "reels.db")
    store.init_db()
    return tmp_path


def _ready(url, transcript, error=None):
    reel_id = store.create_reel(url)
    store.mark_ready(
        reel_id, title="t", uploader="u", duration_s=10.0, transcript=transcript,
        transcript_source="none" if not transcript else "captions",
        frames_dir="/data/frames/" + reel_id, warning=error,
    )
    return reel_id


def test_reels_missing_transcript_selects_only_empty_ready_reels(tmp_db):
    empty = _ready("https://x/1", [], "no captions found")
    _ready("https://x/2", [{"start": 0.0, "end": 1.0, "text": "hi"}])
    pending = store.create_reel("https://x/3")
    failed = store.create_reel("https://x/4")
    store.mark_failed(failed, "boom")
    assert [r["id"] for r in store.reels_missing_transcript()] == [empty]
    assert store.get_reel(pending)["status"] == "pending"


def test_retranscribe_replaces_only_the_transcript(tmp_db, monkeypatch):
    reel_id = _ready("https://x/1", [], "no captions found and GROQ_API_KEY is not set")
    segs = [{"start": 0.0, "end": 2.0, "text": "hello"}]
    monkeypatch.setattr(ingest, "download_video", lambda url, wd: (Path(wd) / "video.mp4", {}))
    monkeypatch.setattr(ingest, "_build_transcript", lambda v, wd: (segs, "cloudflare/x", None))

    ok, detail = ingest.retranscribe(reel_id, "https://x/1")

    reel = store.get_reel(reel_id)
    assert ok and "1 segments" in detail
    assert reel["transcript"] == segs
    assert reel["transcript_source"] == "cloudflare/x"
    assert reel["error"] is None
    assert (reel["status"], reel["title"], reel["frames_dir"]) == ("ready", "t", "/data/frames/" + reel_id)
    assert store.reels_missing_transcript() == []


@pytest.mark.parametrize("download_fails", [True, False])
def test_retranscribe_failure_leaves_the_reel_unchanged(tmp_db, monkeypatch, download_fails):
    reel_id = _ready("https://x/1", [], "old warning")
    before = store.get_reel(reel_id)

    def download(url, wd):
        if download_fails:
            raise RuntimeError("instagram said no")
        return Path(wd) / "video.mp4", {}

    monkeypatch.setattr(ingest, "download_video", download)
    monkeypatch.setattr(ingest, "_build_transcript", lambda v, wd: ([], "none", "transcription failed: 500"))

    ok, detail = ingest.retranscribe(reel_id, "https://x/1")

    assert not ok
    assert ("instagram said no" if download_fails else "transcription failed: 500") in detail
    if not download_fails:
        assert "format=None acodec=None" in detail
    assert store.get_reel(reel_id) == before


def test_retranscribe_endpoint_queues_missing_reels(tmp_db, monkeypatch):
    from fastapi.testclient import TestClient

    from server import main

    monkeypatch.setattr(config, "INGEST_SECRET", "s3cret")
    first = _ready("https://x/1", [])
    second = _ready("https://x/2", [])
    _ready("https://x/3", [{"start": 0.0, "end": 1.0, "text": "hi"}])
    queued = []
    monkeypatch.setattr(main, "enqueue", lambda fn, *args: queued.append((fn, args)))
    client = TestClient(main.app)

    assert client.post("/retranscribe").status_code == 401
    dry = client.post("/retranscribe?dry_run=true", headers={"X-Ingest-Secret": "s3cret"}).json()
    assert dry == {"queued": 0, "ids": [first, second]} and queued == []

    one = client.post("/retranscribe?limit=1", headers={"X-Ingest-Secret": "s3cret"}).json()
    assert one == {"queued": 1, "ids": [first]}
    assert queued == [(main.run_retranscribe, (first, "https://x/1"))]


def test_download_video_retries_with_an_audio_format_when_the_file_is_silent(tmp_path, monkeypatch):
    info = {
        "format_id": "bytevc1_720p",
        "acodec": "aac",
        "formats": [
            {"format_id": "h264_540p", "acodec": "aac", "vcodec": "h264", "height": 540},
            {"format_id": "h264_720p", "acodec": "aac", "vcodec": "h264", "height": 720},
            {"format_id": "h264_1080p", "acodec": "aac", "vcodec": "h264", "height": 1080},
            {"format_id": "audio", "acodec": "aac", "vcodec": "none", "height": None},
        ],
    }
    calls = []

    def fake_download(url, wd, fmt=ingest.FORMAT):
        calls.append(fmt)
        p = Path(wd) / ("silent.mp4" if fmt == ingest.FORMAT else "sound.mp4")
        p.write_bytes(b"x")
        return p, {**info, "format_id": fmt}

    monkeypatch.setattr(ingest, "_download_video", fake_download)
    monkeypatch.setattr(ingest, "has_audio", lambda p: p.name == "sound.mp4")

    path, got = ingest.download_video("https://www.tiktok.com/t/x/", tmp_path)

    assert calls == [ingest.FORMAT, "h264_720p"]
    assert path.name == "sound.mp4" and got["format_id"] == "h264_720p"


def test_download_video_keeps_a_silent_file_when_no_audio_format_exists(tmp_path, monkeypatch):
    info = {"format_id": "dash-1v", "acodec": "none",
            "formats": [{"format_id": "dash-1v", "acodec": "none", "vcodec": "h264", "height": 720}]}
    calls = []

    def fake_download(url, wd, fmt=ingest.FORMAT):
        calls.append(fmt)
        p = Path(wd) / "silent.mp4"
        p.write_bytes(b"x")
        return p, info

    monkeypatch.setattr(ingest, "_download_video", fake_download)
    monkeypatch.setattr(ingest, "has_audio", lambda p: False)

    path, _ = ingest.download_video("https://www.instagram.com/reel/x/", tmp_path)
    assert calls == [ingest.FORMAT] and path.name == "silent.mp4"
