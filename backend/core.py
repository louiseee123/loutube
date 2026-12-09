"""
Shared TubeSaver logic.

Pure Python (no web framework) so the same code powers:
  * the local FastAPI server (server.py)
  * the Vercel serverless function (api/index.py, Flask)

Two download strategies:

"direct"  - ask a public YouTube edge resolver for a ready media URL and hand it
            straight to the browser. No server disk, no polling, works on
            serverless. The browser fetches from the resolver with its own IP,
            which avoids the `HTTP Error 403: Forbidden` datacenter block.

"yt-dlp"  - local download with optional cookies (needs a writable disk, so it
            runs only on the FastAPI/local server).
"""

from __future__ import annotations

import os
import re
import time
import uuid
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, Optional, Tuple

from curl_cffi import requests as creq

try:  # optional on serverless installs
    import yt_dlp

    YTDLP_VERSION = yt_dlp.version.__version__
except Exception:  # pragma: no cover
    yt_dlp = None
    YTDLP_VERSION = None

try:
    import imageio_ffmpeg

    FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:  # pragma: no cover
    FFMPEG_PATH = shutil.which("ffmpeg")

BASE_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = Path(os.environ.get("TUBESAVER_DOWNLOAD_DIR", BASE_DIR / "downloads"))
COOKIES_FILE = BASE_DIR / "cookies.txt"
DENO_BIN = BASE_DIR / "bin" / "deno"
WEB_DIR = BASE_DIR.parent / "web"

RESOLVER_BASES = [
    os.environ.get("TUBESAVER_RESOLVER", "https://p.savenow.to"),
    "https://loader.to",
]
RESOLVER_HEADERS = {
    "Referer": "https://en.loader.to/",
    "Origin": "https://en.loader.to",
    "Accept": "application/json, text/plain, */*",
}

RESOLUTION_MAP = {"1080": "1080", "720": "720", "480": "480", "360": "360", "4k": "4k", "8k": "8k"}

VIDEO_ID_RE = re.compile(r"(?:v=|/shorts/|/embed/|youtu\.be/|/live/|/v/)([A-Za-z0-9_-]{11})")
YOUTUBE_REGEX = re.compile(
    r"^(https?://)?(www\.|m\.|music\.)?(youtube\.com|youtu\.be)/.+$", re.IGNORECASE
)


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status
        self.message = message


# --------------------------------------------------------------------------- #
# generic helpers
# --------------------------------------------------------------------------- #
def cleanup_path(path: Path) -> None:
    try:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            path.unlink(missing_ok=True)
    except Exception:
        pass


def format_duration(seconds) -> str:
    if not seconds:
        return "0:00"
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def format_views(views) -> str:
    if not views:
        return ""
    if views >= 1_000_000:
        return f"{views / 1_000_000:.1f}M views"
    if views >= 1_000:
        return f"{views / 1_000:.1f}K views"
    return f"{views} views"


def sanitize(name: str, fallback: str = "video") -> str:
    name = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return (name or fallback)[:120]


def extract_video_id(url: str) -> Optional[str]:
    if not url:
        return None
    m = VIDEO_ID_RE.search(url)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", url.strip()):
        return url.strip()
    return None


def validate_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        raise ApiError("Paste a YouTube link first.")
    if extract_video_id(url) is None and not YOUTUBE_REGEX.match(url):
        raise ApiError(
            "That does not look like a YouTube link. Try youtube.com/watch?v=... or youtu.be/..."
        )
    return url


def has_cookies() -> bool:
    return COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 0


def ydl_base_opts() -> Dict:
    opts: Dict = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "retries": 3,
        "socket_timeout": 25,
        "nocheckcertificate": True,
    }
    if FFMPEG_PATH:
        opts["ffmpeg_location"] = FFMPEG_PATH
    if DENO_BIN.exists():
        opts["js_runtimes"] = {"deno": {"path": str(DENO_BIN)}}
    if has_cookies():
        opts["cookiefile"] = str(COOKIES_FILE)
    return opts


