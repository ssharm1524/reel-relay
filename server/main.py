"""FastAPI app (ingest + debug endpoints) with the FastMCP server mounted under a token path."""
import base64
import hashlib
import hmac
import json
import logging
import secrets as pysecrets
import shutil
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse
from fastmcp import FastMCP
from mcp.types import ImageContent, TextContent
from pydantic import BaseModel

from . import config, store, telegram
from .frames import evenly_sample, load_manifest
from .ingest import (
    enqueue,
    run_pipeline,
    run_pipeline_media,
    run_retranscribe,
    start_workers,
)
from .transcribe import format_transcript

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("reel-relay")

# ---------------------------------------------------------------------------
# MCP server + tools
# ---------------------------------------------------------------------------

mcp = FastMCP(
    name="reel-relay",
    instructions=(
        "Links the user shared from their phone: Instagram reels, TikToks and other short "
        "videos (stored as a timestamped transcript plus video frames, so you can 'watch' "
        "them), X posts (text, images, and the video if any) and X accounts (a profile "
        "snapshot). When the user says 'the reel/post I just shared', call get_reel with no "
        "reel_id - that returns the most recent one. When the user asks about a creator, "
        "account or topic they saved before, call search_saved first. Use list_recent_reels "
        "to browse, and get_reel_frames to zoom into a time window of a video. An item may "
        "carry a note the user wrote when sharing it (why they saved it, or what they want "
        "to do with it): treat the note as their intent. Items of kind 'thought' are ideas "
        "the user typed with no link; list them with list_recent_reels(kind='thought') and "
        "find them with search_saved."
    ),
)


def _reel_or_message(reel_id: str | None) -> tuple[dict | None, str | None]:
    """Resolve a reel (latest ready one when reel_id is None) or an explanation."""
    if reel_id:
        reel = store.get_reel(reel_id)
        if reel is None:
            return None, f"No reel with id '{reel_id}'. Use list_recent_reels to see valid ids."
        if reel["status"] == "pending":
            return None, (
                f"Reel {reel_id} is still processing (shared {reel['created_at']}). "
                "It usually takes ~15-60s after sharing; try again shortly."
            )
        if reel["status"] == "failed":
            return None, f"Reel {reel_id} failed to process: {reel.get('error') or 'unknown error'}"
        return reel, None

    newest = store.latest_reel()
    if newest is None:
        return None, "No reels have been shared yet."
    if newest["status"] == "ready":
        return newest, None
    ready = store.latest_ready_reel()
    if newest["status"] == "pending":
        msg = (
            f"The most recently shared reel (id {newest['id']}, shared {newest['created_at']}) "
            "is still processing - try again in ~30s."
        )
    else:
        msg = (
            f"The most recently shared reel (id {newest['id']}) failed: "
            f"{newest.get('error') or 'unknown error'}."
        )
    if ready is not None:
        msg += (
            f" The most recent *ready* reel is '{ready.get('title') or ready['url']}' "
            f"(id {ready['id']}) - pass that id explicitly if you want it."
        )
    return None, msg


def _is_video(reel: dict) -> bool:
    return reel.get("kind", "video") == "video" or bool((reel.get("content") or {}).get("has_video"))


def _reel_header(reel: dict) -> str:
    if reel.get("kind") == "thought":
        return f"Kind: thought\nSaved at: {reel['created_at']} (id {reel['id']})\n\n{reel.get('note') or ''}"
    lines = [f"Note from the user: {reel['note']}"] if reel.get("note") else []
    lines += [
        f"Kind: {reel.get('kind') or 'video'}",
        f"Title: {reel.get('title') or '(untitled)'}",
        f"Uploader: {reel.get('uploader') or '(unknown)'}",
        f"URL: {reel['url']}",
        f"Shared at: {reel['created_at']} (id {reel['id']})",
    ]
    if _is_video(reel):
        lines.insert(len(lines) - 1, f"Duration: {reel.get('duration_s') or '?'}s")
        lines.append(f"Transcript source: {reel.get('transcript_source') or 'none'}")
    if reel.get("error"):
        lines.append(f"Warning: {reel['error']}")
    return "\n".join(lines)


