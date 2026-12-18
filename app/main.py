"""
FastAPI entry point: HTTP routes plus serving the static frontend.

Request flow for POST /api/summarize:

    1. Parse the video id from the URL           -> 400 if it isn't YouTube
    2. Redis (L1)        hit -> 200 with summary  (~1 ms)
    3. PostgreSQL (L2)   hit -> 200 with summary, and refill Redis
    4. Job already running for this video?   -> 202, follow that job
    5. Start a new background job             -> 202 with job id
       The browser then polls GET /api/jobs/{job_id} until it's done.

Routes stay thin on purpose: the real work lives in app/services.
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.database import (
    SessionLocal,
    db_is_up,
    engine,
    get_db,
    get_recent_summaries,
    get_summary_from_db,
    init_db,
)
from app.schemas.video import JobResponse, JobStatus, VideoRequest, VideoSummaryResponse
from app.services import pipeline
from app.services.cache_service import (
    allow_new_job,
    get_cached_summary,
    get_client_ip,
    limiter,
    redis_is_up,
    set_cached_summary,
)
from app.services.transcript_service import VIDEO_ID_REGEX, extract_video_id

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: make sure the table exists before the first request.
    await asyncio.to_thread(init_db)
    yield
    # Shutdown: mark unfinished jobs as failed, then close DB connections.
    await pipeline.cancel_all_jobs()
    engine.dispose()


app = FastAPI(
    title="Summer-Rise",
    description="Turns YouTube lectures into timestamped notes and a revision quiz.",
    version="2.0.0",
    lifespan=lifespan,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# The frontend is served from this same app, so CORS is only needed if you
# host a frontend somewhere else; list its origin in CORS_ORIGINS.
if settings.CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
    )


def _find_saved_summary(video_id: str) -> VideoSummaryResponse | None:
    """
    Look in Redis, then PostgreSQL. A PostgreSQL hit is copied back into
    Redis so the next request for this video is served from memory.
    Blocking (sync Redis + DB), so callers run it via asyncio.to_thread.
    """
    summary = get_cached_summary(video_id)
    if summary is not None:
        return summary

    with SessionLocal() as db:
        summary = get_summary_from_db(db, video_id)
    if summary is not None:
        set_cached_summary(video_id, summary)
    return summary


def _validate_video_id(video_id: str) -> None:
    if not VIDEO_ID_REGEX.match(video_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid video id.")


# ------------------------------------------------------------------ routes


@app.post("/api/summarize", response_model=JobResponse)
@limiter.limit(settings.REQUEST_RATE_LIMIT)
async def summarize_video(request: Request, response: Response, payload: VideoRequest) -> JobResponse:
    try:
        video_id = extract_video_id(payload.url)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))

    # Already summarised before: answer straight away.
    saved = await asyncio.to_thread(_find_saved_summary, video_id)
    if saved is not None:
        return JobResponse(job_id=video_id, status=JobStatus.DONE, stage="Done", summary=saved)

    # 202 Accepted = "we've started on it, check back later".
    response.status_code = status.HTTP_202_ACCEPTED

    # Someone is already processing this video: join that job. This doesn't
    # count against the new-job limit because it costs us nothing extra.
    existing = await pipeline.get_job(video_id)
    if existing and existing.status in (JobStatus.QUEUED, JobStatus.RUNNING):
        return existing

    if not await asyncio.to_thread(allow_new_job, get_client_ip(request)):
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "You've started a lot of new videos in a short time. Please wait a minute.",
        )

    return await pipeline.start_job(video_id)


@app.get("/api/jobs/{job_id}", response_model=JobResponse)
async def get_job_status(job_id: str) -> JobResponse:
    """Polled by the browser every ~2 s while a video is being processed."""
    _validate_video_id(job_id)
    job = await pipeline.get_job(job_id)
    if job is not None:
        return job

    # The job record expires after an hour, but the summary may still exist.
    saved = await asyncio.to_thread(_find_saved_summary, job_id)
    if saved is not None:
        return JobResponse(job_id=job_id, status=JobStatus.DONE, stage="Done", summary=saved)
    raise HTTPException(status.HTTP_404_NOT_FOUND, "No job found for this video.")


@app.get("/api/summaries/{video_id}", response_model=VideoSummaryResponse)
async def get_saved_summary(video_id: str) -> VideoSummaryResponse:
    """Opens a video from the history sidebar without starting a new job."""
    _validate_video_id(video_id)
    saved = await asyncio.to_thread(_find_saved_summary, video_id)
    if saved is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This video hasn't been summarised yet.")
    return saved


@app.get("/api/history")
def fetch_history(limit: int = 20, db: Session = Depends(get_db)) -> dict:
    """
    Recently summarised videos for the sidebar. A plain `def` route, so
    FastAPI runs it in its thread pool and the blocking DB call doesn't
    hold up the event loop.
    """
    limit = max(1, min(limit, 50))
    return {"items": get_recent_summaries(db, limit=limit)}


@app.get("/api/health")
async def health() -> dict:
    """For uptime checks. Redis/DB being down is reported, not fatal."""
    redis_ok, db_ok = await asyncio.gather(
        asyncio.to_thread(redis_is_up), asyncio.to_thread(db_is_up)
    )
    return {"status": "ok", "redis": redis_ok, "database": db_ok}


# The frontend is mounted last so it can't shadow any /api route.
_FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend")
app.mount("/", StaticFiles(directory=_FRONTEND_DIR, html=True), name="frontend")
