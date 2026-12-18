"""
The background job that turns a video id into a saved study guide.

Why a background job instead of doing the work inside the HTTP request?
A 3-hour video needs a transcript download plus 15+ Gemini calls. Even in
parallel that can take longer than the proxies in front of the app allow
(Cloudflare cuts requests at 100 s; Gunicorn's default worker timeout is
30 s). So the request only *starts* the job and returns at once, and the
browser polls GET /api/jobs/<id> every couple of seconds.

Flow of one job:

    start_job()                      (called by POST /api/summarize)
      -> claim the per-video lock    (only one job per video at a time)
      -> save status "queued"
      -> asyncio.create_task(_run_job)

    _run_job()                       (runs in the background)
      1. get transcript              (YouTube, in a worker thread)
      2. summarise                   (Gemini; map-reduce if long)
         or, with no transcript, let Gemini watch the video
      3. save to PostgreSQL + Redis
      4. status "done" with the summary attached (or "failed" + message)
"""

import asyncio
import logging

from app.core.config import settings
from app.db.database import save_summary
from app.schemas.video import JobResponse, JobStatus, VideoSummaryResponse
from app.services import job_store
from app.services.cache_service import set_cached_summary
from app.services.llm_service import LLMError, summarize_transcript, summarize_video_url
from app.services.transcript_service import (
    NoTranscriptError,
    YouTubeIPBlockedError,
    fetch_raw_transcript,
    fetch_video_duration,
    format_timestamp,
    transcript_duration,
    window_transcript,
)

logger = logging.getLogger(__name__)

# asyncio only keeps a weak reference to tasks, so a task nobody holds on
# to can be garbage-collected mid-run. Keeping them in a set prevents that
# and lets us cancel them cleanly on shutdown.
_running_tasks: set[asyncio.Task] = set()


class JobFailed(Exception):
    """A failure whose message is safe and useful to show to the user."""


async def start_job(video_id: str) -> JobResponse:
    """
    Start processing `video_id`, or join the job that is already running.
    Always returns quickly with the current job status.
    """
    token = await job_store.try_claim(video_id)
    if token is None:
        # Another request (maybe on another server process) owns this video.
        existing = await job_store.load_job(video_id)
        return existing or JobResponse(job_id=video_id, status=JobStatus.QUEUED, stage="Queued")

    job = JobResponse(job_id=video_id, status=JobStatus.QUEUED, stage="Queued")
    await job_store.save_job(job)

    task = asyncio.create_task(_run_job(video_id, token), name=f"summarise-{video_id}")
    _running_tasks.add(task)
    task.add_done_callback(_running_tasks.discard)
    return job


async def get_job(video_id: str) -> JobResponse | None:
    job = await job_store.load_job(video_id)
    if job and job.status in (JobStatus.QUEUED, JobStatus.RUNNING):
        # If the lock is gone the worker died without finishing (server
        # restart, crash). Report that instead of "running" forever.
        if not await job_store.is_locked(video_id):
            job.status = JobStatus.FAILED
            job.error = "Processing was interrupted. Please try again."
    return job


async def cancel_all_jobs() -> None:
    """Called on shutdown so jobs record "failed" instead of vanishing."""
    for task in list(_running_tasks):
        task.cancel()
    if _running_tasks:
        await asyncio.gather(*_running_tasks, return_exceptions=True)


# ------------------------------------------------------------ the job itself


async def _run_job(video_id: str, token: str) -> None:
    job = JobResponse(job_id=video_id, status=JobStatus.RUNNING, stage="Fetching transcript")
    await job_store.save_job(job)

    # Keep renewing the lock while we work, so it only expires if we die.
    heartbeat = asyncio.create_task(_keep_lock_alive(video_id, token))

    async def on_progress(done: int, total: int, stage: str) -> None:
        job.progress_done, job.progress_total, job.stage = done, total, stage
        await job_store.save_job(job)

    try:
        summary = await _summarise(video_id, on_progress)

        # Save permanently first, then cache. Both are blocking calls, so
        # they run in a worker thread.
        await asyncio.to_thread(save_summary, summary)
        await asyncio.to_thread(set_cached_summary, video_id, summary)

        job.status, job.stage, job.summary = JobStatus.DONE, "Done", summary
        logger.info("Finished %s: %d notes, %d quiz questions", video_id, len(summary.notes), len(summary.quiz))

    except JobFailed as e:
        job.status, job.error = JobStatus.FAILED, str(e)
    except LLMError as e:
        logger.error("Gemini failed for %s: %s", video_id, e)
        job.status, job.error = JobStatus.FAILED, "The AI service is busy or unavailable right now. Please try again in a minute."
    except asyncio.CancelledError:
        job.status, job.error = JobStatus.FAILED, "The server restarted while processing. Please try again."
        raise
    except Exception:
        # A bug, not an expected failure: log the full traceback.
        logger.exception("Unexpected error while processing %s", video_id)
        job.status, job.error = JobStatus.FAILED, "Something went wrong while processing this video."
    finally:
        heartbeat.cancel()
        await job_store.save_job(job)
        await job_store.release(video_id, token)


async def _summarise(video_id: str, on_progress) -> VideoSummaryResponse:
    """Prefer the transcript (fast, cheap, exact timestamps); fall back to video."""
    try:
        raw = await asyncio.to_thread(fetch_raw_transcript, video_id)
    except ValueError as e:
        raise JobFailed(str(e)) from e  # video unavailable: nothing else will work
    except (YouTubeIPBlockedError, NoTranscriptError) as e:
        logger.info("No transcript for %s (%s), letting Gemini watch the video", video_id, type(e).__name__)
        raw = None
    except Exception as e:
        # The transcript library breaks whenever YouTube changes its pages.
        # The video fallback still works in that case, so don't fail the job.
        logger.warning("Transcript fetch failed for %s: %s", video_id, e)
        raw = None

    chunks = window_transcript(raw) if raw else []

    if chunks:
        _check_length(transcript_duration(raw))
        return await summarize_transcript(chunks, video_id, on_progress)

    await on_progress(0, 1, "No transcript found, Gemini is watching the video")
    duration = await asyncio.to_thread(fetch_video_duration, video_id)
    if duration:
        _check_length(duration)
    return await summarize_video_url(video_id, duration, on_progress)


def _check_length(seconds: int) -> None:
    if seconds > settings.MAX_VIDEO_SECONDS:
        raise JobFailed(
            f"This video is {format_timestamp(seconds)} long. "
            f"The maximum is {format_timestamp(settings.MAX_VIDEO_SECONDS)}."
        )


async def _keep_lock_alive(video_id: str, token: str) -> None:
    interval = max(settings.JOB_LOCK_SECONDS // 3, 1)
    while True:
        await asyncio.sleep(interval)
        await job_store.renew(video_id, token)
