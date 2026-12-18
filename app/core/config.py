"""
All settings for the app live here and come from environment variables
(or a local .env file during development).

Every other module imports the single `settings` object at the bottom of
this file instead of calling os.getenv() itself, so there is exactly one
place to look when you want to know what can be configured.
"""

import os

from dotenv import load_dotenv

# Read the .env file (if there is one) into os.environ. In production on
# Render there is no .env file; the variables are set in the dashboard.
load_dotenv()


def _env_str(key: str, default: str) -> str:
    """Read a string variable. An empty value counts as "not set"."""
    return os.getenv(key, "").strip() or default


def _env_int(key: str, default: int) -> int:
    """Read an integer variable. An empty value counts as "not set"."""
    value = os.getenv(key, "").strip()
    return int(value) if value else default


def _env_bool(key: str, default: bool) -> bool:
    value = os.getenv(key, "").strip().lower()
    if not value:
        return default
    return value in ("1", "true", "yes", "on")


class Settings:
    # ---------------------------------------------------------------- Gemini
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "").strip()
    GEMINI_MODEL: str = _env_str("GEMINI_MODEL", "gemini-3.5-flash-lite")

    # How long a single Gemini call may take before we give up on it, and
    # how many times the SDK retries a call that failed with 429 / 5xx.
    LLM_TIMEOUT_SECONDS: int = _env_int("LLM_TIMEOUT_SECONDS", 120)
    LLM_RETRY_ATTEMPTS: int = _env_int("LLM_RETRY_ATTEMPTS", 4)

    # Maximum number of Gemini calls one server process makes at the same
    # time (across all users). Long videos are split into parts that are
    # summarised in parallel, and this cap stops one 4-hour video from
    # using up the whole API quota.
    LLM_MAX_CONCURRENCY: int = _env_int("LLM_MAX_CONCURRENCY", 8)

    # ------------------------------------------------------ Long-video split
    # Videos with a transcript up to this length are summarised in one call.
    # Anything longer goes through the split -> summarise parts -> combine
    # ("map-reduce") path.
    SINGLE_PASS_MAX_SECONDS: int = _env_int("SINGLE_PASS_MAX_SECONDS", 25 * 60)

    # Target length of one part in the map-reduce path. Smaller parts mean
    # more parallel calls (faster) and more detailed notes, but more calls.
    SEGMENT_SECONDS: int = _env_int("SEGMENT_SECONDS", 12 * 60)

    # When there is no transcript, Gemini watches the video itself. Video is
    # far more expensive in tokens than text, so those parts are kept shorter.
    VIDEO_SEGMENT_SECONDS: int = _env_int("VIDEO_SEGMENT_SECONDS", 20 * 60)

    # Refuse anything longer than this (default 6 hours). It protects the
    # API quota from someone pasting a 24-hour livestream.
    MAX_VIDEO_SECONDS: int = _env_int("MAX_VIDEO_SECONDS", 6 * 60 * 60)

    # ----------------------------------------------------------------- Redis
    REDIS_URL: str = _env_str("REDIS_URL", "redis://localhost:6379/0")
    CACHE_TTL_SECONDS: int = _env_int("CACHE_TTL_SECONDS", 24 * 60 * 60)

    # A finished/failed job record is kept this long so the browser can
    # still read the result after it finished polling.
    JOB_TTL_SECONDS: int = _env_int("JOB_TTL_SECONDS", 60 * 60)

    # A worker that is processing a video holds a lock for this long and
    # keeps renewing it. If the worker crashes the lock simply expires and
    # the next request for that video starts the work again.
    JOB_LOCK_SECONDS: int = _env_int("JOB_LOCK_SECONDS", 90)

    # --------------------------------------------------------- Rate limiting
    # Requests per minute per IP for the summarise endpoint (cache hits too).
    REQUEST_RATE_LIMIT: str = _env_str("REQUEST_RATE_LIMIT", "30/minute")

    # Stricter limit that only counts requests which really start a new
    # Gemini job (cache misses), because those are the expensive ones.
    RATE_LIMIT_MAX_REQUESTS: int = _env_int("RATE_LIMIT_MAX_REQUESTS", 5)
    RATE_LIMIT_WINDOW_SECONDS: int = _env_int("RATE_LIMIT_WINDOW_SECONDS", 60)

    # Only trust the CF-Connecting-IP / X-Forwarded-For headers when the app
    # really sits behind Cloudflare/Render. Otherwise anyone could fake them
    # to dodge the rate limit.
    TRUST_PROXY_HEADERS: bool = _env_bool("TRUST_PROXY_HEADERS", True)

    # ------------------------------------------------------------ PostgreSQL
    DATABASE_URL: str = _env_str(
        "DATABASE_URL",
        "postgresql://postgres:postgres@localhost:5432/YouTube_video_summariser",
    )

    # ------------------------------------------------------------------ Misc
    # Comma separated list of origins allowed to call the API from a browser.
    # The frontend is served by this same app, so by default no extra origin
    # is needed.
    CORS_ORIGINS: list[str] = [
        o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()
    ]

    # Optional HTTP proxy for fetching YouTube transcripts (YouTube often
    # blocks cloud provider IPs).
    PROXY_URL: str = os.getenv("PROXY_URL", "").strip()


settings = Settings()