def _content_text(reel: dict) -> str:
    """The saved text of a post or account, as readable lines."""
    c = reel.get("content") or {}
    if c.get("type") == "account":
        lines = [f"{c.get('name')} (@{c.get('handle')}) on {c.get('platform')} - {c.get('url')}"]
        if c.get("bio"):
            lines.append(f"Bio: {c['bio']}")
        for label, key in (("Location", "location"), ("Website", "website"), ("Joined", "joined")):
            if c.get(key):
                lines.append(f"{label}: {c[key]}")
        counts = ", ".join(
            f"{c[k]} {k.replace('_', ' ')}" for k in ("followers", "following", "posts", "media_count")
            if c.get(k) is not None
        )
        if counts:
            lines.append(f"Counts: {counts}")
        if c.get("verified"):
            lines.append("Verified: yes")
        return "\n".join(lines)
    if c.get("type") == "post":
        a = c.get("author") or {}
        lines = [f"Post by {a.get('name')} (@{a.get('handle')}) at {c.get('created_at')}", "", c.get("text") or ""]
        if c.get("quote"):
            q = c["quote"]
            lines += ["", f"Quoting @{(q.get('author') or {}).get('handle')}: {q.get('text')}"]
        stats = ", ".join(f"{v} {k}" for k, v in (c.get("stats") or {}).items() if v is not None)
        if stats:
            lines += ["", f"Stats: {stats}"]
        return "\n".join(lines)
    return ""


def _frame_blocks(reel: dict, entries: list[dict]) -> tuple[str, list]:
    """Base64 the given manifest entries; returns (summary line, interleaved blocks).

    Each image is immediately preceded by its own timestamp label - one aggregate
    timestamp list would force the model to count ordinally across many unlabeled
    images, which reliably misattributes times.
    """
    frames_dir = Path(reel["frames_dir"])
    loaded: list[tuple[float, ImageContent]] = []
    for entry in entries:
        path = frames_dir / entry["file"]
        try:
            data = base64.b64encode(path.read_bytes()).decode()
        except OSError:
            continue
        loaded.append((entry["t"], ImageContent(type="image", data=data, mimeType="image/jpeg")))
    if not loaded:
        return "No frames available.", []
    blocks: list = []
    video = _is_video(reel)
    for n, (t, image) in enumerate(loaded, start=1):
        label = f"[frame {n}/{len(loaded)} - t={t:g}s]" if video else f"[image {n}/{len(loaded)}]"
        blocks.append(TextContent(type="text", text=label))
        blocks.append(image)
    if video:
        summary = (
            f"{len(loaded)} frames follow in chronological order, each preceded by a "
            f"label with its timestamp in seconds."
        )
    else:
        summary = f"{len(loaded)} image(s) attached to this {reel.get('kind')} follow."
    return summary, blocks


def _summary(r: dict) -> dict:
    preview = (
        " ".join(seg["text"] for seg in r.get("transcript") or [])
        or _content_text(r)
        or (r.get("note") or "" if r.get("kind") == "thought" else "")
    )
    preview = " ".join(preview.split())
    return {
        "id": r["id"],
        "kind": r.get("kind") or "video",
        "title": r.get("title"),
        "uploader": r.get("uploader"),
        "url": r["url"],
        "created_at": r["created_at"],
        "status": r["status"],
        "note": r.get("note"),
        "duration_s": r.get("duration_s"),
        "preview": (preview[:200] + "...") if len(preview) > 200 else preview,
        "error": r.get("error"),
    }


@mcp.tool
def list_recent_reels(limit: int = 10, kind: str | None = None) -> list[dict]:
    """List the reels, posts, accounts and thoughts the user recently sent, newest first.

    kind narrows the list: 'video', 'post', 'account' or 'thought' (ideas typed with
    no link).

    Returns id, title, uploader, url, created_at, status, the user's note, duration_s and the first
    ~200 characters of the transcript. Use get_reel(reel_id) to actually watch one.
    If the user just says "the reel I sent", skip this and call get_reel directly.
    """
    limit = max(1, min(int(limit), 50))
    return [_summary(r) for r in store.list_reels(limit=limit, kind=kind or None)]


@mcp.tool
def search_saved(query: str, limit: int = 10) -> list[dict]:
    """Find saved reels, posts and accounts by creator name, handle, or words in them.

    Matches the title, author, link, transcript, saved post or profile text and the
    user's note; every
    word of the query must appear. Use this when the user asks about a creator or topic
    they saved before ("what does @someone do?"), then get_reel(id) to read a result.
    """
    limit = max(1, min(int(limit), 50))
    return [_summary(r) for r in store.search(query, limit=limit)]


