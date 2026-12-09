# LouTube — YouTube MP3 & MP4 downloader

**Live:** https://youtubenilouise.vercel.app

> Gihimo ni Louise, free rani, download ug youtube mp3 ug mp4 orayt.
**Repo:** https://github.com/louiseee123/loutube
**Vercel project:** youtubenilouise

Deployment protection is off, so the site is publicly reachable. Note: this project was
created with `@vercel/python` (file-based config), not the Flask framework preset — keep
the explicit "Other"/no-framework setting so `vercel.json` keeps driving the build.

A single-page website with a small FastAPI backend. Paste a YouTube link, preview the
video card, pick a resolution (MP4 up to 1080p) or MP3 audio, and download.

```
tubesaver/
├── web/
│   └── index.html        # the entire website (HTML + CSS + JS, no build step)
├── api/
│   └── index.py          # Vercel serverless entrypoint (Flask) -> direct-link mode
├── backend/
│   ├── core.py           # shared logic: metadata, resolver engine, yt-dlp jobs
│   ├── server.py         # FastAPI local/self-hosted server (jobs, MP3, cookies)
│   ├── requirements.txt
│   ├── downloads/        # temporary job files (auto-cleaned)
│   └── bin/deno          # JS runtime used by yt-dlp (optional, local only)
├── vercel.json           # static web/ + python function + SPA rewrites
└── README.md
```

## Deploy to Vercel

`vercel.json` uses `@vercel/static` for `web/**` and `@vercel/python` for `api/index.py`;
`requirements.txt` at the repo root installs `flask`, `curl_cffi` and `yt-dlp` for the function.

The browser never talks to the resolver directly: `/api/stream` pipes the media through
our own origin with a real filename, because the resolver's own links open interstitial ad
pages for real browsers. Streaming needs no disk, so it works on serverless.

Push to `main` and Vercel builds automatically. On serverless the site automatically switches
to **direct-link mode**: the function resolves a ready media URL and hands it to the browser,
so no writable disk or long-running request is needed. `/api/health` reports
`serverless: true` in that mode and the Settings drawer explains it.

## Run it

```bash
cd backend
pip install -r requirements.txt
python -m uvicorn server:app --host 0.0.0.0 --port 8000
```

Then open <http://localhost:8000>. The site and API share port 8000, so there is no CORS
setup and no second server to run.

## How downloads work (and why there is no 403 anymore)

YouTube refuses direct `googlevideo.com` media requests from most datacenter IPs. That is
exactly the `ERROR: unable to download video data: HTTP Error 403: Forbidden` the old
version hit: metadata loaded fine, the bytes did not.

TubeSaver therefore has two engines:

| Engine | What it does | When to use |
| --- | --- | --- |
| **Direct relay** (default) | Hands the link to a public YouTube edge resolver (`p.savenow.to` / `loader.to`), polls its progress endpoint, then streams the finished MP4/MP3 back through the backend into a temp file that is served to the browser. Media never comes from `googlevideo.com` on your server's IP. | Always — works from cloud/datacenter hosts. |
| **yt-dlp** | Local `yt-dlp` download with optional `cookies.txt`, Deno JS runtime and PoToken support. | Videos that require a signed-in account (age-restricted, region-locked, private). Upload your `cookies.txt` in **Settings**. |

Engine switch, cookie upload and server status live in the **Settings** drawer.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/health` | ffmpeg / cookies / version status |
| `POST` | `/api/info` | fast metadata via oEmbed (< 100 ms, cached) |
| `GET` | `/api/rich/{video_id}` | slower enrichment: duration, views, real resolutions |
| `GET` | `/api/thumbnail/{video_id}` | thumbnail proxy (loads inside sandboxed previews) |
| `POST` | `/api/direct` | one-shot: resolve a ready media URL (serverless mode) |
| `POST` | `/api/download` | start a job → `{job_id}` (local server) |
| `GET` | `/api/progress/{job_id}` | `{status, stage, progress, filename, size}` |
| `GET` | `/api/preview/{job_id}` | inline stream for the in-page player |
| `GET` | `/api/file/{job_id}` | download attachment, then the file is deleted |
| `POST` | `/api/cookies` | upload a Netscape `cookies.txt` (yt-dlp engine) |
| `DELETE` | `/api/cookies` | remove stored cookies |

## Notes

- Jobs and temporary files are purged after 30 minutes; the file is also removed right
  after it has been served.
- The direct relay is a third-party service — quality labels are capped by what it offers
  (a 1080p request can come back as 720p for older uploads).
- Only download videos you own or that are licensed for reuse.
