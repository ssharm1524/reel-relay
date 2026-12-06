"""Download + processing pipeline: yt-dlp (page URL) or direct media -> frames -> transcript -> SQLite."""
import logging
import queue as _queue
import shutil
import tempfile
import threading
from pathlib import Path

import httpx
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from . import config, store
from .frames import extract_frames, ffprobe_duration
from .transcribe import (
    extract_audio,
    parse_vtt,
    transcribe_with_cloudflare,
    transcribe_with_groq,
)

log = logging.getLogger("reel-relay.ingest")

# best mp4 <= 720p, falling back gracefully for extractors without mp4 variants
FORMAT = (
    "bv*[ext=mp4][height<=720]+ba[ext=m4a]/"
    "bv*[height<=720]+ba/"
    "b[ext=mp4][height<=720]/b[height<=720]/b"
)


def download_video(url: str, workdir: Path) -> tuple[Path, dict]:
    """Download the video (and any English captions) into workdir; return (path, info)."""
    opts = {
        "format": FORMAT,
        "outtmpl": str(workdir / "video.%(ext)s"),
        "merge_output_format": "mp4",
        "writesubtitles": True,
        "writeautomaticsub": True,
        # exact matches only: "en.*" pulls piles of translated variants, each an extra
        # request that can 429 (yt-dlp matches these as regexes)
        "subtitleslangs": ["en", "en-orig"],
        "subtitlesformat": "vtt",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
    }
    if config.YTDLP_COOKIES_FROM_BROWSER:
        opts["cookiesfrombrowser"] = (config.YTDLP_COOKIES_FROM_BROWSER,)
    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except DownloadError as e:
        # Captions are best-effort, but yt-dlp fetches them BEFORE the video and a
        # single failed subtitle request (timedtext 429s are common) aborts the whole
        # download. Retry once without captions; whisper covers the transcript.
        log.warning("download failed (%s); retrying without captions", e)
        opts_nosubs = {**opts, "writesubtitles": False, "writeautomaticsub": False}
        with YoutubeDL(opts_nosubs) as ydl:
            info = ydl.extract_info(url, download=True)
    if info is None:
        raise RuntimeError("yt-dlp returned no info for this URL")
    if info.get("_type") == "playlist":
        entries = info.get("entries") or []
        if not entries:
            raise RuntimeError("URL resolved to an empty playlist")
        info = entries[0]

    requested = info.get("requested_downloads") or []
    path = Path(requested[0]["filepath"]) if requested and requested[0].get("filepath") else None
    if path is None or not path.exists():
        candidates = [
            p
            for p in workdir.glob("video.*")
            if p.suffix.lower() not in {".vtt", ".srt", ".part", ".json"}
        ]
        if not candidates:
            raise RuntimeError("download finished but no video file found")
        path = max(candidates, key=lambda p: p.stat().st_size)
    return path, info


def download_media(url: str, out_path: Path) -> Path:
    """Stream a direct (CDN) video URL to disk.

    Used by the Instagram DM webhook, where Meta hands us a signed video URL
    instead of a page to scrape. No yt-dlp needed - it's already the media.
    """
    with httpx.stream(
        "GET", url, follow_redirects=True, timeout=httpx.Timeout(180.0, connect=15.0)
    ) as r:
        r.raise_for_status()
        with open(out_path, "wb") as f:
            for chunk in r.iter_bytes(chunk_size=1 << 16):
                f.write(chunk)
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError("downloaded media file is empty")
    return out_path


def find_caption_file(workdir: Path) -> Path | None:
    """Pick the best caption file: plain 'en', then 'en-orig', then anything else."""
    def rank(p: Path) -> tuple:
        name = p.name.lower()
        return (not name.endswith(".en.vtt"), not name.endswith(".en-orig.vtt"), name)

    candidates = sorted(workdir.glob("*.vtt"), key=rank)
    return candidates[0] if candidates else None


def _build_transcript(video: Path, workdir: Path) -> tuple[list[dict], str, str | None]:
    """Returns (segments, source, warning). Captions first, then Whisper (Cloudflare or Groq)."""
    vtt = find_caption_file(workdir)
    if vtt is not None:
        try:
            segments = parse_vtt(vtt.read_text(encoding="utf-8", errors="replace"))
            if segments:
                return segments, "captions", None
        except Exception as e:  # noqa: BLE001 - captions are best-effort
            log.warning("caption parse failed (%s), falling back to whisper", e)

    use_cloudflare = bool(config.CLOUDFLARE_ACCOUNT_ID and config.CLOUDFLARE_API_TOKEN)
    if not use_cloudflare and not config.GROQ_API_KEY:
        return [], "none", (
            "no captions found and no speech-to-text key is set "
            "(CLOUDFLARE_ACCOUNT_ID + CLOUDFLARE_API_TOKEN, or GROQ_API_KEY); transcript empty"
        )
    try:
        audio = extract_audio(video, workdir / "audio.mp3")
        if use_cloudflare:
            segments = transcribe_with_cloudflare(
                audio, config.CLOUDFLARE_ACCOUNT_ID, config.CLOUDFLARE_API_TOKEN
            )
            return segments, f"cloudflare/{config.CLOUDFLARE_WHISPER_MODEL}", None
        segments = transcribe_with_groq(audio, config.GROQ_API_KEY)
        return segments, f"groq/{config.GROQ_WHISPER_MODEL}", None
    except Exception as e:  # noqa: BLE001 - keep frames usable even if audio fails
        log.warning("transcription failed: %s", e)
        return [], "none", f"transcription failed: {e}"


