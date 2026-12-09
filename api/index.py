"""
Vercel serverless entrypoint for TubeSaver.

Flask app = /api/* JSON endpoints + the static site in web/.
Downloads use the "direct" engine: resolve a ready media URL server-side, then let
the browser fetch the bytes itself (no writable disk, no long-lived request).

Same /api/* contract as backend/server.py, so web/index.html is unchanged.
"""

from __future__ import annotations

import re
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from flask import Flask, Response, jsonify, request, send_from_directory  # noqa: E402

import core  # noqa: E402

WEB_DIR = ROOT / "web"

app = Flask(__name__, static_folder=None)


class RestoreApiPath:
    """Vercel serves api/index.py at the fixed path /api/index, so the original
    sub-path travels in the `__p` query argument (see vercel.json). Put it back
    into PATH_INFO before Flask routes the request."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        qs = environ.get("QUERY_STRING", "")
        match = re.search(r"(?:^|&)__p=([^&]*)", qs)
        if match:
            sub = urllib.parse.unquote(match.group(1)).lstrip("/")
            # empty sub-path means "serve the website"
            environ["PATH_INFO"] = f"/api/{sub}" if sub else "/"
            environ["QUERY_STRING"] = re.sub(r"(?:^|&)__p=[^&]*", "", qs).strip("&")
        return self.wsgi_app(environ, start_response)


app.wsgi_app = RestoreApiPath(app.wsgi_app)


def send(op: str, payload: dict | None = None):
    """Translate core.dispatch() results into a Flask response."""
    kind, data = core.dispatch(op, payload or {})
    if kind == "bytes":
        content, mime = data
        return Response(content, mimetype=mime, headers={"Cache-Control": "public, max-age=86400"})
    if isinstance(data, tuple):          # (status, body)
        status, body = data
        return jsonify(body), status
    return jsonify(data), 200


@app.get("/api/health")
def api_health():
    return send("health")


@app.get("/api/ops")
def api_ops_get():
    """GET alias so a plain link can resolve metadata or a direct URL."""
    return send(request.args.get("op", "health"), {
        "url": request.args.get("url", ""),
        "mode": request.args.get("mode", "video"),
        "resolution": request.args.get("resolution", "720"),
        "id": request.args.get("id", ""),
    })


@app.post("/api/ops")
def api_ops_post():
    body = request.get_json(silent=True) or {}
    return send(body.get("op") or "health", body)


@app.post("/api/info")
def api_info():
    return send("info", request.get_json(silent=True) or {})


@app.post("/api/direct")
def api_direct():
    return send("direct", request.get_json(silent=True) or {})


@app.post("/api/download")
def api_download():
    return send("download", request.get_json(silent=True) or {})


@app.get("/api/rich/<video_id>")
def api_rich(video_id: str):
    return send("rich", {"id": video_id})


@app.get("/api/progress/<job_id>")
def api_progress(job_id: str):
    return send("progress", {"id": job_id})


@app.get("/api/stream")
def api_stream():
    """Same-origin media relay: the browser downloads the file from us, not the host."""
    target = request.args.get("u", "")
    name = request.args.get("name", "") or "video"
    status, headers, body = core.stream(target, request.headers.get("Range"))
    headers["Content-Disposition"] = f'attachment; filename="{name.replace(chr(34), "")}"'
    return Response(body, status=status, headers=headers, direct_passthrough=True)


@app.get("/api/thumbnail/<video_id>")
def api_thumbnail(video_id: str):
    return send("thumbnail", {"id": video_id})


@app.route("/api/<path:rest>", methods=["GET", "POST", "DELETE", "PUT", "PATCH", "OPTIONS"])
def api_unknown(rest: str):
    return jsonify({"detail": f"Unknown endpoint /api/{rest}"}), 404


@app.post("/api/cookies")
def api_cookies_disabled():
    return jsonify({
        "detail": "Cookies need the local server (backend/server.py). Serverless hosts have no writable disk."
    }), 501


@app.get("/privacy.html")
def privacy_page():
    return send_from_directory(WEB_DIR, "privacy.html")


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