# --------------------------------------------------------------------------- #
# metadata
# --------------------------------------------------------------------------- #
INFO_CACHE: Dict[str, Dict] = {}


def oembed_metadata(url: str) -> Dict:
    try:
        r = creq.get(
            "https://www.youtube.com/oembed",
            params={"url": url, "format": "json"},
            impersonate="chrome",
            timeout=10,
        )
        if r.status_code == 200:
            d = r.json()
            return {
                "title": d.get("title"),
                "channel": d.get("author_name"),
                "thumbnail": d.get("thumbnail_url"),
            }
    except Exception:
        pass
    return {}


def ytdlp_metadata(url: str) -> Dict:
    if yt_dlp is None:
        raise ApiError("yt-dlp is not installed on this server.", 501)
    with yt_dlp.YoutubeDL({**ydl_base_opts(), "skip_download": True}) as ydl:
        info = ydl.extract_info(url, download=False)
    heights = set()
    for f in info.get("formats") or []:
        h, vcodec = f.get("height"), f.get("vcodec")
        if h and vcodec and vcodec != "none":
            for step in (1080, 720, 480, 360):
                if h >= step:
                    heights.add(step)
                    break
    return {
        "id": info.get("id"),
        "title": info.get("title") or "Untitled video",
        "channel": info.get("uploader") or info.get("channel") or "YouTube",
        "duration": format_duration(info.get("duration")),
        "views": format_views(info.get("view_count")),
        "thumbnail": info.get("thumbnail") or f"https://i.ytimg.com/vi/{info.get('id')}/hqdefault.jpg",
        "resolutions": [str(x) for x in sorted(heights, reverse=True)] or ["1080", "720", "480", "360"],
        "source": "yt-dlp",
    }


def info(url: str) -> Dict:
    """Fast metadata (oEmbed). Never blocks on yt-dlp."""
    url = validate_url(url)
    vid = extract_video_id(url)
    cache_key = vid or url
    cached = INFO_CACHE.get(cache_key)
    if cached and cached.get("source") == "yt-dlp":
        return {k: v for k, v in cached.items() if not k.startswith("_")}

    meta = oembed_metadata(url)
    if not meta.get("title"):
        try:
            executor = ThreadPoolExecutor(max_workers=1)
            data = executor.submit(ytdlp_metadata, url).result(timeout=20)
            executor.shutdown(wait=False, cancel_futures=True)
        except ApiError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ApiError(f"Could not read that video: {str(exc)[:300]}") from exc
        data["_ts"] = time.time()
        INFO_CACHE[cache_key] = data
        return {k: v for k, v in data.items() if not k.startswith("_")}

    data = {
        "id": vid,
        "title": meta.get("title"),
        "channel": meta.get("channel") or "YouTube",
        "thumbnail": meta.get("thumbnail") or (f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else ""),
        "duration": "",
        "views": "",
        "resolutions": ["1080", "720", "480", "360"],
        "source": "oembed",
    }
    data["_ts"] = time.time()
    INFO_CACHE[cache_key] = data
    return data


