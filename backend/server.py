#!/usr/bin/env python3
"""Multi-user backend API server for PyVis YouTube Downloader.

Can be deployed standalone (Docker / Render / Railway / Fly.io / VPS) behind a
static Netlify frontend, or run locally alongside ../frontend/.

Each browser receives its own isolated session via an HttpOnly cookie (same
origin) or an X-PyVis-Session token (cross-origin, e.g. Netlify -> backend, so
sessions work reliably even when third-party cookies are blocked on Safari/iOS).

Environment variables:
    HOST                Bind address (default 127.0.0.1; set 0.0.0.0 in containers)
    PORT                Listen port (default 8765)
    ALLOWED_HOSTS       Comma-separated extra Host values (or "*" to accept any Host)
    ALLOWED_ORIGINS     Comma-separated CORS origins allowed (e.g. https://site.netlify.app)
    YT_DLP_COOKIES_B64  Optional base64-encoded Netscape cookies.txt for yt-dlp auth
    YT_DLP_COOKIES_FILE Optional path to a Netscape cookies.txt file for yt-dlp auth
"""

from __future__ import annotations

import argparse
import atexit
import base64
import binascii
import collections
import contextlib
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from dataclasses import dataclass, field
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent
FRONTEND_DIR = PROJECT_ROOT / "frontend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import youtube_downloader as yd  # noqa: E402

try:
    import yt_dlp
except ImportError:  # pragma: no cover - handled gracefully for UI diagnostics
    yt_dlp = None  # type: ignore[assignment]

MAX_BODY_BYTES = 256 * 1024
MAX_BATCH_URLS = 25
MAX_ACTIVE_PER_SESSION = 25
WORKER_COUNT = 2
PROGRESS_EMIT_INTERVAL = 0.12
FILE_TTL_SECONDS = 30 * 60
IDLE_SESSION_TTL_SECONDS = 60 * 60
CLEANUP_INTERVAL_SECONDS = 60.0
STREAM_CHUNK_BYTES = 64 * 1024

SESSION_COOKIE_NAME = "pyvis_sid"
SESSION_HEADER_NAME = "X-PyVis-Session"
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{24,64}$")
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

STATIC_FILES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/styles.css": "styles.css",
    "/config.js": "config.js",
    "/app.js": "app.js",
    "/favicon.svg": "favicon.svg",
    "/favicon.ico": "favicon.svg",
}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
DEFAULT_EXTRA_HOSTS = {"safeness-barmaid-stricken.ngrok-free.dev"}
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
ACTIVE_STATUSES = {"queued", "resolving", "downloading", "merging"}
PARTIAL_SUFFIXES = (".part", ".ytdl", ".temp")


def parse_csv_env(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def normalize_origin(raw: str) -> str:
    return raw.strip().rstrip("/").lower()


def build_default_allowed_hosts() -> tuple[set[str], bool]:
    hosts = set(DEFAULT_EXTRA_HOSTS)
    allow_any = False
    for entry in parse_csv_env("ALLOWED_HOSTS"):
        if entry == "*":
            allow_any = True
        else:
            parsed = urlparse(entry if "://" in entry else f"http://{entry}")
            if parsed.hostname:
                hosts.add(parsed.hostname.lower())
    for env_key in ("RENDER_EXTERNAL_HOSTNAME", "RAILWAY_PUBLIC_DOMAIN"):
        val = (os.environ.get(env_key) or "").strip().lower()
        if val:
            hosts.add(val)
    fly_app = (os.environ.get("FLY_APP_NAME") or "").strip().lower()
    if fly_app:
        hosts.add(f"{fly_app}.fly.dev")
    return hosts, allow_any


def build_default_allowed_origins() -> set[str]:
    return {normalize_origin(o) for o in parse_csv_env("ALLOWED_ORIGINS") if normalize_origin(o)}


def origin_matches_pattern(origin: str, pattern: str) -> bool:
    if origin == pattern:
        return True
    # Support explicit subdomain patterns like "https://*.netlify.app".
    if "*." in pattern:
        parsed_o = urlparse(origin)
        parsed_p = urlparse(pattern)
        if parsed_o.scheme != parsed_p.scheme or parsed_o.port != parsed_p.port:
            return False
        host_p = (parsed_p.hostname or "").lower()
        host_o = (parsed_o.hostname or "").lower()
        if host_p.startswith("*."):
            suffix = host_p[1:]  # ".netlify.app"
            return host_o.endswith(suffix) and len(host_o) > len(suffix)
    return False


class DownloadCancelled(Exception):
    """Raised from yt-dlp hooks when a user cancels an active job."""


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text).strip()


def clean_error_message(raw: str) -> str:
    text = strip_ansi(raw)
    text = re.sub(r"^ERROR:\s*(?:\[[^\]]+\]\s*[A-Za-z0-9_-]{11}:\s*)?", "", text)
    return text or "Download failed."


def normalize_quality(raw: str | None) -> str:
    value = (raw or "best").strip().lower().removesuffix("p")
    if value not in yd.QUALITIES:
        raise ValueError(f"Unsupported quality '{raw}'. Choose from: {', '.join(yd.QUALITIES)}.")
    return value


def get_environment_info() -> dict[str, Any]:
    ffmpeg_path = shutil.which("ffmpeg")
    deno_path = shutil.which("deno")
    node_path = shutil.which("node")
    yt_dlp_version = getattr(getattr(yt_dlp, "version", None), "__version__", None) if yt_dlp else None
    js_runtime = "deno" if deno_path else ("node" if node_path else None)
    return {
        "yt_dlp_installed": yt_dlp is not None,
        "yt_dlp_version": yt_dlp_version,
        "ffmpeg": bool(ffmpeg_path),
        "deno": bool(deno_path),
        "node": bool(node_path),
        "js_runtime": js_runtime,
    }


def get_config_payload(session_id: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "qualities": list(yd.QUALITIES),
        "default_quality": "best",
        "file_ttl_seconds": FILE_TTL_SECONDS,
        "env": get_environment_info(),
    }
    if session_id:
        payload["session_id"] = session_id
    return payload


