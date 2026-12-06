from fastapi.testclient import TestClient

from server import config, main, store


def test_delete_removes_the_item_and_its_frames(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "reels.db")
    monkeypatch.setattr(config, "FRAMES_ROOT", tmp_path / "frames")
    monkeypatch.setattr(config, "INGEST_SECRET", "s3cret")
    store.init_db()
    keep = store.create_reel("https://x/keep")
    gone = store.create_reel("https://x/gone")
    pending = store.create_reel("https://x/pending")
    for rid in (keep, gone):
        store.mark_ready(rid, title="t", uploader="u", duration_s=1.0, transcript=[],
                         transcript_source="none", frames_dir=str(config.FRAMES_ROOT / rid))
        (config.FRAMES_ROOT / rid).mkdir(parents=True)
        (config.FRAMES_ROOT / rid / "manifest.json").write_text("[]")
    client = TestClient(main.app)
    auth = {"X-Ingest-Secret": "s3cret"}

    assert client.delete(f"/reels/{gone}").status_code == 401
    assert client.delete(f"/reels/{pending}", headers=auth).status_code == 409
    assert client.delete(f"/reels/{gone}", headers=auth).json() == {"deleted": gone}
    assert client.delete(f"/reels/{gone}", headers=auth).status_code == 404

    assert store.get_reel(gone) is None and not (config.FRAMES_ROOT / gone).exists()
    assert store.get_reel(keep) is not None and (config.FRAMES_ROOT / keep).exists()