def rich(video_id: str) -> Dict:
    """Optional slow metadata: duration, views, true resolutions."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id or ""):
        raise ApiError("Invalid video id.")
    cached = INFO_CACHE.get(video_id)
    if cached and cached.get("source") == "yt-dlp":
        return {k: v for k, v in cached.items() if not k.startswith("_")}
    try:
        executor = ThreadPoolExecutor(max_workers=1)
        data = executor.submit(ytdlp_metadata, f"https://www.youtube.com/watch?v={video_id}").result(timeout=25)
        executor.shutdown(wait=False, cancel_futures=True)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:200]}
    data["_ts"] = time.time()
    INFO_CACHE[video_id] = data
    return {k: v for k, v in data.items() if not k.startswith("_")}


def thumbnail(video_id: str) -> Tuple[bytes, str]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id or ""):
        raise ApiError("Invalid video id.")
    for name in ("maxresdefault", "sddefault", "hqdefault"):
        try:
            r = creq.get(f"https://i.ytimg.com/vi/{video_id}/{name}.jpg", impersonate="chrome", timeout=10)
            if r.status_code == 200 and len(r.content) > 2000:
                return r.content, "image/jpeg"
        except Exception:
            continue
    raise ApiError("Thumbnail unavailable.", 404)


# --------------------------------------------------------------------------- #
# resolver (direct engine)
# --------------------------------------------------------------------------- #
def resolver_create_job(url: str, fmt: str) -> Dict:
    last_err: Optional[str] = None
    for attempt in range(2):
        base = RESOLVER_BASES[attempt % len(RESOLVER_BASES)]
        try:
            r = creq.get(
                f"{base}/ajax/download.php",
                params={"format": fmt, "url": url},
                headers=RESOLVER_HEADERS,
                impersonate="chrome",
                timeout=30,
            )
            if r.status_code != 200:
                last_err = f"resolver HTTP {r.status_code}"
                continue
            payload = r.json()
            if not payload.get("id"):
                last_err = payload.get("text") or payload.get("message") or "resolver rejected the link"
                continue
            return payload
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)[:200]
    raise ApiError(last_err or "The download resolver is unreachable.", 502)


def resolver_wait(remote_id: str, timeout: float = 90.0) -> Dict:
    deadline = time.time() + timeout
    last: Dict = {}
    while time.time() < deadline:
        time.sleep(1.0)
        try:
            r = creq.get(
                f"{RESOLVER_BASES[0]}/ajax/progress.php",
                params={"id": remote_id},
                headers=RESOLVER_HEADERS,
                impersonate="chrome",
                timeout=15,
            )
            last = r.json()
        except Exception as exc:  # noqa: BLE001
            last = {"message": str(exc)[:150]}
            continue
        if last.get("download_url"):
            return last
    return last


MEDIA_MAGIC = (b"\x00\x00\x00", b"ID3", b"\x1aE\xdf\xa3", b"OggS", b"RIFF")


def is_media_url(candidate: str) -> bool:
    """A resolver URL is only usable if it actually streams media, not its queue page."""
    if not candidate:
        return False
    try:
        r = creq.get(candidate, impersonate="chrome", stream=True, timeout=25)
        ctype = (r.headers.get("content-type") or "").lower()
        chunk = b""
        for piece in r.iter_content(2048):
            chunk = piece or b""
            break
        try:
            r.close()
        except Exception:
            pass
        if ctype.startswith(("video/", "audio/", "application/octet-stream")):
            return True
        return any(chunk.startswith(m) for m in MEDIA_MAGIC) and not chunk.lstrip()[:1] == b"<"
    except Exception:
        return False


def direct(url: str, mode: str = "video", resolution: str = "720") -> Dict:
    """Resolve a ready-to-download media URL in one call (serverless friendly)."""
    url = validate_url(url)
    if mode == "audio":
        fmt, ext = "mp3", "mp3"
    else:
        fmt = RESOLUTION_MAP.get(str(resolution).lower(), "720")
        ext = "mp4"

    created = resolver_create_job(url, fmt)
    remote_id = created["id"]
    title = created.get("title") or "YouTube video"
    full_format = created.get("full_format") or fmt

    # Never trust the create response: its "url" may be the queue page.
    # Poll until the resolver hands back a URL that really streams media.
    ready: Dict = {}
    file_url = ""
    deadline = time.time() + 80
    while time.time() < deadline:
        ready = resolver_wait(remote_id, timeout=12) or {}
        candidate = ready.get("download_url") or ready.get("url") or ""
        full_format = ready.get("full_format") or full_format
        finished = str(ready.get("success") or "") in ("1", "true", "True", "yes") and float(
            ready.get("progress") or 0
        ) >= 1000
        if candidate and finished:
            # The link is meant for the end user's browser (it fingerprints the
            # server-side probe), so a finished job is enough - the byte check is
            # only a fast path for resolvers that answer with the file directly.
            file_url = candidate
            break
        ready_urls = ready.get("urls") or []
        for alt in ready_urls if isinstance(ready_urls, list) else []:
            alt_url = alt if isinstance(alt, str) else (alt or {}).get("url")
            if alt_url:
                file_url = alt_url
                break
        if file_url:
            break
        if candidate and is_media_url(candidate):
            file_url = candidate
            break

    quality = ""
    qs = re.findall(r"(\d{3,4}p)", full_format or "")
    if qs:
        quality = qs[-1]
    elif ext == "mp3":
        quality = "audio"

    filename = f"{sanitize(title)}{f' [{quality}]' if quality else ''}.{ext}"

    if not file_url:
        raise ApiError(
            "YouTube is taking too long to prepare this video. Try again, or pick a lower quality.",
            504,
        )

    duration = ""
    try:
        secs = ready.get("video_duration") or created.get("video_duration")
        if secs:
            duration = format_duration(float(secs))
    except Exception:
        duration = ""

    return {
        "job_id": "direct",
        "status": "ready",
        "filename": filename,
        "format_label": full_format,
        "quality": quality,
        "ext": ext,
        "url": file_url,
        "urls": [file_url],
        "title": title or ready.get("title"),
        "duration": duration,
        "thumbnail": created.get("thumbnail_url") or ready.get("thumbnail_url"),
        "mode": mode,
        "engine": "direct",
    }


# --------------------------------------------------------------------------- #
# local job pipeline (FastAPI / local server only)
# --------------------------------------------------------------------------- #
JOBS: Dict[str, Dict] = {}
JOBS_LOCK = threading.Lock()
JOB_TTL = 30 * 60


def job_update(job_id: str, **kw) -> None:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job:
            job.update(kw)
            job["updated"] = time.time()


def run_resolver_job(job_id: str, url: str, fmt: str, ext: str) -> None:
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    target = DOWNLOAD_DIR / f"{job_id}.{ext}"
    try:
        job_update(job_id, status="working", stage="preparing", progress=4)
        created = resolver_create_job(url, fmt)
        remote_id = created["id"]
        title = created.get("title") or "YouTube video"
        full_format = created.get("full_format") or fmt
        job_update(job_id, title=title, format_label=full_format, thumbnail=created.get("thumbnail_url"))

        ready = resolver_wait(remote_id, timeout=180)
        file_url = ready.get("download_url") or ready.get("url")
        full_format = ready.get("full_format") or full_format
        if not file_url:
            raise ApiError(ready.get("text") or "YouTube is taking too long to prepare this video.", 504)

        job_update(job_id, stage="transferring", progress=62)
        resp = creq.get(file_url, impersonate="chrome", timeout=600, stream=True)
        if resp.status_code != 200:
            raise ApiError(f"media transfer failed (HTTP {resp.status_code})", 502)
        total = int(resp.headers.get("Content-Length") or 0)
        got = 0
        with open(target, "wb") as fh:
            for chunk in resp.iter_content(512 * 1024):
                if not chunk:
                    continue
                fh.write(chunk)
                got += len(chunk)
                if total:
                    job_update(job_id, progress=round(62 + (got / total) * 37, 1))
                else:
                    job_update(job_id, progress=min(98.0, 62 + got / (8 * 1024 * 1024)))

        if not target.exists() or target.stat().st_size < 10_000:
            raise ApiError("The downloaded file came back empty.", 502)

        quality = ""
        qs = re.findall(r"(\d{3,4}p)", full_format or "")
        quality = qs[-1] if qs else ("audio" if ext == "mp3" else "")
        job_update(
            job_id,
            status="ready",
            stage="done",
            progress=100,
            size=target.stat().st_size,
            filename=f"{sanitize(title)}{f' [{quality}]' if quality else ''}.{ext}",
            path=str(target),
        )
    except Exception as exc:  # noqa: BLE001
        cleanup_path(target)
        job_update(job_id, status="error", progress=0, error=str(exc)[:400])


def run_ytdlp_job(job_id: str, url: str, mode: str, resolution: str) -> None:
    outdir = DOWNLOAD_DIR / job_id
    outdir.mkdir(parents=True, exist_ok=True)
    try:
        if yt_dlp is None:
            raise ApiError("yt-dlp is not installed on this server.", 501)
        job_update(job_id, status="working", stage="starting", progress=5)

        def hook(d):
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes") or 0
                pct = (done / total * 90) if total else 10
                job_update(job_id, progress=round(min(95.0, 5 + pct), 1), stage="downloading")
            elif d.get("status") == "finished":
                job_update(job_id, progress=95, stage="processing")

        opts = {**ydl_base_opts(), "outtmpl": str(outdir / "%(title).80s.%(ext)s"), "progress_hooks": [hook]}
        if mode == "audio":
            opts["format"] = "bestaudio/best"
            if FFMPEG_PATH:
                opts["postprocessors"] = [
                    {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
                ]
        else:
            res = resolution if str(resolution).isdigit() else "720"
            opts["format"] = (
                f"bestvideo[height<={res}][ext=mp4]+bestaudio[ext=m4a]/"
                f"best[height<={res}][ext=mp4]/best[height<={res}]/best"
            )
            opts["merge_output_format"] = "mp4"

        with yt_dlp.YoutubeDL(opts) as ydl:
            meta = ydl.extract_info(url, download=True)

        files = [f for f in outdir.iterdir() if f.is_file()]
        if not files:
            raise ApiError("Output media file was not created.", 502)
        target = max(files, key=lambda p: p.stat().st_size)
        ext = target.suffix.lstrip(".").lower() or "mp4"
        title = meta.get("title") if isinstance(meta, dict) else None
        job_update(
            job_id,
            status="ready",
            stage="done",
            progress=100,
            size=target.stat().st_size,
            filename=f"{sanitize(title or 'YouTube video')}.{ext}",
            path=str(target),
        )
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if "403" in msg:
            msg = (
                "YouTube refused the media stream (HTTP 403) from this server's IP. "
                "Switch to the Direct engine, or add cookies.txt in Settings."
            )
        cleanup_path(outdir)
        job_update(job_id, status="error", progress=0, error=msg[:400])


def start_job(url: str, mode: str, resolution: str, engine: str) -> Dict:
    url = validate_url(url)
    job_id = uuid.uuid4().hex
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "queued",
            "stage": "queued",
            "progress": 0,
            "created": time.time(),
            "updated": time.time(),
            "engine": engine,
        }
    if engine == "yt-dlp":
        threading.Thread(target=run_ytdlp_job, args=(job_id, url, mode, resolution), daemon=True).start()
    else:
        if mode == "audio":
            fmt, ext = "mp3", "mp3"
        else:
            fmt = RESOLUTION_MAP.get(str(resolution).lower(), "720")
            ext = "mp4"
        threading.Thread(target=run_resolver_job, args=(job_id, url, fmt, ext), daemon=True).start()
    return {"job_id": job_id, "engine": engine}


def job_progress(job_id: str) -> Dict:
    with JOBS_LOCK:
        job = dict(JOBS.get(job_id) or {})
    if not job:
        raise ApiError("Job not found or expired.", 404)
    job.pop("path", None)
    return job


def job_file(job_id: str) -> Dict:
    with JOBS_LOCK:
        job = dict(JOBS.get(job_id) or {})
    if job.get("status") != "ready" or not job.get("path") or not Path(job["path"]).exists():
        raise ApiError("File is not ready.", 404)
    return job


def health() -> Dict:
    return {
        "status": "ok",
        "ffmpeg": bool(FFMPEG_PATH),
        "cookies": has_cookies(),
        "yt_dlp": YTDLP_VERSION,
        "serverless": not bool(FFMPEG_PATH),
    }


# --------------------------------------------------------------------------- #
# proxy dispatch (one endpoint for serverless hosts)
# --------------------------------------------------------------------------- #
def dispatch(op: str, payload: Optional[Dict] = None) -> Tuple[str, object]:
    """Returns (kind, data) where kind is 'json', 'bytes' or 'file'."""
    payload = payload or {}
    try:
        if op in ("health", ""):
            return "json", health()
        if op == "info":
            return "json", info(payload.get("url", ""))
        if op == "rich":
            return "json", rich(payload.get("id", ""))
        if op == "direct":
            return "json", direct(
                payload.get("url", ""),
                payload.get("mode", "video"),
                payload.get("resolution", "720"),
            )
        if op == "download":
            return "json", start_job(
                payload.get("url", ""),
                payload.get("mode", "video"),
                payload.get("resolution", "720"),
                payload.get("engine", "direct"),
            )
        if op == "progress":
            return "json", job_progress(payload.get("id", ""))
        if op == "thumbnail":
            content, mime = thumbnail(payload.get("id", ""))
            return "bytes", (content, mime)
        if op == "stream":
            return "stream", stream(payload.get("url", ""), payload.get("range"))
        raise ApiError(f"Unknown operation '{op}'.", 404)
    except ApiError as exc:
        return "json", (exc.status, {"detail": exc.message})
    except Exception as exc:  # noqa: BLE001
        return "json", (500, {"detail": str(exc)[:400]})


_threads_started = False


def start_janitor() -> None:
    global _threads_started
    if _threads_started:
        return
    _threads_started = True

    def _loop() -> None:
        while True:
            time.sleep(300)
            now = time.time()
            with JOBS_LOCK:
                stale = [jid for jid, j in JOBS.items() if now - j.get("updated", now) > JOB_TTL]
                for jid in stale:
                    path = JOBS[jid].get("path")
                    if path:
                        cleanup_path(Path(path))
                    JOBS.pop(jid, None)

    threading.Thread(target=_loop, daemon=True).start()

# --------------------------------------------------------------------------- #
# same-origin streaming (serverless friendly, no disk)
# --------------------------------------------------------------------------- #
ALLOWED_STREAM_HOSTS = ("savenow.to", "loader.to")


def stream(url: str, range_header: str | None = None):
    """Open the resolved media URL and hand back a byte stream + headers.

    Rendering it through our own origin means the browser never sees the
    resolver's interstitial pages, and the download arrives with a real filename.
    """
    from urllib.parse import urlparse

    host = (urlparse(url or "").hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in ALLOWED_STREAM_HOSTS):
        raise ApiError("That media host is not allowed.", 400)

    headers = {"Referer": "https://en.loader.to/"}
    if range_header:
        headers["Range"] = range_header
    try:
        resp = creq.get(url, impersonate="chrome", stream=True, timeout=120, headers=headers)
    except Exception as exc:  # noqa: BLE001
        raise ApiError(f"Could not reach the media host: {str(exc)[:120]}", 502) from exc

    ctype = (resp.headers.get("content-type") or "").lower()
    if not ctype.startswith(("video/", "audio/", "application/octet-stream")):
        try:
            resp.close()
        except Exception:
            pass
        raise ApiError("The media host returned a web page instead of a file. Please try again.", 502)

    out_headers = {
        "Content-Type": resp.headers.get("content-type") or "application/octet-stream",
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }
    for key in ("content-length", "content-range"):
        if resp.headers.get(key):
            out_headers[key.title()] = resp.headers[key]

    def generate():
        try:
            for chunk in resp.iter_content(256 * 1024):
                if chunk:
                    yield chunk
        finally:
            try:
                resp.close()
            except Exception:
                pass

    return resp.status_code, out_headers, generate()
