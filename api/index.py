"""
Vercel serverless entrypoint for TubeSaver.

Flask app = /api/* JSON endpoints + the static website in web/.
Downloads use the "direct" engine: resolve a ready media URL server-side and let
the browser fetch the bytes itself (no writable disk, no long request).

Adds nothing to the front end - it calls the same /api/* paths as the local server.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from flask import Flask, Response, jsonify, request, send_from_directory  # noqa: E402

import core  # noqa: E402

WEB_DIR = ROOT / "web"

app = Flask(__name__, static_folder=None)


def _send(path: str, status: int = 200, mimetype: str | None = None):
    if isinstance(path, tuple):
        status, body = path
        return jsonify(body), status
    return jsonify(path), status


@app.get("/api/health")
def api_health():
    return _send(core.health())


@app.get("/api/ops")
def api_ops():
    """GET alias for browsers/proxies that dislike POST bodies."""
    op = request.args.get("op", "health")
    payload = {
        "url": request.args.get("url", ""),
        "mode": request.args.get("mode", "video"),
        "resolution": request.args.get("resolution", "720"),
        "id": request.args.get("id", ""),
    }
    if op == "thumbnail":
        return _send(core.dispatch(op, payload))
    return _send(core.dispatch(op, payload))


@app.post("/api/info")
def api_info():
    body = request.get_json(silent=True) or {}
    return _send(core.dispatch("info", body))


@app.post("/api/direct")
def api_direct():
    body = request.get_json(silent=True) or {}
    return _send(core.dispatch("direct", body))


@app.post("/api/download")
def api_download():
    body = request.get_json(silent=True) or {}
    return _send(core.dispatch("download", body))


@app.post("/api/ops")
def api_ops_post():
    body = request.get_json(silent=True) or {}
    op = body.get("op") or request.args.get("op", "health")
    return _send(core.dispatch(op, body))


@app.get("/api/rich/<video_id>")
def api_rich(video_id: str):
    return _send(core.dispatch("rich", {"id": video_id}))


@app.get("/api/progress/<job_id>")
def api_progress(job_id: str):
    return _send(core.dispatch("progress", {"id": job_id}))


@app.get("/api/thumbnail/<video_id>")
def api_thumbnail(video_id: str):
    kind, data = core.dispatch("thumbnail", {"id": video_id})
    if kind == "bytes":
        content, mime = data
        return Response(content, mimetype=mime, headers={"Cache-Control": "public, max-age=86400"})
    status, body = data
    return jsonify(body), status


@app.get("/")
@app.get("/<path:filename>")
def website(filename: str = "index.html"):
    candidate = WEB_DIR / filename
    if filename != "index.html" and candidate.is_file():
        return send_from_directory(WEB_DIR, filename)
    return send_from_directory(WEB_DIR, "index.html")


@app.errorhandler(404)
def not_found(_):
    if request.path.startswith("/api/"):
        return jsonify({"detail": "Unknown endpoint."}), 404
    return send_from_directory(WEB_DIR, "index.html")
