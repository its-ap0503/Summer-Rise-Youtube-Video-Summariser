"""
Redis: the fast first stop for every request.

Redis is used for three things, all in this file:

1. The L1 summary cache (get_cached_summary / set_cached_summary).
2. The request rate limiter (slowapi, `limiter` below).
3. A stricter limiter that only counts new Gemini jobs (allow_new_job).

The app must keep working when Redis is down, only slower. So every Redis
call catches RedisError and carries on ("fails open"): a cache miss falls
through to PostgreSQL, and the limiters let the request through.
"""

import logging
import time

import redis
from fastapi import Request
from pydantic import ValidationError
from redis.exceptions import RedisError
from slowapi import Limiter
from slowapi.util import get_remote_address

from app.core.config import settings
from app.schemas.video import VideoSummaryResponse

logger = logging.getLogger(__name__)

# Prefixes so our keys can't clash with other apps sharing the same Redis.
KEY_PREFIX = "YouTube_video_summariser"
SUMMARY_KEY_PREFIX = f"{KEY_PREFIX}:summary:"
NEW_JOB_LIMIT_PREFIX = f"{KEY_PREFIX}:newjobs:"

# One client per process. It keeps a pool of connections internally. The
# short timeouts mean a dead Redis costs us at most ~1s, not a hung request.
redis_client = redis.from_url(
    settings.REDIS_URL,
    decode_responses=True,
    socket_connect_timeout=1.0,
    socket_timeout=1.0,
    health_check_interval=30,
)


# ------------------------------------------------------------- client IP


def get_client_ip(request: Request) -> str:
    """
    The user's real IP, used as the rate-limit key.

    In production the app sits behind Cloudflare and Render, so the TCP
    connection comes from a proxy and the real IP is in a header. Those
    headers can be faked by anyone who reaches the app directly, so they're
    only trusted when TRUST_PROXY_HEADERS is on.
    """
    if settings.TRUST_PROXY_HEADERS:
        cf_ip = request.headers.get("CF-Connecting-IP")
        if cf_ip:
            return cf_ip.strip()
        forwarded_for = request.headers.get("X-Forwarded-For")
        if forwarded_for:
            # "client, proxy1, proxy2" -> the first entry is the client.
            return forwarded_for.split(",")[0].strip()
    return get_remote_address(request)


# slowapi stores its counters in Redis so all workers share one limit. If
# Redis is unreachable it switches to in-memory counters instead of failing.
limiter = Limiter(
    key_func=get_client_ip,
    storage_uri=settings.REDIS_URL,
    in_memory_fallback_enabled=True,
    swallow_errors=True,
)


def allow_new_job(client_ip: str) -> bool:
    """
    Fixed-window counter: at most RATE_LIMIT_MAX_REQUESTS new Gemini jobs
    per client per RATE_LIMIT_WINDOW_SECONDS.

    INCR and EXPIRE are sent together in one MULTI/EXEC transaction, so two
    requests arriving at the same moment can't both read "4" and both pass.
    """
    window = int(time.time() // settings.RATE_LIMIT_WINDOW_SECONDS)
    key = f"{NEW_JOB_LIMIT_PREFIX}{client_ip}:{window}"
    try:
        pipe = redis_client.pipeline(transaction=True)
        pipe.incr(key)
        pipe.expire(key, settings.RATE_LIMIT_WINDOW_SECONDS)
        count, _ = pipe.execute()
        return count <= settings.RATE_LIMIT_MAX_REQUESTS
    except RedisError as e:
        logger.warning("Redis unavailable for new-job limit, allowing request: %s", e)
        return True


# ---------------------------------------------------------- summary cache


def get_cached_summary(video_id: str) -> VideoSummaryResponse | None:
    key = f"{SUMMARY_KEY_PREFIX}{video_id}"
    try:
        raw_json = redis_client.get(key)
    except RedisError as e:
        logger.warning("Redis GET failed for %s: %s", key, e)
        return None

    if raw_json is None:
        return None

    try:
        return VideoSummaryResponse.model_validate_json(raw_json)
    except ValidationError:
        # The stored JSON was written by an older version of the schema.
        # Delete it and let the caller fall through to PostgreSQL / Gemini.
        logger.warning("Evicting cache entry with outdated format: %s", key)
        try:
            redis_client.delete(key)
        except RedisError:
            pass
        return None


def set_cached_summary(video_id: str, summary: VideoSummaryResponse) -> None:
    key = f"{SUMMARY_KEY_PREFIX}{video_id}"
    try:
        # SET with ex= stores the value and its expiry in one command.
        redis_client.set(key, summary.model_dump_json(), ex=settings.CACHE_TTL_SECONDS)
    except RedisError as e:
        # Not fatal: the summary is already saved in PostgreSQL.
        logger.warning("Redis SET failed for %s: %s", key, e)


def redis_is_up() -> bool:
    try:
        return bool(redis_client.ping())
    except RedisError:
        return False
