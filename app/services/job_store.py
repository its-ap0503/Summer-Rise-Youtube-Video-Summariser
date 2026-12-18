"""
Where background jobs keep their state, so that any server process can
answer "how far along is video X?".

Two kinds of keys per video, both in Redis:

    jobs:<video_id>  JSON of the JobResponse (status, progress, result).
                     Expires JOB_TTL_SECONDS after the last update.

    lock:<video_id>  Held by the one process that is working on the video.
                     Expires after JOB_LOCK_SECONDS unless the owner renews it.

The lock gives us "single flight": if 50 people paste the same video at
once, only the first request starts a Gemini job and the other 49 just
follow its progress. Because the lock expires on its own, a crashed worker
can never block a video forever.

If Redis is down we fall back to a plain dict in this process. That still
works for a single server process, which is good enough as a degraded mode.
"""

import logging
import time
import uuid

import redis.asyncio as aioredis
from redis.exceptions import RedisError

from app.core.config import settings
from app.schemas.video import JobResponse
from app.services.cache_service import KEY_PREFIX

logger = logging.getLogger(__name__)

JOB_KEY_PREFIX = f"{KEY_PREFIX}:jobs:"
LOCK_KEY_PREFIX = f"{KEY_PREFIX}:lock:"

# Async client: these calls happen inside the event loop (in the background
# job), so they must not block it.
_redis = aioredis.from_url(
    settings.REDIS_URL,
    decode_responses=True,
    socket_connect_timeout=1.0,
    socket_timeout=1.0,
)

# Lua scripts run atomically inside Redis. Both check that the lock still
# holds OUR token before touching it, so a slow worker whose lock already
# expired can't renew or delete a lock that now belongs to another worker.
_RENEW_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""
_RELEASE_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

# ---- in-process fallback, used only while Redis is unreachable ----------
_memory_jobs: dict[str, tuple[float, str]] = {}  # video_id -> (expires_at, json)
_memory_locks: dict[str, tuple[float, str]] = {}  # video_id -> (expires_at, token)


def _memory_get(store: dict, key: str) -> str | None:
    entry = store.get(key)
    if entry is None or entry[0] < time.monotonic():
        store.pop(key, None)
        return None
    return entry[1]


# ------------------------------------------------------------------ locks


async def try_claim(video_id: str) -> str | None:
    """
    Try to become the worker for this video. Returns a token if we got the
    lock (keep it, you need it to renew/release), or None if another worker
    already has it.
    """
    token = uuid.uuid4().hex
    try:
        # SET ... NX EX: set only if the key doesn't exist, with an expiry,
        # in one atomic command. This is the standard Redis lock pattern.
        acquired = await _redis.set(
            f"{LOCK_KEY_PREFIX}{video_id}", token, nx=True, ex=settings.JOB_LOCK_SECONDS
        )
        return token if acquired else None
    except RedisError as e:
        logger.warning("Redis down, using in-memory job lock: %s", e)
        if _memory_get(_memory_locks, video_id) is not None:
            return None
        _memory_locks[video_id] = (time.monotonic() + settings.JOB_LOCK_SECONDS, token)
        return token


async def renew(video_id: str, token: str) -> None:
    """Push the lock expiry forward. Called periodically while a job runs."""
    try:
        await _redis.eval(
            _RENEW_SCRIPT, 1, f"{LOCK_KEY_PREFIX}{video_id}", token, settings.JOB_LOCK_SECONDS
        )
    except RedisError:
        if _memory_get(_memory_locks, video_id) == token:
            _memory_locks[video_id] = (time.monotonic() + settings.JOB_LOCK_SECONDS, token)


async def release(video_id: str, token: str) -> None:
    try:
        await _redis.eval(_RELEASE_SCRIPT, 1, f"{LOCK_KEY_PREFIX}{video_id}", token)
    except RedisError:
        pass
    # Clear the memory copy too, in case we wrote it while Redis was down.
    if _memory_get(_memory_locks, video_id) == token:
        _memory_locks.pop(video_id, None)


async def is_locked(video_id: str) -> bool:
    try:
        return bool(await _redis.exists(f"{LOCK_KEY_PREFIX}{video_id}"))
    except RedisError:
        return _memory_get(_memory_locks, video_id) is not None


# ------------------------------------------------------------- job state


async def save_job(job: JobResponse) -> None:
    payload = job.model_dump_json()
    try:
        await _redis.set(f"{JOB_KEY_PREFIX}{job.job_id}", payload, ex=settings.JOB_TTL_SECONDS)
    except RedisError:
        _memory_jobs[job.job_id] = (time.monotonic() + settings.JOB_TTL_SECONDS, payload)


async def load_job(video_id: str) -> JobResponse | None:
    try:
        payload = await _redis.get(f"{JOB_KEY_PREFIX}{video_id}")
    except RedisError:
        payload = None
    # Check memory as well: the job may have been written while Redis was down.
    payload = payload or _memory_get(_memory_jobs, video_id)
    return JobResponse.model_validate_json(payload) if payload else None