def _process_video(
    reel_id: str, video: Path, workdir: Path, *, title: str, uploader: str, duration: float
) -> None:
    """Shared core: extract frames + transcript, then persist. Raises on frames failure."""
    frames_dir = config.FRAMES_ROOT / reel_id
    if frames_dir.exists():
        shutil.rmtree(frames_dir)
    manifest = extract_frames(video, frames_dir)
    if not manifest:
        raise RuntimeError("no frames could be extracted")

    transcript, source, warning = _build_transcript(video, workdir)
    store.mark_ready(
        reel_id,
        title=title,
        uploader=uploader,
        duration_s=round(duration, 2),
        transcript=transcript,
        transcript_source=source,
        frames_dir=str(frames_dir),
        warning=warning,
    )
    log.info(
        "[%s] ready: %d frames, %d transcript segments (%s)%s",
        reel_id, len(manifest), len(transcript), source,
        f" - warning: {warning}" if warning else "",
    )


def run_pipeline(reel_id: str, url: str) -> None:
    """Background task (share-sheet / manual URL): yt-dlp download, then process."""
    log.info("[%s] ingest started: %s", reel_id, url)
    workdir = Path(tempfile.mkdtemp(prefix=f"reel-{reel_id}-"))
    frames_dir = config.FRAMES_ROOT / reel_id
    try:
        video, info = download_video(url, workdir)
        title = (info.get("title") or "").strip() or url
        uploader = (info.get("uploader") or info.get("channel") or info.get("uploader_id") or "").strip()
        try:
            duration = ffprobe_duration(video)
        except Exception:  # noqa: BLE001
            duration = float(info.get("duration") or 0.0)
        _process_video(reel_id, video, workdir, title=title, uploader=uploader, duration=duration)
    except Exception as e:  # noqa: BLE001 - background task must record its own failure
        log.exception("[%s] ingest failed", reel_id)
        store.mark_failed(reel_id, f"{type(e).__name__}: {e}")
        shutil.rmtree(frames_dir, ignore_errors=True)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def retranscribe(reel_id: str, url: str) -> tuple[bool, str]:
    """Download a stored reel again and replace its transcript.

    Never touches frames or status: on any failure the reel is left exactly as it was.
    """
    workdir = Path(tempfile.mkdtemp(prefix=f"retranscribe-{reel_id}-"))
    try:
        video, info = download_video(url, workdir)
        transcript, source, warning = _build_transcript(video, workdir)
        if not transcript:
            fmt = f"format={info.get('format_id')} acodec={info.get('acodec')}"
            return False, f"{warning or 'no speech found'} ({fmt})"
        store.set_transcript(reel_id, transcript, source)
        return True, f"{len(transcript)} segments ({source})"
    except Exception as e:  # noqa: BLE001 - report and move on to the next reel
        return False, f"{type(e).__name__}: {e}"
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def run_retranscribe(reel_id: str, url: str) -> None:
    """Queue job: retranscribe one reel and log the outcome."""
    ok, detail = retranscribe(reel_id, url)
    log.info("[%s] retranscribe %s: %s", reel_id, "ok" if ok else "FAILED", detail)


def run_pipeline_media(reel_id: str, media_url: str, title: str = "") -> None:
    """Background task (Instagram DM webhook): download a direct CDN video URL, then process."""
    log.info("[%s] ingest started (DM webhook)", reel_id)
    workdir = Path(tempfile.mkdtemp(prefix=f"reel-{reel_id}-"))
    frames_dir = config.FRAMES_ROOT / reel_id
    try:
        video = download_media(media_url, workdir / "video.mp4")
        try:
            duration = ffprobe_duration(video)
        except Exception:  # noqa: BLE001
            duration = 0.0
        _process_video(
            reel_id, video, workdir,
            title=(title or "Shared Instagram reel"), uploader="", duration=duration,
        )
    except Exception as e:  # noqa: BLE001 - background task must record its own failure
        log.exception("[%s] DM ingest failed", reel_id)
        store.mark_failed(reel_id, f"{type(e).__name__}: {e}")
        shutil.rmtree(frames_dir, ignore_errors=True)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Bounded worker queue: process a few reels at a time so a burst of shares
# (e.g. 15 reels in a minute) can't overwhelm a small VM or the speech-to-text rate limit.
# Extra reels wait in the queue as 'pending' and drain in order.
# ---------------------------------------------------------------------------

_job_queue: "_queue.Queue[tuple]" = _queue.Queue()


def _worker_loop() -> None:
    while True:
        fn, args = _job_queue.get()
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 - one bad job must not kill the worker
            log.exception("reel worker crashed on a job")
        finally:
            _job_queue.task_done()


def start_workers(n: int = 2) -> None:
    n = max(1, n)
    for i in range(n):
        threading.Thread(target=_worker_loop, name=f"reel-worker-{i}", daemon=True).start()
    log.info("started %d reel pipeline worker(s)", n)


def enqueue(fn, *args) -> int:
    """Queue a pipeline job (run_pipeline / run_pipeline_media); returns queue depth."""
    _job_queue.put((fn, args))
    return _job_queue.qsize()