@mcp.tool
def get_reel(reel_id: str | None = None, include_frames: bool = True, max_frames: int = 10):
    """Watch a reel the user shared: full timestamped transcript + frames from the video.

    Call with NO reel_id to get the most recently shared reel - do this when the user
    says "the reel I just shared/sent you". Frames are evenly sampled JPEG images in
    chronological order, each preceded by a timestamp label - treat them as the visual
    storyline of the video. The default 10 frames is an overview; call get_reel_frames
    for a closer look at a specific time window instead of raising max_frames.
    Set include_frames=false for transcript-only.
    """
    reel, message = _reel_or_message(reel_id)
    if reel is None:
        return [TextContent(type="text", text=message)]

    text = _reel_header(reel)
    if reel.get("content"):
        text += "\n\n" + _content_text(reel)
    if _is_video(reel):
        text += "\n\nTranscript:\n" + format_transcript(reel.get("transcript") or [])
    blocks: list = []
    if include_frames and reel.get("frames_dir"):
        max_frames = max(1, min(int(max_frames), 20))
        entries = evenly_sample(load_manifest(Path(reel["frames_dir"])), max_frames)
        summary, frame_blocks = _frame_blocks(reel, entries)
        blocks.append(TextContent(type="text", text=text + "\n\n" + summary))
        blocks.extend(frame_blocks)
    else:
        blocks.append(TextContent(type="text", text=text))
    return blocks


@mcp.tool
def get_reel_frames(
    reel_id: str | None = None,
    start_s: float = 0.0,
    end_s: float = 1e9,
    max_frames: int = 10,
):
    """Get frames from one time window of a reel (e.g. 10s-25s) to look closer.

    Useful after get_reel when you need more visual detail about a specific moment -
    e.g. a step in a recipe or an exercise's form. reel_id defaults to the most
    recently shared reel. Timestamps are in seconds from the start of the video.
    """
    reel, message = _reel_or_message(reel_id)
    if reel is None:
        return [TextContent(type="text", text=message)]
    if end_s < start_s:
        start_s, end_s = end_s, start_s

    if not reel.get("frames_dir"):
        return [TextContent(type="text", text=f"Item {reel['id']} has no frames.")]
    manifest = load_manifest(Path(reel["frames_dir"]))
    window = [e for e in manifest if start_s <= e["t"] <= end_s]
    if not window:
        available = ", ".join(f"{e['t']:g}" for e in manifest) or "none"
        return [
            TextContent(
                type="text",
                text=(
                    f"No frames between {start_s:g}s and {end_s:g}s for reel {reel['id']}. "
                    f"Available frame timestamps (s): {available}"
                ),
            )
        ]
    max_frames = max(1, min(int(max_frames), 20))
    summary, frame_blocks = _frame_blocks(reel, evenly_sample(window, max_frames))
    header = f"Reel '{reel.get('title') or reel['url']}' - window {start_s:g}s-{end_s:g}s. {summary}"
    return [TextContent(type="text", text=header), *frame_blocks]


# ---------------------------------------------------------------------------
# FastAPI app: /ingest + debug endpoints, MCP mounted at /mcp-<token>
# ---------------------------------------------------------------------------

