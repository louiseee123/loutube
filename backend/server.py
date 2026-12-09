"""
TubeSaver local / self-hosted server (FastAPI).

Serves the website in ../web plus the API on one port:

    python -m uvicorn server:app --host 0.0.0.0 --port 8000

Use this when you want the full experience (local MP3 transcoding, yt-dlp engine
with cookies, progress streaming). The Vercel deployment runs the same logic
through api/index.py in direct-link mode.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import core

app = FastAPI(title="TubeSaver API", docs_url="/api/docs", openapi_url="/api/openapi.json")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
core.start_janitor()


class InfoRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    url: str
    mode: str = "video"
    resolution: str = "720"
    engine: str = "direct"


class DirectRequest(DownloadRequest):
    pass


def _handle(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except core.ApiError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc


@app.get("/api/health")
def health():
    return core.health()


@app.post("/api/info")
def get_info(req: InfoRequest):
    return _handle(core.info, req.url)


@app.get("/api/rich/{video_id}")
def get_rich(video_id: str):
    return core.rich(video_id)


@app.get("/api/stream")
def stream_proxy(u: str, name: str = "video", range: Optional[str] = None):
    """Same-origin media relay (mirror of the serverless route)."""
    try:
        status, headers, body = core.stream(u, range)
    except core.ApiError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    headers["Content-Disposition"] = f'attachment; filename="{name}"'
    return StreamingResponse(body, status_code=status, headers=headers)


@app.get("/api/thumbnail/{video_id}")
def get_thumbnail(video_id: str):
    content, mime = _handle(core.thumbnail, video_id)
    return Response(content=content, media_type=mime, headers={"Cache-Control": "public, max-age=86400"})


@app.post("/api/direct")
def post_direct(req: DirectRequest):
    """One-shot resolve -> hand the browser a ready media URL (no server disk)."""
    return _handle(core.direct, req.url, req.mode, req.resolution)


@app.post("/api/download")
def post_download(req: DownloadRequest):
    return _handle(core.start_job, req.url, req.mode, req.resolution, req.engine)


@app.get("/api/progress/{job_id}")
def get_progress(job_id: str):
    return _handle(core.job_progress, job_id)


@app.get("/api/preview/{job_id}")
def preview_file(job_id: str):
    job = _handle(core.job_file, job_id)
    path = job["path"]
    mime = "audio/mpeg" if path.lower().endswith(".mp3") else "video/mp4"
    return FileResponse(path=path, media_type=mime, headers={"Content-Disposition": "inline"})


@app.get("/api/file/{job_id}")
def get_file(job_id: str, background_tasks: BackgroundTasks):
    job = _handle(core.job_file, job_id)
    path = job["path"]
    lower = path.lower()
    if lower.endswith(".mp3"):
        mime = "audio/mpeg"
    elif lower.endswith((".m4a", ".opus", ".ogg")):
        mime = "audio/mp4"
    else:
        mime = "video/mp4"
    background_tasks.add_task(core.cleanup_path, Path(path))
    return FileResponse(path=path, filename=job.get("filename") or Path(path).name, media_type=mime)


@app.post("/api/cookies")
async def upload_cookies(file: UploadFile = File(...)):
    raw = await file.read()
    if b"# Netscape HTTP Cookie File" not in raw[:200] and b"youtube.com" not in raw:
        raise HTTPException(status_code=400, detail="That does not look like a Netscape cookies.txt file.")
    core.COOKIES_FILE.write_bytes(raw)
    return {"ok": True, "bytes": len(raw)}


@app.delete("/api/cookies")
def delete_cookies():
    core.cleanup_path(core.COOKIES_FILE)
    return {"ok": True}


if core.WEB_DIR.exists():
    app.mount("/", StaticFiles(directory=str(core.WEB_DIR), html=True), name="website")
