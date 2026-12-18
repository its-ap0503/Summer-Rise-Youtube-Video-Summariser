# Summer-Rise

Paste a YouTube lecture link and get timestamped notes you can click to jump
around the video, plus a short quiz to test yourself. Works for anything from
a 5-minute explainer to a 6-hour course.

Live: [summer-rise.techwithap.site](https://summer-rise.techwithap.site)

Built with FastAPI, Gemini, Redis and PostgreSQL. The frontend is plain
HTML/CSS/JS served by the same app.

## How it works

```text
Browser ── POST /api/summarize ──► FastAPI
                                     │
                                     ├─ Redis has it?       → 200 + summary
                                     ├─ PostgreSQL has it?  → 200 + summary (and refill Redis)
                                     └─ otherwise           → 202 + job id, start background job
                                                                    │
Browser ── GET /api/jobs/{id} every 2 s ◄── progress ───────────────┤
                                                                    ▼
                                          1. fetch transcript (YouTube)
                                          2. short video: one Gemini call
                                             long video:  split into ~12 min parts,
                                                          summarise parts in parallel,
                                                          then one call to combine
                                          3. save to PostgreSQL + Redis
```

### Long videos

Sending a 3-hour transcript to Gemini in one request used to fail: the input
fits, but the answer (dozens of notes plus a quiz) is longer than the model's
output limit, so the JSON came back cut off. The request also ran past the
proxy timeouts in front of the app.

Now:

- **The request returns at once.** The work runs as a background job and the
  browser polls for progress ("Summarised 9 of 15 parts").
- **Long transcripts are split into parts** that are summarised in parallel
  (map), then the short per-part results are combined into a title, overview
  and quiz (reduce). Every call has a small answer, so nothing is cut off, and
  a 3-hour video takes roughly as long as two or three short ones.
- **Timestamps are checked.** Each note's time is moved to the start of a real
  transcript chunk inside the part it came from, so a made-up timestamp from
  the model can't send you to the wrong place.
- **No transcript?** Gemini watches the video itself, cut into 20-minute clips
  at low media resolution, then the same combine step runs.
- **One job per video.** A Redis lock means 50 people pasting the same link
  start one job, not 50. The lock expires by itself if a worker dies.
- **Retries.** Gemini calls are retried with exponential backoff on 429 and
  5xx errors, and the number of calls running at once is capped per process.

### Caching

| Layer      | What it stores                     | Lifetime |
| ---------- | ---------------------------------- | -------- |
| Redis      | finished summaries, job progress   | 24 h / 1 h |
| PostgreSQL | finished summaries (history)       | permanent |

If Redis is down the app still works, just without the fast path. If
PostgreSQL is down summaries still work but the history sidebar is empty.

## API

| Method | Path | What it does |
| ------ | ---- | ------------ |
| `POST` | `/api/summarize` | `{"url": "..."}`. Returns `200` with the summary if it's saved, otherwise `202` with a job to poll. |
| `GET`  | `/api/jobs/{video_id}` | Job status: `queued`, `running` (with progress), `done` (with summary) or `failed` (with a message). |
| `GET`  | `/api/summaries/{video_id}` | A saved summary, or `404`. |
| `GET`  | `/api/history?limit=20` | Recently summarised videos. |
| `GET`  | `/api/health` | Whether Redis and PostgreSQL are reachable. |

Swagger UI is at `/docs` when the server is running.

## Project layout

```text
app/
  main.py                  routes
  core/config.py           all settings (env vars)
  schemas/video.py         request/response models and the JSON shapes asked of Gemini
  services/
    transcript_service.py  URL parsing, transcript download, chunking, splitting
    llm_service.py         Gemini calls: single pass, map-reduce, video fallback
    pipeline.py            the background job that ties it together
    job_store.py           job status + per-video lock in Redis
    cache_service.py       Redis summary cache and rate limiting
  db/database.py           PostgreSQL table and queries
frontend/                  index.html, style.css, script.js
tests/                     pytest suite (no network or API key needed)
```

## Running locally

You need Python 3.11+, PostgreSQL, Redis and a
[Gemini API key](https://aistudio.google.com/apikey).

```bash
git clone https://github.com/its-ap0503/Summer-Rise-Youtube-Video-Summariser.git
cd Summer-Rise-Youtube-Video-Summariser
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then add your GEMINI_API_KEY
uvicorn app.main:app --reload
```

Open http://localhost:8000.

In production:

```bash
gunicorn app.main:app -k uvicorn.workers.UvicornWorker -w 2 --timeout 60 --graceful-timeout 30
```

All settings, with defaults and an explanation of each, are in
[`app/core/config.py`](app/core/config.py).

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The tests fake YouTube, Gemini and Redis, so they run offline in about a
second. They cover URL parsing, chunking, the map-reduce path for a 3-hour
video, timestamp snapping, retries and failures, the one-job-per-video lock,
rate limiting and the full HTTP flow.

To click through the UI without an API key, run the real app with fake
YouTube and Gemini (PostgreSQL and Redis must be running):

```bash
python -m tests.e2e.serve_with_fakes
```

## Limits

- Videos longer than 6 hours are refused (`MAX_VIDEO_SECONDS`).
- Background jobs run inside the web process. If the server restarts mid-job
  the job is reported as failed and the user can retry. A separate worker
  queue (Celery, RQ, Arq) would survive restarts; it wasn't worth the extra
  service at this scale.
- YouTube often blocks transcript requests from cloud IPs. Set `PROXY_URL`, or
  rely on the video fallback.

## Author

Alok Pandey · [@its-ap0503](https://github.com/its-ap0503)