def safe_thumbnail_url(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    parsed = urlparse(raw)
    if parsed.scheme in {"http", "https"} and parsed.hostname:
        return raw
    return None


def make_content_disposition(filename: str) -> str:
    cleaned = re.sub(r"[\r\n\x00-\x1f\x7f]+", " ", filename).strip() or "video.mp4"
    ascii_fallback = cleaned.encode("ascii", "ignore").decode("ascii")
    ascii_fallback = ascii_fallback.replace('"', "").replace("\\", "").strip()
    if not ascii_fallback or ascii_fallback.startswith("."):
        ext = Path(cleaned).suffix
        ext_ascii = ext.encode("ascii", "ignore").decode("ascii") if ext else ".mp4"
        ascii_fallback = f"video{ext_ascii or '.mp4'}"
    encoded = quote(cleaned, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def guess_media_mime(filepath: Path) -> str:
    suffix = filepath.suffix.lower()
    if suffix == ".mkv":
        return "video/x-matroska"
    if suffix == ".webm":
        return "video/webm"
    if suffix == ".mp4":
        return "video/mp4"
    if suffix == ".m4a":
        return "audio/mp4"
    mime, _ = mimetypes.guess_type(str(filepath))
    return mime or "application/octet-stream"


def parse_video_metadata(info: dict[str, Any], canonical_url: str, source_url: str) -> dict[str, Any]:
    formats = info.get("formats") or []
    heights: set[int] = set()
    max_width = int(info.get("width") or 0)
    max_height = int(info.get("height") or 0)
    for fmt in formats:
        vcodec = fmt.get("vcodec")
        if not vcodec or vcodec == "none":
            continue
        w = int(fmt.get("width") or 0)
        h = int(fmt.get("height") or 0)
        if w > max_width:
            max_width = w
        if h > max_height:
            max_height = h
        if w and h:
            # Match youtube_downloader.py: shorter side defines resolution tier (Shorts support).
            heights.add(min(w, h))
        elif h:
            heights.add(h)

    available_qualities = [
        q for q in yd.QUALITIES[1:]
        if any(h >= int(q) for h in heights)
    ]

    is_short = "/shorts/" in source_url.lower()
    if not is_short and max_width and max_height and max_height > max_width:
        is_short = True

    thumbnail = safe_thumbnail_url(info.get("thumbnail"))
    if not thumbnail:
        thumbs = info.get("thumbnails") or []
        for thumb in reversed(thumbs):
            candidate = safe_thumbnail_url(thumb.get("url"))
            if candidate:
                thumbnail = candidate
                break

    return {
        "id": info.get("id"),
        "url": canonical_url,
        "title": info.get("title") or canonical_url,
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": info.get("duration"),
        "view_count": info.get("view_count"),
        "upload_date": info.get("upload_date"),
        "thumbnail": thumbnail,
        "is_short": is_short,
        "width": max_width or None,
        "height": max_height or None,
        "available_qualities": available_qualities,
        "max_height": max(heights) if heights else None,
        "is_live": bool(info.get("is_live")),
    }


def resolve_downloaded_filepath(info: dict[str, Any] | None, downloader: Any, job_dir: Path) -> Path | None:
    resolved_dir = job_dir.resolve()
    candidates: list[Path] = []
    if info:
        req = info.get("requested_downloads") or []
        for item in req:
            fp = item.get("filepath")
            if fp:
                candidates.append(Path(str(fp)))
        if info.get("_filename"):
            candidates.append(Path(str(info["_filename"])))
        try:
            prepared = downloader.prepare_filename(info)
            if prepared:
                candidates.append(Path(str(prepared)))
        except Exception:
            pass

    for candidate in candidates:
        try:
            full = candidate.resolve()
        except OSError:
            continue
        if full.is_file() and full.is_relative_to(resolved_dir):
            return full

    files: list[Path] = []
    if resolved_dir.is_dir():
        for entry in resolved_dir.iterdir():
            if entry.is_file() and not entry.name.endswith(PARTIAL_SUFFIXES):
                files.append(entry)
    if not files:
        return None
    files.sort(key=lambda p: p.stat().st_size, reverse=True)
    return files[0]


def load_cookie_bytes() -> bytes | None:
    b64_raw = os.environ.get("YT_DLP_COOKIES_B64", "").strip()
    if b64_raw:
        compact = re.sub(r"\s+", "", b64_raw)
        try:
            decoded = base64.b64decode(compact, validate=True)
        except (binascii.Error, ValueError):
            print("Warning: YT_DLP_COOKIES_B64 is not valid base64; ignoring.", file=sys.stderr, flush=True)
            return None
        return decoded if decoded.strip() else None

    file_raw = os.environ.get("YT_DLP_COOKIES_FILE", "").strip()
    if file_raw:
        path = Path(file_raw).expanduser()
        if path.is_file():
            try:
                data = path.read_bytes()
            except OSError:
                print("Warning: YT_DLP_COOKIES_FILE could not be read; ignoring.", file=sys.stderr, flush=True)
                return None
            return data if data.strip() else None
        print("Warning: YT_DLP_COOKIES_FILE does not exist; ignoring.", file=sys.stderr, flush=True)
    return None


@contextlib.contextmanager
def cookiefile_context(base_dir: Path | None = None):
    """Yield a private, per-call writable cookies.txt path (deleted on exit)."""
    data = load_cookie_bytes()
    if not data:
        yield None
        return
    fd, tmp_name = tempfile.mkstemp(
        prefix="pyvis_ck_",
        suffix=".txt",
        dir=str(base_dir) if base_dir is not None else None,
    )
    tmp_path = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        yield str(tmp_path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def inspect_url(raw_url: str) -> dict[str, Any]:
    if yt_dlp is None:
        raise RuntimeError(
            "yt-dlp is not installed in the server environment. "
            "Install dependencies with: pip install -r backend/requirements.txt"
        )
    canonical = yd.video_url(raw_url)
    runtimes = {name: {} for name in ("deno", "node") if shutil.which(name)}
    opts: dict[str, Any] = {
        "js_runtimes": runtimes,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "socket_timeout": 20,
    }
    try:
        with cookiefile_context() as cookie_path:
            if cookie_path:
                opts["cookiefile"] = cookie_path
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(canonical, download=False)
    except yt_dlp.utils.DownloadError as exc:
        raise RuntimeError(clean_error_message(str(exc))) from exc
    if not info:
        raise RuntimeError("No video information returned.")
    return parse_video_metadata(info, canonical, raw_url)


def remove_tree_quietly(path: Path | None) -> None:
    if path is None:
        return
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


@dataclass
class DownloadJob:
    id: str
    session_id: str
    url: str
    quality: str
    status: str = "queued"
    title: str | None = None
    uploader: str | None = None
    thumbnail: str | None = None
    duration: float | int | None = None
    is_short: bool = False
    progress: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    speed: float | None = None
    eta: float | int | None = None
    phase_label: str = "Waiting in queue"
    stream_label: str | None = None
    stream_index: int = 0
    filename: str | None = None
    error: str | None = None
    expired: bool = False
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    completed_at: float | None = None
    expires_at: float | None = None
    temp_dir: Path | None = field(default=None, repr=False)
    file_path: Path | None = field(default=None, repr=False)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    last_emit_at: float = field(default=0.0, repr=False)
    active_streams: int = field(default=0, repr=False)

    def to_dict(self) -> dict[str, Any]:
        file_ready = (
            self.status == "completed"
            and not self.expired
            and self.file_path is not None
        )
        return {
            "id": self.id,
            "url": self.url,
            "quality": self.quality,
            "status": self.status,
            "title": self.title,
            "uploader": self.uploader,
            "thumbnail": self.thumbnail,
            "duration": self.duration,
            "is_short": self.is_short,
            "progress": round(self.progress, 1),
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "speed": self.speed,
            "eta": self.eta,
            "phase_label": self.phase_label,
            "stream_label": self.stream_label,
            "filename": self.filename,
            "error": self.error,
            "expired": self.expired,
            "file_ready": file_ready,
            "download_url": f"/api/downloads/{self.id}/file" if file_ready else None,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "expires_at": self.expires_at,
        }


class JobLogger:
    """Captures yt-dlp errors cleanly without ANSI clutter."""

    def __init__(self) -> None:
        self.last_error: str | None = None

    def debug(self, msg: str) -> None:
        return

    def info(self, msg: str) -> None:
        return

    def warning(self, msg: str) -> None:
        return

    def error(self, msg: str) -> None:
        text = strip_ansi(str(msg))
        if text:
            self.last_error = clean_error_message(text)


class EventBroker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: list[queue.Queue[str]] = []

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=128)
        with self._lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    def publish(self, event: str, data: Any) -> None:
        payload = f"event: {event}\ndata: {json.dumps(data)}\n\n"
        with self._lock:
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    pass


@dataclass
class UserSession:
    id: str
    jobs: dict[str, DownloadJob] = field(default_factory=dict)
    order: collections.deque[str] = field(default_factory=collections.deque)
    broker: EventBroker = field(default_factory=EventBroker)
    last_seen: float = field(default_factory=time.time)


class DownloadManager:
    def __init__(self, temp_root: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, UserSession] = {}
        self._work_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._owns_temp_root = temp_root is None
        self._temp_root = (
            Path(tempfile.mkdtemp(prefix="pyvis_sessions_")).resolve()
            if temp_root is None
            else temp_root.resolve()
        )
        self._temp_root.mkdir(parents=True, exist_ok=True)
        self._stop_event = threading.Event()
        if self._owns_temp_root:
            atexit.register(self.cleanup_temp_root)

        self._workers = [
            threading.Thread(target=self._run_worker, name=f"pyvis-worker-{idx}", daemon=True)
            for idx in range(WORKER_COUNT)
        ]
        for worker in self._workers:
            worker.start()

        self._sweeper = threading.Thread(target=self._run_sweeper, name="pyvis-sweeper", daemon=True)
        self._sweeper.start()

    def cleanup_temp_root(self) -> None:
        self._stop_event.set()
        if self._owns_temp_root:
            remove_tree_quietly(self._temp_root)

    def _get_or_create_session(self, session_id: str) -> UserSession:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                session = UserSession(id=session_id)
                self._sessions[session_id] = session
            session.last_seen = time.time()
            return session

    def get_broker(self, session_id: str) -> EventBroker:
        return self._get_or_create_session(session_id).broker

    def list_jobs(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return []
            session.last_seen = time.time()
            return [session.jobs[jid].to_dict() for jid in session.order if jid in session.jobs]

    def _emit_job(self, session: UserSession, job: DownloadJob, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - job.last_emit_at) < PROGRESS_EMIT_INTERVAL:
            return
        job.last_emit_at = now
        session.broker.publish("job_update", job.to_dict())

    def enqueue_batch(
        self,
        session_id: str,
        raw_urls: list[str],
        quality: str,
        previews: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]], int]:
        norm_quality = normalize_quality(quality)
        previews = previews or {}

        valid_urls: list[str] = []
        seen: set[str] = set()
        invalid: list[dict[str, str]] = []
        duplicates = 0

        for raw in raw_urls:
            text = str(raw).strip()
            if not text:
                continue
            try:
                canonical = yd.video_url(text)
            except ValueError as exc:
                invalid.append({"input": text, "error": str(exc)})
                continue
            if canonical in seen:
                duplicates += 1
                continue
            seen.add(canonical)
            valid_urls.append(canonical)

        created: list[DownloadJob] = []
        session = self._get_or_create_session(session_id)
        with self._lock:
            active_count = sum(1 for j in session.jobs.values() if j.status in ACTIVE_STATUSES)
            if active_count + len(valid_urls) > MAX_ACTIVE_PER_SESSION:
                raise ValueError(
                    f"You can keep up to {MAX_ACTIVE_PER_SESSION} active downloads in your queue at once."
                )
            for canonical in valid_urls:
                meta = previews.get(canonical) or {}
                job = DownloadJob(
                    id=uuid.uuid4().hex[:12],
                    session_id=session_id,
                    url=canonical,
                    quality=norm_quality,
                    title=meta.get("title") if isinstance(meta.get("title"), str) else None,
                    uploader=meta.get("uploader") if isinstance(meta.get("uploader"), str) else None,
                    thumbnail=safe_thumbnail_url(meta.get("thumbnail")),
                    duration=meta.get("duration") if isinstance(meta.get("duration"), (int, float)) else None,
                    is_short=bool(meta.get("is_short")),
                )
                session.jobs[job.id] = job
                session.order.appendleft(job.id)
                created.append(job)

        for job in created:
            self._emit_job(session, job, force=True)
            self._work_queue.put((session_id, job.id))

        return [job.to_dict() for job in created], invalid, duplicates

    def cancel_job(self, session_id: str, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return None
            session.last_seen = time.time()
            job = session.jobs.get(job_id)
            if not job:
                return None
            if job.status in TERMINAL_STATUSES:
                return job.to_dict()
            job.cancel_event.set()
            if job.status == "queued":
                job.status = "cancelled"
                job.phase_label = "Cancelled"
                job.speed = None
                job.eta = None
                job.completed_at = time.time()
            else:
                job.phase_label = "Cancelling…"
            self._emit_job(session, job, force=True)
            return job.to_dict()

    def retry_job(self, session_id: str, job_id: str) -> dict[str, Any] | None:
        old_dir: Path | None = None
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return None
            session.last_seen = time.time()
            job = session.jobs.get(job_id)
            if not job:
                return None
            if job.status in ACTIVE_STATUSES:
                return job.to_dict()
            if job.active_streams == 0:
                old_dir = job.temp_dir
                job.temp_dir = None
            job.cancel_event.clear()
            job.status = "queued"
            job.progress = 0.0
            job.downloaded_bytes = 0
            job.total_bytes = None
            job.speed = None
            job.eta = None
            job.phase_label = "Waiting in queue"
            job.stream_label = None
            job.stream_index = 0
            job.filename = None
            job.file_path = None
            job.error = None
            job.expired = False
            job.started_at = None
            job.completed_at = None
            job.expires_at = None
            self._emit_job(session, job, force=True)
            self._work_queue.put((session_id, job.id))
            snapshot = job.to_dict()
        remove_tree_quietly(old_dir)
        return snapshot

    def remove_job(self, session_id: str, job_id: str) -> bool:
        temp_to_delete: Path | None = None
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return False
            session.last_seen = time.time()
            job = session.jobs.get(job_id)
            if not job:
                return False
            if job.status in ACTIVE_STATUSES:
                job.cancel_event.set()
            if job.active_streams == 0:
                temp_to_delete = job.temp_dir
            del session.jobs[job_id]
            try:
                session.order.remove(job_id)
            except ValueError:
                pass
            broker = session.broker
        remove_tree_quietly(temp_to_delete)
        broker.publish("job_removed", {"id": job_id})
        return True

    def clear_finished(self, session_id: str) -> list[str]:
        removed: list[str] = []
        dirs_to_delete: list[Path] = []
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return []
            session.last_seen = time.time()
            for jid in list(session.order):
                job = session.jobs.get(jid)
                if job and job.status in TERMINAL_STATUSES:
                    removed.append(jid)
                    if job.active_streams == 0 and job.temp_dir is not None:
                        dirs_to_delete.append(job.temp_dir)
                    del session.jobs[jid]
                    session.order.remove(jid)
            broker = session.broker
        for path in dirs_to_delete:
            remove_tree_quietly(path)
        for jid in removed:
            broker.publish("job_removed", {"id": jid})
        return removed

    def acquire_file(self, session_id: str, job_id: str) -> tuple[Path, str, int, str] | None:
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                return None
            session.last_seen = time.time()
            job = session.jobs.get(job_id)
            if not job or job.status != "completed" or job.expired or job.file_path is None:
                return None
            file_path = job.file_path
            if not file_path.is_file():
                job.expired = True
                job.file_path = None
                job.phase_label = "File expired — retry to download again"
                self._emit_job(session, job, force=True)
                return None
            try:
                size = file_path.stat().st_size
            except OSError:
                return None
            job.active_streams += 1
            filename = job.filename or file_path.name
            mime = guess_media_mime(file_path)
            return file_path, filename, size, mime

    def release_file(self, session_id: str, job_id: str, file_path: Path) -> None:
        delete_dir: Path | None = None
        with self._lock:
            session = self._sessions.get(session_id)
            if not session:
                remove_tree_quietly(file_path.parent)
                return
            job = session.jobs.get(job_id)
            if not job:
                remove_tree_quietly(file_path.parent)
                return
            job.active_streams = max(0, job.active_streams - 1)
            parent = file_path.parent
            if (
                job.active_streams == 0
                and (job.expired or job.file_path is None or job.file_path.parent != parent)
                and parent.is_relative_to(self._temp_root)
            ):
                delete_dir = parent
                if job.temp_dir == parent:
                    job.temp_dir = None
        remove_tree_quietly(delete_dir)

    def _run_sweeper(self) -> None:
        while not self._stop_event.wait(CLEANUP_INTERVAL_SECONDS):
            self.sweep_expired()

    def sweep_expired(self, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        dirs_to_delete: list[Path] = []
        with self._lock:
            for sid in list(self._sessions.keys()):
                session = self._sessions[sid]
                for job in list(session.jobs.values()):
                    if (
                        job.status == "completed"
                        and not job.expired
                        and job.expires_at is not None
                        and ts >= job.expires_at
                        and job.active_streams == 0
                    ):
                        job.expired = True
                        job.file_path = None
                        job.phase_label = "Temporary file expired — click Retry to fetch again"
                        if job.temp_dir is not None:
                            dirs_to_delete.append(job.temp_dir)
                            job.temp_dir = None
                        self._emit_job(session, job, force=True)
                if (
                    not session.jobs
                    and session.broker.client_count() == 0
                    and (ts - session.last_seen) >= IDLE_SESSION_TTL_SECONDS
                ):
                    del self._sessions[sid]
        for path in dirs_to_delete:
            remove_tree_quietly(path)

    def _run_worker(self) -> None:
        while True:
            session_id, job_id = self._work_queue.get()
            try:
                self._process_job(session_id, job_id)
            except Exception as exc:  # pragma: no cover - defensive guard
                temp_to_delete: Path | None = None
                with self._lock:
                    session = self._sessions.get(session_id)
                    job = session.jobs.get(job_id) if session else None
                    if session and job and job.status not in TERMINAL_STATUSES:
                        job.status = "failed"
                        job.error = clean_error_message(str(exc))
                        job.phase_label = "Failed"
                        job.speed = None
                        job.eta = None
                        job.completed_at = time.time()
                        temp_to_delete = job.temp_dir
                        job.temp_dir = None
                        job.file_path = None
                        self._emit_job(session, job, force=True)
                remove_tree_quietly(temp_to_delete)
            finally:
                self._work_queue.task_done()

    def _process_job(self, session_id: str, job_id: str) -> None:
        with self._lock:
            session = self._sessions.get(session_id)
            job = session.jobs.get(job_id) if session else None
            if not session or not job or job.status == "cancelled" or job.cancel_event.is_set():
                if session and job and job.status != "cancelled":
                    job.status = "cancelled"
                    job.phase_label = "Cancelled"
                    job.completed_at = time.time()
                    self._emit_job(session, job, force=True)
                return
            if yt_dlp is None:
                job.status = "failed"
                job.error = (
                    "yt-dlp is not installed in the server environment. "
                    "Install dependencies with: pip install -r backend/requirements.txt"
                )
                job.phase_label = "Missing yt-dlp"
                job.completed_at = time.time()
                self._emit_job(session, job, force=True)
                return
            job_dir = (self._temp_root / f"{session_id[:8]}_{job.id}_{uuid.uuid4().hex[:6]}").resolve()
            job.temp_dir = job_dir
            job.status = "resolving"
            job.started_at = time.time()
            job.phase_label = "Fetching video info…"
            self._emit_job(session, job, force=True)
            url = job.url
            quality = job.quality

        try:
            job_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            with self._lock:
                session = self._sessions.get(session_id)
                job = session.jobs.get(job_id) if session else None
                if session and job:
                    job.status = "failed"
                    job.error = f"Cannot create temporary folder: {exc}"
                    job.phase_label = "Storage error"
                    job.completed_at = time.time()
                    job.temp_dir = None
                    self._emit_job(session, job, force=True)
            return

        seen_files: list[str] = []
        logger = JobLogger()

        def progress_hook(data: dict[str, Any]) -> None:
            with self._lock:
                sess = self._sessions.get(session_id)
                current = sess.jobs.get(job_id) if sess else None
                if not sess or not current or current.cancel_event.is_set():
                    raise DownloadCancelled()
                status = data.get("status")
                info = data.get("info_dict") or {}
                if info.get("title") and not current.title:
                    current.title = info.get("title")
                if (info.get("uploader") or info.get("channel")) and not current.uploader:
                    current.uploader = info.get("uploader") or info.get("channel")
                if info.get("duration") and not current.duration:
                    current.duration = info.get("duration")
                thumb = safe_thumbnail_url(info.get("thumbnail"))
                if thumb and not current.thumbnail:
                    current.thumbnail = thumb
                w = int(info.get("width") or 0)
                h = int(info.get("height") or 0)
                if w and h and h > w:
                    current.is_short = True

                filename = data.get("filename")
                if filename and filename not in seen_files:
                    seen_files.append(filename)
                    current.stream_index = len(seen_files)

                vcodec = info.get("vcodec")
                acodec = info.get("acodec")
                if vcodec and vcodec != "none" and (not acodec or acodec == "none"):
                    stream_label = "Video"
                elif acodec and acodec != "none" and (not vcodec or vcodec == "none"):
                    stream_label = "Audio"
                else:
                    stream_label = "Media"

                if status == "downloading":
                    downloaded = int(data.get("downloaded_bytes") or 0)
                    total = data.get("total_bytes") or data.get("total_bytes_estimate")
                    total_int = int(total) if total else None
                    pct = (downloaded / total_int * 100.0) if total_int else current.progress
                    pct = max(0.0, min(100.0, pct))
                    stream_changed = current.stream_label != stream_label or current.status != "downloading"
                    current.status = "downloading"
                    current.progress = pct
                    current.downloaded_bytes = downloaded
                    current.total_bytes = total_int
                    current.speed = data.get("speed")
                    current.eta = data.get("eta")
                    current.stream_label = stream_label
                    current.phase_label = f"Preparing {stream_label.lower()}…"
                    self._emit_job(sess, current, force=stream_changed)
                elif status == "finished":
                    current.progress = 100.0
                    current.speed = None
                    current.eta = None
                    current.stream_label = stream_label
                    if filename:
                        current.filename = Path(filename).name
                    current.phase_label = f"{stream_label} ready"
                    self._emit_job(sess, current, force=True)

        def postprocessor_hook(data: dict[str, Any]) -> None:
            with self._lock:
                sess = self._sessions.get(session_id)
                current = sess.jobs.get(job_id) if sess else None
                if not sess or not current or current.cancel_event.is_set():
                    raise DownloadCancelled()
                status = data.get("status")
                pp_name = str(data.get("postprocessor") or "")
                if status in {"started", "processing"}:
                    current.status = "merging"
                    current.progress = 100.0
                    current.speed = None
                    current.eta = None
                    current.stream_label = "Merge"
                    if "Merger" in pp_name or "FFmpeg" in pp_name:
                        current.phase_label = "Merging audio & video…"
                    else:
                        current.phase_label = "Finalizing file…"
                    self._emit_job(sess, current, force=True)
                elif status == "finished":
                    info = data.get("info_dict") or {}
                    if info.get("filepath"):
                        current.filename = Path(str(info["filepath"])).name
                    self._emit_job(sess, current, force=True)

        opts = dict(yd.options(job_dir, quality))
        opts.update(
            {
                "overwrites": True,
                "quiet": True,
                "no_warnings": True,
                "noprogress": True,
                "color": "no_color",
                "logger": logger,
                "progress_hooks": [progress_hook],
                "postprocessor_hooks": [postprocessor_hook],
            }
        )

        keep_temp_dir = False
        try:
            with cookiefile_context(self._temp_root) as cookie_path:
                if cookie_path:
                    opts["cookiefile"] = cookie_path
                with yt_dlp.YoutubeDL(opts) as downloader:
                    info = downloader.extract_info(url, download=True)
                    if info is None:
                        raise RuntimeError("No downloadable video found.")
                    filepath = resolve_downloaded_filepath(info, downloader, job_dir)
                    if filepath is None or not filepath.is_file():
                        raise RuntimeError("Finished processing, but output file was not found.")
                    file_size = filepath.stat().st_size
                    with self._lock:
                        sess = self._sessions.get(session_id)
                        current = sess.jobs.get(job_id) if sess else None
                        if not sess or not current or current.cancel_event.is_set():
                            raise DownloadCancelled()
                        current.title = info.get("title") or current.title or url
                        current.uploader = info.get("uploader") or info.get("channel") or current.uploader
                        current.duration = info.get("duration") or current.duration
                        thumb = safe_thumbnail_url(info.get("thumbnail"))
                        if thumb:
                            current.thumbnail = thumb
                        w = int(info.get("width") or 0)
                        h = int(info.get("height") or 0)
                        if w and h and h > w:
                            current.is_short = True
                        current.file_path = filepath
                        current.filename = filepath.name
                        current.total_bytes = file_size
                        current.downloaded_bytes = file_size
                        current.progress = 100.0
                        current.speed = None
                        current.eta = None
                        now = time.time()
                        current.completed_at = now
                        current.expires_at = now + FILE_TTL_SECONDS
                        current.status = "completed"
                        current.phase_label = "Ready to save"
                        keep_temp_dir = True
                        self._emit_job(sess, current, force=True)
        except DownloadCancelled:
            with self._lock:
                sess = self._sessions.get(session_id)
                current = sess.jobs.get(job_id) if sess else None
                if sess and current:
                    current.status = "cancelled"
                    current.phase_label = "Cancelled"
                    current.speed = None
                    current.eta = None
                    current.completed_at = time.time()
                    current.temp_dir = None
                    current.file_path = None
                    self._emit_job(sess, current, force=True)
        except yt_dlp.utils.DownloadError as exc:
            with self._lock:
                sess = self._sessions.get(session_id)
                current = sess.jobs.get(job_id) if sess else None
                if sess and current:
                    if current.cancel_event.is_set():
                        current.status = "cancelled"
                        current.phase_label = "Cancelled"
                    else:
                        current.status = "failed"
                        current.error = logger.last_error or clean_error_message(str(exc))
                        current.phase_label = "Failed"
                    current.speed = None
                    current.eta = None
                    current.completed_at = time.time()
                    current.temp_dir = None
                    current.file_path = None
                    self._emit_job(sess, current, force=True)
        except Exception as exc:
            with self._lock:
                sess = self._sessions.get(session_id)
                current = sess.jobs.get(job_id) if sess else None
                if sess and current:
                    if current.cancel_event.is_set():
                        current.status = "cancelled"
                        current.phase_label = "Cancelled"
                    else:
                        current.status = "failed"
                        current.error = clean_error_message(str(exc))
                        current.phase_label = "Failed"
                    current.speed = None
                    current.eta = None
                    current.completed_at = time.time()
                    current.temp_dir = None
                    current.file_path = None
                    self._emit_job(sess, current, force=True)
        finally:
            if not keep_temp_dir:
                remove_tree_quietly(job_dir)


def parse_byte_range(header: str, file_size: int) -> tuple[int, int] | None:
    if file_size <= 0:
        return None
    match = RANGE_RE.fullmatch(header.strip())
    if not match:
        return None
    start_s, end_s = match.groups()
    if not start_s and not end_s:
        return None
    if not start_s:
        length = int(end_s)
        if length <= 0:
            return None
        return max(0, file_size - length), file_size - 1
    start = int(start_s)
    end = int(end_s) if end_s else file_size - 1
    if start >= file_size or end < start:
        return None
    return start, min(end, file_size - 1)


class PyVisServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        manager: DownloadManager,
        allowed_hosts: set[str] | None = None,
        allow_any_host: bool = False,
        allowed_origins: set[str] | None = None,
    ):
        self.manager = manager
        if allowed_hosts is None:
            env_hosts, env_any = build_default_allowed_hosts()
            self.allowed_hosts = LOOPBACK_HOSTS | env_hosts
            self.allow_any_host = allow_any_host or env_any
        else:
            self.allowed_hosts = LOOPBACK_HOSTS | {h.lower() for h in allowed_hosts}
            self.allow_any_host = allow_any_host
        self.allowed_origins = (
            build_default_allowed_origins()
            if allowed_origins is None
            else {normalize_origin(o) for o in allowed_origins if normalize_origin(o)}
        )
        super().__init__(server_address, RequestHandler)


class RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: PyVisServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _request_host(self) -> str | None:
        raw_host = (self.headers.get("Host") or "").strip()
        if not raw_host:
            return None
        parsed = urlparse(f"http://{raw_host}")
        return (parsed.hostname or "").lower() or None

    def _is_https_request(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if proto == "https":
            return True
        return self._request_host() in (self.server.allowed_hosts - LOOPBACK_HOSTS)

    def _check_host(self) -> bool:
        if self.server.allow_any_host:
            return True
        return self._request_host() in self.server.allowed_hosts

    def _is_explicit_cors_origin(self, origin: str) -> bool:
        norm = normalize_origin(origin)
        return any(origin_matches_pattern(norm, pat) for pat in self.server.allowed_origins)

    def _matched_cors_origin(self) -> str | None:
        raw_origin = (self.headers.get("Origin") or "").strip()
        if not raw_origin:
            return None
        if self._is_explicit_cors_origin(raw_origin):
            return raw_origin
        return None

    def _check_origin(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        if self._is_explicit_cors_origin(origin):
            return True
        parsed = urlparse(origin)
        origin_host = (parsed.hostname or "").lower()
        if not origin_host:
            return False
        origin_port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
        if origin_host in LOOPBACK_HOSTS:
            if parsed.scheme not in {"http", "https"}:
                return False
            return origin_port == self.server.server_address[1]
        if origin_host not in self.server.allowed_hosts and not self.server.allow_any_host:
            return False
        request_host = self._request_host()
        return (
            parsed.scheme == "https"
            and origin_port == 443
            and (origin_host == request_host or request_host in LOOPBACK_HOSTS)
        )

    def _send_cors_headers(self, preflight: bool = False) -> None:
        allowed_origin = self._matched_cors_origin()
        if not allowed_origin:
            return
        self.send_header("Access-Control-Allow-Origin", allowed_origin)
        self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Expose-Headers", "Content-Disposition, Content-Length")
        if preflight:
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, HEAD, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                f"Content-Type, {SESSION_HEADER_NAME}, ngrok-skip-browser-warning",
            )
            self.send_header("Access-Control-Max-Age", "600")

    def _get_session_id(self) -> tuple[str, bool, bool]:
        """Return (session_id, is_new, from_token)."""
        header_sid = (self.headers.get(SESSION_HEADER_NAME) or "").strip()
        if header_sid and SESSION_ID_RE.fullmatch(header_sid):
            return header_sid, False, True

        query_sid = parse_qs(urlparse(self.path).query).get("sid", [""])[0].strip()
        if query_sid and SESSION_ID_RE.fullmatch(query_sid):
            return query_sid, False, True

        raw_cookie = self.headers.get("Cookie")
        if raw_cookie:
            cookie = SimpleCookie()
            try:
                cookie.load(raw_cookie)
            except Exception:
                cookie = SimpleCookie()
            morsel = cookie.get(SESSION_COOKIE_NAME)
            if morsel and SESSION_ID_RE.fullmatch(morsel.value):
                return morsel.value, False, False

        return secrets.token_urlsafe(24), True, False

    def _send_session_cookie(self, session_id: str) -> None:
        cross_origin = self._matched_cors_origin() is not None
        is_https = self._is_https_request()
        same_site = "None" if (cross_origin and is_https) else "Lax"
        parts = [
            f"{SESSION_COOKIE_NAME}={session_id}",
            "Path=/",
            "HttpOnly",
            f"SameSite={same_site}",
            "Max-Age=2592000",
        ]
        if is_https or same_site == "None":
            parts.append("Secure")
        self.send_header("Set-Cookie", "; ".join(parts))

    def _send_json(
        self,
        payload: Any,
        status: int = HTTPStatus.OK,
        set_cookie_sid: str | None = None,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self._send_cors_headers()
        if set_cookie_sid:
            self._send_session_cookie(set_cookie_sid)
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length_str = self.headers.get("Content-Length") or "0"
        try:
            length = int(length_str)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header.") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValueError("Request body too large.")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError("Invalid JSON body.") from exc
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object.")
        return data

    def _serve_static(self, path: str, set_cookie_sid: str | None = None) -> bool:
        filename = STATIC_FILES.get(path)
        if not filename:
            return False
        file_path = FRONTEND_DIR / filename
        if not file_path.is_file():
            return False
        data = file_path.read_bytes()
        mime_type, _ = mimetypes.guess_type(str(file_path))
        if filename.endswith(".js"):
            mime_type = "text/javascript"
        elif filename.endswith(".svg"):
            mime_type = "image/svg+xml"
        content_type = f"{mime_type or 'application/octet-stream'}; charset=utf-8"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        if set_cookie_sid:
            self._send_session_cookie(set_cookie_sid)
        self.end_headers()
        self.wfile.write(data)
        return True

    def _serve_events(self, session_id: str, set_cookie_sid: str | None) -> None:
        broker = self.server.manager.get_broker(session_id)
        client_queue = broker.subscribe()
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self._send_cors_headers()
            if set_cookie_sid:
                self._send_session_cookie(set_cookie_sid)
            self.end_headers()

            snapshot = {
                "jobs": self.server.manager.list_jobs(session_id),
                "env": get_environment_info(),
            }
            initial = f"event: snapshot\ndata: {json.dumps(snapshot)}\n\n"
            self.wfile.write(initial.encode("utf-8"))
            self.wfile.flush()

            while True:
                try:
                    message = client_queue.get(timeout=15.0)
                except queue.Empty:
                    message = ": keep-alive\n\n"
                self.wfile.write(message.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return
        finally:
            broker.unsubscribe(client_queue)

    def _serve_download_file(self, session_id: str, job_id: str, head_only: bool = False) -> None:
        acquired = self.server.manager.acquire_file(session_id, job_id)
        if not acquired:
            self._send_json(
                {"error": "File is no longer available. Click Retry to prepare it again."},
                HTTPStatus.NOT_FOUND,
            )
            return
        file_path, filename, file_size, mime_type = acquired
        try:
            range_header = self.headers.get("Range")
            status = HTTPStatus.OK
            start, end = 0, file_size - 1
            if range_header:
                parsed = parse_byte_range(range_header, file_size)
                if parsed is None:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.send_header("Content-Length", "0")
                    self._send_cors_headers()
                    self.end_headers()
                    return
                start, end = parsed
                status = HTTPStatus.PARTIAL_CONTENT

            content_length = max(0, end - start + 1) if file_size > 0 else 0
            self.send_response(status)
            self.send_header("Content-Type", mime_type)
            self.send_header("Content-Disposition", make_content_disposition(filename))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(content_length))
            self._send_cors_headers()
            if status == HTTPStatus.PARTIAL_CONTENT:
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.end_headers()

            if head_only or content_length == 0:
                return

            with file_path.open("rb") as fh:
                fh.seek(start)
                remaining = content_length
                while remaining > 0:
                    chunk = fh.read(min(STREAM_CHUNK_BYTES, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return
        finally:
            self.server.manager.release_file(session_id, job_id, file_path)

    def do_OPTIONS(self) -> None:
        if not self._check_host():
            self.send_response(HTTPStatus.FORBIDDEN)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self._matched_cors_origin() is None:
            self.send_response(HTTPStatus.FORBIDDEN)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers(preflight=True)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:
        if not self._check_host():
            self.send_response(HTTPStatus.FORBIDDEN)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        path = urlparse(self.path).path
        file_match = re.fullmatch(r"/api/downloads/([a-f0-9]+)/file", path)
        if file_match:
            session_id, _, _ = self._get_session_id()
            self._serve_download_file(session_id, file_match.group(1), head_only=True)
            return
        if path in {"/", "/health"}:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(HTTPStatus.NOT_FOUND)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        if not self._check_host():
            self._send_json({"error": "Forbidden host."}, HTTPStatus.FORBIDDEN)
            return
        path = urlparse(self.path).path
        if path == "/health":
            self._send_json({"status": "ok", "service": "pyvis-backend", "env": get_environment_info()})
            return

        session_id, is_new, from_token = self._get_session_id()
        set_cookie = session_id if (is_new and not from_token) else None
        cross_origin = self._matched_cors_origin() is not None

        if path == "/api/config":
            expose_sid = session_id if (cross_origin or from_token) else None
            self._send_json(get_config_payload(session_id=expose_sid), set_cookie_sid=set_cookie)
            return
        if path == "/api/downloads":
            self._send_json({"jobs": self.server.manager.list_jobs(session_id)}, set_cookie_sid=set_cookie)
            return
        if path == "/api/events":
            self._serve_events(session_id, set_cookie)
            return
        file_match = re.fullmatch(r"/api/downloads/([a-f0-9]+)/file", path)
        if file_match:
            self._serve_download_file(session_id, file_match.group(1), head_only=False)
            return
        if path in STATIC_FILES:
            if self._serve_static(path, set_cookie_sid=set_cookie if path in {"/", "/index.html"} else None):
                return
            if path == "/":
                self._send_json({"service": "pyvis-backend", "status": "ok"})
                return
        self._send_json({"error": "Not found."}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if not self._check_host() or not self._check_origin():
            self._send_json({"error": "Forbidden."}, HTTPStatus.FORBIDDEN)
            return
        path = urlparse(self.path).path
        session_id, is_new, from_token = self._get_session_id()
        set_cookie = session_id if (is_new and not from_token) else None

        if path == "/api/inspect":
            try:
                body = self._read_json()
                raw_url = str(body.get("url") or "").strip()
                if not raw_url:
                    raise ValueError("Paste a YouTube video, Shorts, or youtu.be link.")
                video = inspect_url(raw_url)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST, set_cookie_sid=set_cookie)
                return
            except RuntimeError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_GATEWAY, set_cookie_sid=set_cookie)
                return
            self._send_json({"video": video}, set_cookie_sid=set_cookie)
            return

        if path == "/api/downloads":
            try:
                body = self._read_json()
                raw_urls = body.get("urls")
                if not isinstance(raw_urls, list) or not raw_urls:
                    raise ValueError("Provide at least one YouTube link.")
                if len(raw_urls) > MAX_BATCH_URLS:
                    raise ValueError(f"Please queue at most {MAX_BATCH_URLS} links at a time.")
                quality = str(body.get("quality") or "best")
                previews = body.get("previews") if isinstance(body.get("previews"), dict) else None
                created, invalid, duplicates = self.server.manager.enqueue_batch(
                    session_id=session_id,
                    raw_urls=raw_urls,
                    quality=quality,
                    previews=previews,
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST, set_cookie_sid=set_cookie)
                return
            if not created:
                self._send_json(
                    {
                        "error": invalid[0]["error"] if invalid else "No valid YouTube links found.",
                        "invalid": invalid,
                        "duplicates": duplicates,
                    },
                    HTTPStatus.BAD_REQUEST,
                    set_cookie_sid=set_cookie,
                )
                return
            self._send_json(
                {"jobs": created, "invalid": invalid, "duplicates": duplicates},
                HTTPStatus.CREATED,
                set_cookie_sid=set_cookie,
            )
            return

        if path == "/api/downloads/clear":
            removed = self.server.manager.clear_finished(session_id)
            self._send_json({"removed": removed}, set_cookie_sid=set_cookie)
            return

        cancel_match = re.fullmatch(r"/api/downloads/([a-f0-9]+)/cancel", path)
        if cancel_match:
            job = self.server.manager.cancel_job(session_id, cancel_match.group(1))
            if not job:
                self._send_json({"error": "Download not found."}, HTTPStatus.NOT_FOUND, set_cookie_sid=set_cookie)
                return
            self._send_json({"job": job}, set_cookie_sid=set_cookie)
            return

        retry_match = re.fullmatch(r"/api/downloads/([a-f0-9]+)/retry", path)
        if retry_match:
            job = self.server.manager.retry_job(session_id, retry_match.group(1))
            if not job:
                self._send_json({"error": "Download not found."}, HTTPStatus.NOT_FOUND, set_cookie_sid=set_cookie)
                return
            self._send_json({"job": job}, set_cookie_sid=set_cookie)
            return

        self._send_json({"error": "Not found."}, HTTPStatus.NOT_FOUND, set_cookie_sid=set_cookie)

    def do_DELETE(self) -> None:
        if not self._check_host() or not self._check_origin():
            self._send_json({"error": "Forbidden."}, HTTPStatus.FORBIDDEN)
            return
        path = urlparse(self.path).path
        session_id, is_new, from_token = self._get_session_id()
        set_cookie = session_id if (is_new and not from_token) else None

        remove_match = re.fullmatch(r"/api/downloads/([a-f0-9]+)", path)
        if remove_match:
            removed = self.server.manager.remove_job(session_id, remove_match.group(1))
            if not removed:
                self._send_json({"error": "Download not found."}, HTTPStatus.NOT_FOUND, set_cookie_sid=set_cookie)
                return
            self._send_json({"removed": remove_match.group(1)}, set_cookie_sid=set_cookie)
            return
        self._send_json({"error": "Not found."}, HTTPStatus.NOT_FOUND, set_cookie_sid=set_cookie)


def main() -> int:
    default_host = os.environ.get("HOST", "127.0.0.1")
    default_port = int(os.environ.get("PORT", "8765"))
    parser = argparse.ArgumentParser(description="Run the PyVis YouTube Downloader backend server.")
    parser.add_argument("--host", default=default_host, help="Bind address (default HOST env or 127.0.0.1).")
    parser.add_argument("--port", type=int, default=default_port, help="Port to listen on (default PORT env or 8765).")
    parser.add_argument("--allow-host", action="append", default=[], help="Additional Host header to accept (repeatable).")
    parser.add_argument("--allow-origin", action="append", default=[], help="Additional CORS Origin to allow (repeatable).")
    parser.add_argument("--open", action="store_true", help="Open the UI in your default browser.")
    args = parser.parse_args()

    allowed_hosts, allow_any_host = build_default_allowed_hosts()
    for h in args.allow_host:
        if h.strip() == "*":
            allow_any_host = True
        elif h.strip():
            parsed = urlparse(h if "://" in h else f"http://{h}")
            if parsed.hostname:
                allowed_hosts.add(parsed.hostname.lower())

    allowed_origins = build_default_allowed_origins()
    for o in args.allow_origin:
        norm = normalize_origin(o)
        if norm:
            allowed_origins.add(norm)

    manager = DownloadManager()
    try:
        server = PyVisServer(
            (args.host, args.port),
            manager,
            allowed_hosts=allowed_hosts,
            allow_any_host=allow_any_host,
            allowed_origins=allowed_origins,
        )
    except OSError as exc:
        manager.cleanup_temp_root()
        print(f"Could not start server on http://{args.host}:{args.port} — {exc}", file=sys.stderr)
        return 1

    host, port = server.server_address[:2]
    url = f"http://{host}:{port}"
    print(f"PyVis backend (multi-user) running at {url}", flush=True)
    if allowed_origins:
        print(f"Allowed CORS origins: {', '.join(sorted(allowed_origins))}", flush=True)
    print(f"yt-dlp cookies configured: {'yes' if load_cookie_bytes() else 'no'}", flush=True)
    if yt_dlp is None:
        print(
            "Note: yt-dlp is not installed in this Python interpreter. "
            "Start with: .venv/bin/python backend/server.py",
            file=sys.stderr,
            flush=True,
        )
    if args.open:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
        manager.cleanup_temp_root()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

