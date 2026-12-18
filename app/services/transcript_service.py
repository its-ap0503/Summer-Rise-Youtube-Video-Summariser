"""
Everything to do with getting text out of a YouTube video:

    extract_video_id()   URL  -> "dQw4w9WgXcQ"
    fetch_raw_transcript() id -> [{"text", "start", "duration"}, ...]
    window_transcript()  raw lines -> 60-second chunks with timestamps
    split_into_segments() chunks   -> groups of chunks for long videos
    fetch_video_duration()        -> video length when there is no transcript

The chunks are the backbone of the timestamp feature: every note Gemini
writes is later "snapped" to the start of a real chunk, so a note's
timestamp always points at a moment that exists in the transcript.
"""

import logging
import re
from urllib.parse import parse_qs, urlparse

import httpx
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api._errors import (
    IpBlocked,
    NoTranscriptFound,
    RequestBlocked,
    TranscriptsDisabled,
    VideoUnavailable,
)
from youtube_transcript_api.proxies import GenericProxyConfig

from app.core.config import settings

logger = logging.getLogger(__name__)

VIDEO_ID_REGEX = re.compile(r"^[a-zA-Z0-9_-]{11}$")

# Tried in this order. If none exist we fall back to whatever transcript
# the video has (Gemini can read most languages and answers in English).
PREFERRED_LANGUAGES = ["en", "en-IN", "en-US", "en-GB", "hi"]

# One client for the whole process. A proxy is used only if PROXY_URL is set.
_proxy_config = (
    GenericProxyConfig(http_url=settings.PROXY_URL, https_url=settings.PROXY_URL)
    if settings.PROXY_URL
    else None
)
ytt_client = YouTubeTranscriptApi(proxy_config=_proxy_config)


class YouTubeIPBlockedError(Exception):
    """YouTube refused to serve the transcript to our server's IP address."""


class NoTranscriptError(Exception):
    """The video exists but has no transcript we can use."""


# --------------------------------------------------------------- video id


def extract_video_id(url: str) -> str:
    """
    Pull the 11-character video id out of any common YouTube URL format.
    Raises ValueError for anything that is not a YouTube video link.
    """
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower().split(":")[0]

    candidate = None
    if host in ("youtu.be", "www.youtu.be"):
        # https://youtu.be/<id>
        candidate = parsed.path.lstrip("/").split("/")[0]
    elif host == "youtube.com" or host.endswith(".youtube.com"):
        if parsed.path == "/watch":
            # https://www.youtube.com/watch?v=<id>
            candidate = parse_qs(parsed.query).get("v", [None])[0]
        elif parsed.path.startswith(("/embed/", "/shorts/", "/live/", "/v/")):
            # https://www.youtube.com/shorts/<id> and similar
            parts = parsed.path.strip("/").split("/")
            if len(parts) >= 2:
                candidate = parts[1]

    if not candidate or not VIDEO_ID_REGEX.match(candidate):
        raise ValueError("That doesn't look like a YouTube video link.")
    return candidate


# ------------------------------------------------------------- transcript


def fetch_raw_transcript(video_id: str) -> list[dict]:
    """
    Download the transcript as a list of {"text", "start", "duration"} dicts.

    This is a blocking network call, so the async code calls it through
    asyncio.to_thread() to keep the event loop free.
    """
    try:
        try:
            fetched = ytt_client.fetch(video_id, languages=PREFERRED_LANGUAGES)
        except NoTranscriptFound:
            # None of the preferred languages exist: take the first available.
            available = list(ytt_client.list(video_id))
            if not available:
                raise
            fetched = available[0].fetch()
        return fetched.to_raw_data()

    except (RequestBlocked, IpBlocked) as e:
        raise YouTubeIPBlockedError(str(e)) from e
    except (TranscriptsDisabled, NoTranscriptFound) as e:
        raise NoTranscriptError(f"No transcript available for {video_id}") from e
    except VideoUnavailable as e:
        raise ValueError("This video is unavailable (private, removed or region locked).") from e


def format_timestamp(seconds: float) -> str:
    """125 -> "02:05", 3725 -> "01:02:05"."""
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def window_transcript(raw_snippets: list[dict], window_seconds: int = 60) -> list[dict]:
    """
    Merge the many short caption lines (often 2-5 seconds each) into
    ~60-second chunks:

        [{"start_seconds": 0,  "timestamp": "00:00", "text": "..."},
         {"start_seconds": 61, "timestamp": "01:01", "text": "..."}, ...]

    Why: it cuts the number of "[timestamp]" markers we send to Gemini by
    10-20x (fewer tokens = faster and cheaper), while one-minute precision
    is still plenty for clickable timestamps.
    """
    chunks: list[dict] = []
    bucket_start: float | None = None
    bucket_texts: list[str] = []

    def flush() -> None:
        chunks.append(
            {
                "start_seconds": int(bucket_start),
                "timestamp": format_timestamp(bucket_start),
                "text": " ".join(bucket_texts),
            }
        )

    for snippet in raw_snippets:
        text = snippet["text"].replace("\n", " ").strip()
        if not text:
            continue

        start = snippet["start"]
        if bucket_start is None:
            bucket_start = start

        # This line starts a new minute: close the current chunk first.
        if start - bucket_start >= window_seconds and bucket_texts:
            flush()
            bucket_start = start
            bucket_texts = []

        bucket_texts.append(text)

    if bucket_texts:
        flush()
    return chunks


def transcript_duration(raw_snippets: list[dict]) -> int:
    """Approximate video length = end of the last caption line."""
    if not raw_snippets:
        return 0
    last = raw_snippets[-1]
    return int(last["start"] + last.get("duration", 0))


def split_into_segments(chunks: list[dict], segment_seconds: int) -> list[list[dict]]:
    """
    Group consecutive chunks into segments of about `segment_seconds` each.
    A 3-hour lecture with 12-minute segments becomes 15 segments that can be
    summarised in parallel.

    Splits only happen between chunks, so no sentence of a chunk is ever
    cut in half.
    """
    segments: list[list[dict]] = []
    current: list[dict] = []

    for chunk in chunks:
        if current and chunk["start_seconds"] - current[0]["start_seconds"] >= segment_seconds:
            segments.append(current)
            current = []
        current.append(chunk)

    if current:
        segments.append(current)
    return segments


# ---------------------------------------------------- duration (no captions)

_LENGTH_RE = re.compile(r'"lengthSeconds"\s*:\s*"(\d+)"')


def fetch_video_duration(video_id: str) -> int | None:
    """
    Best-effort lookup of the video length from the YouTube watch page.

    Only used when there is no transcript and Gemini has to watch the video
    itself: we need the length to cut the video into clips. Returns None if
    YouTube doesn't answer; the caller then treats it as one clip.
    """
    try:
        resp = httpx.get(
            f"https://www.youtube.com/watch?v={video_id}",
            headers={"Accept-Language": "en-US,en;q=0.9", "User-Agent": "Mozilla/5.0"},
            timeout=5.0,
            follow_redirects=True,
        )
        match = _LENGTH_RE.search(resp.text)
        return int(match.group(1)) if match else None
    except httpx.HTTPError as e:
        logger.warning("Could not read video length for %s: %s", video_id, e)
        return None
