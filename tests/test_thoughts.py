from fastapi.testclient import TestClient

from server import config, main, store


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "reels.db")
    monkeypatch.setattr(config, "FRAMES_ROOT", tmp_path / "frames")
    monkeypatch.setattr(config, "INGEST_SECRET", "s3cret")
    monkeypatch.setattr(main, "enqueue", lambda *a, **k: None)
    store.init_db()
    return TestClient(main.app), {"X-Ingest-Secret": "s3cret"}


def _text(blocks):
    return "\n".join(b.text for b in blocks)


def test_a_thought_is_saved_ready_and_claude_can_read_and_find_it(tmp_path, monkeypatch):
    client, auth = _setup(tmp_path, monkeypatch)
    assert client.post("/thoughts", json={"text": "x"}).status_code == 401
    assert client.post("/thoughts", headers=auth, json={"text": "  "}).status_code == 400
    tid = client.post("/thoughts", headers=auth,
                      json={"text": "Gym pricing: charge per class\nnot monthly"}).json()["id"]

    thought = store.get_reel(tid)
    assert (thought["kind"], thought["status"], thought["title"]) == (
        "thought", "ready", "Gym pricing: charge per class")
    shown = _text(main.get_reel.fn(tid))
    assert "Kind: thought" in shown and "charge per class\nnot monthly" in shown
    assert _text(main.get_reel_frames.fn(tid)) == f"Item {tid} has no frames."
    assert [r["id"] for r in store.search("monthly gym")] == [tid]
    assert [r["id"] for r in main.list_recent_reels.fn(kind="thought")] == [tid]
    assert main.list_recent_reels.fn(kind="thought")[0]["preview"].startswith("Gym pricing")


def test_the_latest_share_ignores_thoughts(tmp_path, monkeypatch):
    client, auth = _setup(tmp_path, monkeypatch)
    rid = store.create_reel("https://x/reel")
    store.mark_ready(rid, title="t", uploader="u", duration_s=1.0, transcript=[],
                     transcript_source="none", frames_dir=str(config.FRAMES_ROOT / rid))
    store.create_thought("an idea typed after the reel")

    assert store.latest_reel()["id"] == rid and store.latest_ready_reel()["id"] == rid
    r = client.post("/reels/latest/note", headers=auth, json={"note": "for the reel"})
    assert r.json()["id"] == rid
    assert [r["kind"] for r in main.list_recent_reels.fn()] == ["thought", "video"]


def test_telegram_text_without_a_link_is_saved_as_a_thought(tmp_path, monkeypatch):
    client, _ = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "TELEGRAM_WEBHOOK_SECRET", "tg")
    monkeypatch.setattr(config, "TELEGRAM_ALLOWED_USER_ID", "")
    sent = []
    monkeypatch.setattr(main.telegram, "send_message", lambda chat, text: sent.append(text))
    hdr = {"X-Telegram-Bot-Api-Secret-Token": "tg"}

    client.post("/telegram/webhook", headers=hdr,
                json={"message": {"chat": {"id": 1}, "from": {"id": 2}, "text": "film the bar at 11pm"}})
    client.post("/telegram/webhook", headers=hdr,
                json={"message": {"chat": {"id": 1}, "from": {"id": 2}, "text": "/start"}})

    thoughts = main.list_recent_reels.fn(kind="thought")
    assert [t["note"] for t in thoughts] == ["film the bar at 11pm"]
    assert sent[0] == "Saved your thought." and sent[1].startswith("Share or forward")
