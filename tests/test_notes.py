from fastapi.testclient import TestClient

from server import config, main, store, telegram


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "reels.db")
    monkeypatch.setattr(config, "FRAMES_ROOT", tmp_path / "frames")
    monkeypatch.setattr(config, "INGEST_SECRET", "s3cret")
    monkeypatch.setattr(main, "enqueue", lambda *a, **k: None)
    store.init_db()
    return TestClient(main.app), {"X-Ingest-Secret": "s3cret"}


def test_a_note_sent_with_the_link_is_kept(tmp_path, monkeypatch):
    client, auth = _setup(tmp_path, monkeypatch)
    rid = client.post("/ingest", headers=auth,
                      json={"url": "https://x/a", "note": "  copy this hook  "}).json()["id"]
    assert store.get_reel(rid)["note"] == "copy this hook"

    blank = client.post("/ingest", headers=auth, json={"url": "https://x/b", "note": " "}).json()["id"]
    assert store.get_reel(blank)["note"] is None


def test_notes_added_later_stack_and_blanks_change_nothing(tmp_path, monkeypatch):
    client, auth = _setup(tmp_path, monkeypatch)
    older = store.create_reel("https://x/old")
    newest = store.create_reel("https://x/new")

    assert client.post(f"/reels/{newest}/note", json={"note": "x"}).status_code == 401
    assert client.post(f"/reels/{newest}/note", headers=auth, json={"note": ""}).json() == {
        "id": newest, "note": ""}
    client.post(f"/reels/{newest}/note", headers=auth, json={"note": "useful for onboarding"})
    r = client.post("/reels/latest/note", headers=auth, json={"note": "make a version of it"})
    assert r.json() == {"id": newest, "note": "useful for onboarding\nmake a version of it"}
    assert store.get_reel(older)["note"] is None
    assert client.post("/reels/nope/note", headers=auth, json={"note": "x"}).status_code == 404


def test_claude_sees_the_note_and_search_finds_it(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    rid = store.create_reel("https://x/a", note="pricing idea for the gym")
    store.mark_ready(rid, title="t", uploader="u", duration_s=1.0, transcript=[],
                     transcript_source="none", frames_dir=str(config.FRAMES_ROOT / rid))

    header = main._reel_header(store.get_reel(rid))
    assert header.splitlines()[0] == "Note from the user: pricing idea for the gym"
    assert "Duration: 1.0s\nShared at:" in header
    assert [r["id"] for r in store.search("GYM pricing")] == [rid]
    assert main._summary(store.get_reel(rid))["note"] == "pricing idea for the gym"


def test_telegram_text_around_the_link_becomes_the_note():
    update = {"message": {"text": "https://www.instagram.com/reel/abc/ try this for NightX"}}
    urls = telegram.extract_urls(update)
    assert telegram.text_without_urls(update, urls) == "try this for NightX"
    bare = {"message": {"text": "https://www.instagram.com/reel/abc/"}}
    assert telegram.text_without_urls(bare, telegram.extract_urls(bare)) == ""
