"""SQLite persistence for reels."""
import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS reels (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    title TEXT,
    uploader TEXT,
    duration_s REAL,
    created_at TEXT NOT NULL,
    transcript_json TEXT,
    transcript_source TEXT,
    frames_dir TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    kind TEXT NOT NULL DEFAULT 'video',
    content_json TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_reels_created_at ON reels(created_at DESC);
"""


def _connect() -> sqlite3.Connection:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


# columns added after the first release; databases created before them get them on start
_ADDED_COLUMNS = {
    "kind": "TEXT NOT NULL DEFAULT 'video'",
    "content_json": "TEXT",
    "note": "TEXT",
}


def init_db() -> None:
    with closing(_connect()) as conn, conn:
        conn.executescript(SCHEMA)
        have = {row["name"] for row in conn.execute("PRAGMA table_info(reels)")}
        for name, decl in _ADDED_COLUMNS.items():
            if name not in have:
                conn.execute(f"ALTER TABLE reels ADD COLUMN {name} {decl}")


def _row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    raw = d.pop("transcript_json", None)
    try:
        d["transcript"] = json.loads(raw) if raw else []
    except json.JSONDecodeError:
        d["transcript"] = []
    raw = d.pop("content_json", None)
    try:
        d["content"] = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        d["content"] = None
    d.setdefault("kind", "video")
    return d


def create_reel(url: str, note: str | None = None) -> str:
    reel_id = uuid.uuid4().hex[:12]
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with closing(_connect()) as conn, conn:
        conn.execute(
            "INSERT INTO reels (id, url, created_at, status, note) VALUES (?, ?, ?, 'pending', ?)",
            (reel_id, url, now, (note or "").strip() or None),
        )
    return reel_id


def create_thought(text: str) -> str:
    """Save a thought typed on the phone: no link, ready at once, the text kept as its note."""
    text = text.strip()
    thought_id = uuid.uuid4().hex[:12]
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    first_line = text.splitlines()[0]
    title = first_line if len(first_line) <= 80 else first_line[:77] + "..."
    with closing(_connect()) as conn, conn:
        conn.execute(
            "INSERT INTO reels (id, url, created_at, status, kind, title, note) "
            "VALUES (?, '', ?, 'ready', 'thought', ?, ?)",
            (thought_id, now, title, text),
        )
    return thought_id


def add_note(reel_id: str, text: str) -> str | None:
    """Append a line to the item's note; returns the whole note, or None if no such item."""
    text = text.strip()
    with closing(_connect()) as conn, conn:
        row = conn.execute("SELECT note FROM reels WHERE id=?", (reel_id,)).fetchone()
        if row is None:
            return None
        note = "\n".join(n for n in (row["note"], text) if n) or None
        conn.execute("UPDATE reels SET note=? WHERE id=?", (note, reel_id))
    return note or ""


def mark_ready(
    reel_id: str,
    *,
    title: str,
    uploader: str,
    duration_s: float,
    transcript: list[dict],
    transcript_source: str,
    frames_dir: str,
    warning: str | None = None,
    kind: str = "video",
    content: dict | None = None,
) -> None:
    with closing(_connect()) as conn, conn:
        conn.execute(
            """UPDATE reels SET title=?, uploader=?, duration_s=?, transcript_json=?,
               transcript_source=?, frames_dir=?, status='ready', error=?, kind=?,
               content_json=? WHERE id=?""",
            (
                title,
                uploader,
                duration_s,
                json.dumps(transcript, ensure_ascii=False),
                transcript_source,
                frames_dir,
                warning,
                kind,
                json.dumps(content, ensure_ascii=False) if content is not None else None,
                reel_id,
            ),
        )


def reels_missing_transcript() -> list[dict]:
    """Ready reels whose transcript is empty, oldest first."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM reels WHERE status='ready' AND kind='video' "
            "AND (transcript_json IS NULL OR transcript_json IN ('', '[]')) "
            "ORDER BY created_at, rowid"
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def set_transcript(reel_id: str, transcript: list[dict], transcript_source: str) -> None:
    """Replace only the transcript; frames, title and status stay as they are."""
    with closing(_connect()) as conn, conn:
        conn.execute(
            "UPDATE reels SET transcript_json=?, transcript_source=?, error=NULL WHERE id=?",
            (json.dumps(transcript, ensure_ascii=False), transcript_source, reel_id),
        )


def fail_stale_pending() -> int:
    """Mark orphaned 'pending' rows failed (pipeline runs in-process, so any row
    still pending at startup was killed mid-flight and will never finish)."""
    with closing(_connect()) as conn, conn:
        cur = conn.execute(
            "UPDATE reels SET status='failed', "
            "error='processing was interrupted by a server restart; share the reel again' "
            "WHERE status='pending'"
        )
    return cur.rowcount


def mark_failed(reel_id: str, error: str) -> None:
    with closing(_connect()) as conn, conn:
        conn.execute(
            "UPDATE reels SET status='failed', error=? WHERE id=?",
            (error[:2000], reel_id),
        )


def get_reel(reel_id: str) -> dict | None:
    with closing(_connect()) as conn:
        row = conn.execute("SELECT * FROM reels WHERE id=?", (reel_id,)).fetchone()
    return _row_to_dict(row) if row else None


def latest_reel() -> dict | None:
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM reels WHERE kind != 'thought' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
    return _row_to_dict(row) if row else None


def latest_ready_reel() -> dict | None:
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM reels WHERE status='ready' AND kind != 'thought' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
    return _row_to_dict(row) if row else None


def list_reels(limit: int = 10, kind: str | None = None) -> list[dict]:
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM reels WHERE ? IS NULL OR kind = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (kind, kind, limit),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def search(query: str, limit: int = 10) -> list[dict]:
    """Ready items whose title, author, link, transcript, saved text or note contain every word."""
    words = [w for w in query.lower().split() if w]
    if not words:
        return []
    haystack = (
        "lower(coalesce(title,'') || ' ' || coalesce(uploader,'') || ' ' || url || ' ' "
        "|| coalesce(transcript_json,'') || ' ' || coalesce(content_json,'') || ' ' "
        "|| coalesce(note,''))"
    )
    where = " AND ".join(f"instr({haystack}, ?) > 0" for _ in words)
    with closing(_connect()) as conn:
        rows = conn.execute(
            f"SELECT * FROM reels WHERE status='ready' AND {where} "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (*words, limit),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def delete_reel(reel_id: str) -> bool:
    with closing(_connect()) as conn, conn:
        cur = conn.execute("DELETE FROM reels WHERE id=?", (reel_id,))
    return cur.rowcount > 0