mcp_app = mcp.http_app(path="/mcp", stateless_http=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    config.require_secrets()
    store.init_db()
    config.FRAMES_ROOT.mkdir(parents=True, exist_ok=True)
    start_workers(config.WORKER_CONCURRENCY)
    stale = store.fail_stale_pending()
    if stale:
        log.warning("marked %d reel(s) stuck in 'pending' from a previous run as failed", stale)
    # never log the full token: the MCP path is the connector's only credential
    log.info(
        "MCP endpoint ready at http://%s:%s/mcp-%s.../mcp (run `make mcp-url` for the full URL)",
        config.HOST, config.PORT, config.MCP_PATH_TOKEN[:4],
    )
    async with mcp_app.lifespan(app):
        yield


# no /docs, /redoc or /openapi.json: this app is exposed through a public tunnel
app = FastAPI(title="reel-relay", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount(f"/mcp-{config.MCP_PATH_TOKEN}", mcp_app)


class IngestBody(BaseModel):
    url: str
    note: str | None = None


class NoteBody(BaseModel):
    note: str = ""


class ThoughtBody(BaseModel):
    text: str


def _check_secret(request: Request) -> None:
    provided = request.headers.get("x-ingest-secret", "")
    # compare bytes: compare_digest raises TypeError on non-ASCII str input (-> 500)
    valid = config.INGEST_SECRET and pysecrets.compare_digest(
        provided.encode("utf-8", errors="replace"), config.INGEST_SECRET.encode("utf-8")
    )
    if not valid:
        raise HTTPException(status_code=401, detail="missing or invalid X-Ingest-Secret header")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/ingest")
def ingest(body: IngestBody, request: Request, background: BackgroundTasks) -> dict:
    _check_secret(request)
    url = body.url.strip()
    if not url.lower().startswith(("http://", "https://")):
        log.warning("rejected ingest (400): request body url was %r", body.url[:200])
        raise HTTPException(status_code=400, detail="url must be an http(s) URL")
    reel_id = store.create_reel(url, note=body.note)
    enqueue(run_pipeline, reel_id, url)
    log.info("[%s] queued: %s", reel_id, url)
    return {"id": reel_id, "status": "pending"}


@app.post("/thoughts")
def thought_create(body: ThoughtBody, request: Request) -> dict:
    """Save an idea with no link attached."""
    _check_secret(request)
    if not body.text.strip():
        raise HTTPException(status_code=400, detail="the thought is empty")
    thought_id = store.create_thought(body.text)
    log.info("[%s] thought saved", thought_id)
    return {"id": thought_id}


@app.post("/reels/{reel_id}/note")
def reel_add_note(reel_id: str, body: NoteBody, request: Request) -> dict:
    """Add a line to an item's note; reel_id 'latest' means the most recently shared one.

    A blank note changes nothing, so a Shortcut can send whatever was typed, even nothing.
    """
    _check_secret(request)
    if reel_id == "latest":
        newest = store.latest_reel()
        if newest is None:
            raise HTTPException(status_code=404, detail="nothing has been shared yet")
        reel_id = newest["id"]
    note = store.add_note(reel_id, body.note)
    if note is None:
        raise HTTPException(status_code=404, detail="no such reel")
    log.info("[%s] note %s", reel_id, "added" if body.note.strip() else "left as is (blank)")
    return {"id": reel_id, "note": note}


@app.post("/retranscribe")
def retranscribe_missing(request: Request, limit: int = 0, dry_run: bool = False) -> dict:
    """Queue every ready reel with an empty transcript for a fresh transcription.

    limit > 0 queues only the oldest `limit` reels. Outcomes land in the server log
    and in each reel's transcript.
    """
    _check_secret(request)
    reels = store.reels_missing_transcript()
    if limit > 0:
        reels = reels[:limit]
    if not dry_run:
        for reel in reels:
            enqueue(run_retranscribe, reel["id"], reel["url"])
    return {"queued": 0 if dry_run else len(reels), "ids": [r["id"] for r in reels]}


@app.get("/reels")
def reels_index(request: Request, limit: int = 50) -> list[dict]:
    _check_secret(request)
    return store.list_reels(limit=max(1, min(limit, 200)))


@app.get("/reels/{reel_id}")
def reel_detail(reel_id: str, request: Request) -> dict:
    _check_secret(request)
    reel = store.get_reel(reel_id)
    if reel is None:
        raise HTTPException(status_code=404, detail="no such reel")
    if reel.get("frames_dir"):
        reel["frames"] = [e["t"] for e in load_manifest(Path(reel["frames_dir"]))]
    return reel


@app.delete("/reels/{reel_id}")
def reel_delete(reel_id: str, request: Request) -> dict:
    """Delete a saved item and its frames or images."""
    _check_secret(request)
    reel = store.get_reel(reel_id)
    if reel is None:
        raise HTTPException(status_code=404, detail="no such reel")
    if reel["status"] == "pending":
        raise HTTPException(status_code=409, detail="still processing; delete it once it is done")
    frames_dir = config.FRAMES_ROOT / reel_id
    store.delete_reel(reel_id)
    shutil.rmtree(frames_dir, ignore_errors=True)
    log.info("[%s] deleted (%s)", reel_id, reel.get("title") or reel["url"])
    return {"deleted": reel_id}


# ---------------------------------------------------------------------------
# Instagram DM webhook (Phase 1): share a reel to a bot account -> Meta pushes
# the reel's CDN URL here -> we download + process it. No iOS Shortcut needed.
# ---------------------------------------------------------------------------

_REEL_ATTACHMENT_TYPES = {"ig_reel", "reel", "share", "video"}


def _verify_meta_signature(raw: bytes, header: str) -> bool:
    if not config.META_APP_SECRET or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(config.META_APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


def _extract_reel_urls(data: dict) -> list[tuple[str, str]]:
    """Pull (cdn_url, title) for each shared reel in an Instagram messaging payload."""
    out: list[tuple[str, str]] = []
    for entry in data.get("entry") or []:
        for msg in entry.get("messaging") or []:
            message = msg.get("message") or {}
            if message.get("is_echo"):
                continue  # ignore our own outgoing messages echoed back
            for att in message.get("attachments") or []:
                if att.get("type") in _REEL_ATTACHMENT_TYPES:
                    payload = att.get("payload") or {}
                    url = payload.get("url")
                    if url:
                        out.append((url, (payload.get("title") or "").strip()))
    return out


@app.get("/webhook")
def webhook_verify(request: Request):
    """Meta's subscription handshake: echo hub.challenge when the verify token matches."""
    p = request.query_params
    if (
        config.META_VERIFY_TOKEN
        and p.get("hub.mode") == "subscribe"
        and p.get("hub.verify_token") == config.META_VERIFY_TOKEN
    ):
        return PlainTextResponse(p.get("hub.challenge", ""))
    raise HTTPException(status_code=403, detail="verification failed")


@app.post("/webhook")
async def webhook_receive(request: Request, background: BackgroundTasks):
    raw = await request.body()
    if not _verify_meta_signature(raw, request.headers.get("x-hub-signature-256", "")):
        raise HTTPException(status_code=403, detail="invalid or missing signature")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="invalid json")
    # log the raw payload (truncated) so real Meta deliveries can be inspected during setup
    log.info("webhook received: %s", json.dumps(data)[:1500])
    for media_url, title in _extract_reel_urls(data):
        reel_id = store.create_reel(media_url)
        enqueue(run_pipeline_media, reel_id, media_url, title)
        log.info("[%s] queued from DM webhook (title=%r)", reel_id, title)
    return PlainTextResponse("EVENT_RECEIVED")


# ---------------------------------------------------------------------------
# Telegram bot ingestion: share/forward a reel link to your bot -> it lands here.
# Far simpler than Meta: a @BotFather bot, no app review or verification.
# ---------------------------------------------------------------------------


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request, background: BackgroundTasks):
    if not config.TELEGRAM_WEBHOOK_SECRET or (
        request.headers.get("x-telegram-bot-api-secret-token") != config.TELEGRAM_WEBHOOK_SECRET
    ):
        raise HTTPException(status_code=403, detail="invalid secret token")
    update = await request.json()
    msg = telegram.message_of(update)
    chat_id = (msg.get("chat") or {}).get("id")
    sender_id = str((msg.get("from") or {}).get("id", ""))

    # optional owner lock: ignore anyone who isn't you
    if config.TELEGRAM_ALLOWED_USER_ID and sender_id != str(config.TELEGRAM_ALLOWED_USER_ID):
        return {"ok": True}

    urls = telegram.extract_urls(update)
    if not urls:
        text = (msg.get("text") or "").strip()
        if text and not text.startswith("/"):
            thought_id = store.create_thought(text)
            log.info("[%s] thought saved from Telegram (sender %s)", thought_id, sender_id)
            if chat_id:
                background.add_task(telegram.send_message, chat_id, "Saved your thought.")
            return {"ok": True}
        if chat_id:
            background.add_task(
                telegram.send_message, chat_id,
                f"Share or forward a reel, TikTok, or X post or account to me and I'll add it to Claude, "
                "or type a thought and I'll save it. "
                f"(your Telegram id is {sender_id})",
            )
        return {"ok": True}

    note = telegram.text_without_urls(update, urls)
    for url in urls:
        reel_id = store.create_reel(url, note=note)
        enqueue(run_pipeline, reel_id, url)
        log.info("[%s] queued from Telegram (sender %s): %s", reel_id, sender_id, url)
    background.add_task(
        telegram.send_message, chat_id,
        f"Got it - processing {len(urls)} link{'s' if len(urls) > 1 else ''}. "
        "Ask Claude about it in ~30s.",
    )
    return {"ok": True}
