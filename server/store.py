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
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_reels_created_at ON reels(created_at DESC);
"""


def _connect() -> sqlite3.Connection:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    with closing(_connect()) as conn, conn:
        conn.executescript(SCHEMA)


def _row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    raw = d.pop("transcript_json", None)
    try:
        d["transcript"] = json.loads(raw) if raw else []
    except json.JSONDecodeError:
        d["transcript"] = []
    return d


def create_reel(url: str) -> str:
    reel_id = uuid.uuid4().hex[:12]
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with closing(_connect()) as conn, conn:
        conn.execute(
            "INSERT INTO reels (id, url, created_at, status) VALUES (?, ?, ?, 'pending')",
            (reel_id, url, now),
        )
    return reel_id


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
) -> None:
    with closing(_connect()) as conn, conn:
        conn.execute(
            """UPDATE reels SET title=?, uploader=?, duration_s=?, transcript_json=?,
               transcript_source=?, frames_dir=?, status='ready', error=? WHERE id=?""",
            (
                title,
                uploader,
                duration_s,
                json.dumps(transcript, ensure_ascii=False),
                transcript_source,
                frames_dir,
                warning,
                reel_id,
            ),
        )


def reels_missing_transcript() -> list[dict]:
    """Ready reels whose transcript is empty, oldest first."""
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM reels WHERE status='ready' "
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
            "SELECT * FROM reels ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
    return _row_to_dict(row) if row else None


def latest_ready_reel() -> dict | None:
    with closing(_connect()) as conn:
        row = conn.execute(
            "SELECT * FROM reels WHERE status='ready' ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
    return _row_to_dict(row) if row else None


def list_reels(limit: int = 10) -> list[dict]:
    with closing(_connect()) as conn:
        rows = conn.execute(
            "SELECT * FROM reels ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)
        ).fetchall()
    return [_row_to_dict(r) for r in rows]
