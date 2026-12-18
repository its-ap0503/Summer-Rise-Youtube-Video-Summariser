"""
Turns a transcript (or, as a fallback, the video itself) into a study guide
using Gemini.

Short videos  -> ONE call: whole transcript in, finished guide out.

Long videos   -> "map-reduce", the same idea as splitting a big job across
                 several workers and merging their results:

    1. MAP     Split the transcript into ~12-minute parts and ask Gemini for
               notes + key points for every part. These calls run in
               parallel, so a 3-hour video takes about as long as two or
               three short ones.
    2. REDUCE  Send only the (small) per-part results back to Gemini and ask
               for a title, an overview and a quiz for the whole video.

Why not just send a 3-hour transcript in one call? The input would fit in
Gemini's context window, but the OUTPUT would not: dozens of notes plus a
quiz overflows the output token limit, the JSON gets cut off half way and
can't be parsed. That was the main reason long videos used to fail. With
map-reduce every call produces a small answer, so nothing is cut off.
"""

import asyncio
import bisect
import logging
from collections.abc import Awaitable, Callable

from google import genai
from google.genai import types
from pydantic import BaseModel

from app.core.config import settings
from app.schemas.video import (
    FinalDigest,
    QuizQuestion,
    SegmentDigest,
    SinglePassDigest,
    TimestampedNote,
    VideoSummaryResponse,
)
from app.services.transcript_service import format_timestamp, split_into_segments

logger = logging.getLogger(__name__)

# Signature of the callback the pipeline passes in to report progress:
#   await on_progress(done, total, "Summarising part 3 of 12")
ProgressCallback = Callable[[int, int, str], Awaitable[None]]


class LLMError(Exception):
    """Gemini failed (after retries) or returned something unusable."""


SYSTEM_INSTRUCTION = (
    "You write study notes from lecture videos. Be accurate and specific: "
    "prefer concrete facts, definitions and examples from the video over "
    "generic statements. Never invent content that is not in the source. "
    "Always write in English."
)

# --------------------------------------------------------------- the client

_client: genai.Client | None = None


def _get_client() -> genai.Client:
    """
    Create the Gemini client the first time it's needed (so the app can
    start, and tests can run, without an API key).

    Retries for rate limits (429) and server errors (5xx) are handled by the
    SDK itself with exponential backoff, so our code only sees an error
    once every attempt has failed.
    """
    global _client
    if _client is None:
        if not settings.GEMINI_API_KEY:
            raise LLMError("GEMINI_API_KEY is not set.")
        _client = genai.Client(
            api_key=settings.GEMINI_API_KEY,
            http_options=types.HttpOptions(
                timeout=settings.LLM_TIMEOUT_SECONDS * 1000,  # milliseconds
                retry_options=types.HttpRetryOptions(
                    attempts=settings.LLM_RETRY_ATTEMPTS,
                    initial_delay=1.0,
                    max_delay=20.0,
                    http_status_codes=[408, 429, 500, 502, 503, 504],
                ),
            ),
        )
    return _client


# One semaphore per process caps how many Gemini calls run at once, no matter
# how many videos are being processed. It's created lazily because an
# asyncio.Semaphore must be created inside the running event loop.
_semaphore: asyncio.Semaphore | None = None


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(settings.LLM_MAX_CONCURRENCY)
    return _semaphore


async def _generate(
    contents: types.ContentListUnion,
    schema: type[BaseModel],
    max_output_tokens: int,
    low_media_resolution: bool = False,
) -> BaseModel:
    """
    Make one structured-output call and return the parsed Pydantic object.

    `schema` is handed to Gemini as a JSON schema, so the answer always has
    the right shape. If the answer still can't be parsed (it was cut off,
    or blocked by a safety filter) we try exactly once more.
    """
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_schema=schema,
        temperature=0.3,
        max_output_tokens=max_output_tokens,
        # Video costs ~260 tokens per second at default quality but ~100 at
        # low quality. Low is plenty for lecture content and lets ~2.5x more
        # video fit in one request.
        media_resolution=(
            types.MediaResolution.MEDIA_RESOLUTION_LOW if low_media_resolution else None
        ),
    )

    last_error: Exception | None = None
    for attempt in (1, 2):
        try:
            async with _get_semaphore():
                response = await _get_client().aio.models.generate_content(
                    model=settings.GEMINI_MODEL, contents=contents, config=config
                )
        except Exception as e:  # network / API error after the SDK's own retries
            raise LLMError(f"Gemini request failed: {e}") from e

        if isinstance(response.parsed, schema):
            return response.parsed

        last_error = LLMError("Gemini returned an incomplete answer.")
        logger.warning("Unparseable Gemini response (attempt %d)", attempt)

    raise last_error


async def _run_all(coroutines: list[Awaitable]) -> list:
    """
    Run coroutines concurrently and return their results in the original
    order (not the order they finished in).

    Unlike asyncio.gather(), a TaskGroup cancels the remaining calls as soon
    as one fails, so a doomed job stops spending API quota straight away.
    """
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(c) for c in coroutines]
    except ExceptionGroup as group_error:
        # Re-raise the first real error instead of the wrapper group.
        raise group_error.exceptions[0] from None
    return [t.result() for t in tasks]


# ----------------------------------------------------- transcript summaries


def _transcript_text(chunks: list[dict]) -> str:
    """Format chunks as lines like "[05:20 | 320s] text..." for the prompt."""
    return "\n".join(f"[{c['timestamp']} | {c['start_seconds']}s] {c['text']}" for c in chunks)


async def summarize_transcript(
    chunks: list[dict], video_id: str, on_progress: ProgressCallback
) -> VideoSummaryResponse:
    """Entry point for videos that have a transcript."""
    duration = chunks[-1]["start_seconds"]

    if duration <= settings.SINGLE_PASS_MAX_SECONDS:
        await on_progress(0, 1, "Summarising transcript")
        summary = await _single_pass(chunks, video_id)
        await on_progress(1, 1, "Done")
        return summary

    segments = split_into_segments(chunks, settings.SEGMENT_SECONDS)
    return await _map_reduce(segments, video_id, on_progress)


async def _single_pass(chunks: list[dict], video_id: str) -> VideoSummaryResponse:
    prompt = (
        "Create a study guide for this lecture transcript. Each line starts "
        "with [timestamp | start in seconds].\n\n"
        f"Transcript:\n{_transcript_text(chunks)}\n\n"
        "Rules:\n"
        "- notes: one note per distinct topic, in order. start_seconds must be "
        "the seconds value of the line where that topic begins.\n"
        "- quiz: every correct_answer must be copied exactly from its options."
    )
    digest = await _generate(prompt, SinglePassDigest, max_output_tokens=8192)

    return _build_summary(
        video_id=video_id,
        title=digest.title,
        overview=digest.overview,
        notes=_snap_to_chunks(digest.notes, chunks),
        quiz=digest.quiz,
    )


async def _map_reduce(
    segments: list[list[dict]], video_id: str, on_progress: ProgressCallback
) -> VideoSummaryResponse:
    total = len(segments)
    # +1 because the final "combine" call is also a step the user waits for.
    steps = total + 1
    done = 0
    await on_progress(0, steps, f"Summarising {total} parts in parallel")

    async def summarise_part(index: int, segment: list[dict]) -> SegmentDigest:
        nonlocal done
        start, end = segment[0]["timestamp"], format_timestamp(segment[-1]["start_seconds"] + 60)
        prompt = (
            f"This is part {index + 1} of {total} of a lecture transcript "
            f"(from {start} to {end}). Each line starts with "
            "[timestamp | start in seconds].\n\n"
            f"Transcript:\n{_transcript_text(segment)}\n\n"
            "Write notes for this part only. start_seconds must be the seconds "
            "value of the line where each topic begins."
        )
        digest = await _generate(prompt, SegmentDigest, max_output_tokens=4096)
        digest.notes = _snap_to_chunks(digest.notes, segment)

        done += 1
        await on_progress(done, steps, f"Summarised {done} of {total} parts")
        return digest

    # MAP: all parts at once. If any part fails (after retries) the whole job
    # fails rather than saving a guide with a hole in the middle.
    digests = await _run_all([summarise_part(i, s) for i, s in enumerate(segments)])

    await on_progress(done, steps, "Writing overview and quiz")
    return await _reduce(digests, [(s[0]["timestamp"]) for s in segments], video_id)


async def _reduce(
    digests: list[SegmentDigest], part_starts: list[str], video_id: str
) -> VideoSummaryResponse:
    """
    REDUCE: combine the per-part results. Only the short notes and key
    points are sent, so this call is small and fast even for a 6-hour video.
    """
    parts_text = []
    for i, (digest, start) in enumerate(zip(digests, part_starts)):
        lines = [f"Part {i + 1} (starts {start}):"]
        lines += [f"  - [{n.timestamp}] {n.heading}: {n.summary}" for n in digest.notes]
        lines += [f"  * {p}" for p in digest.key_points]
        parts_text.append("\n".join(lines))

    prompt = (
        "Below are notes from consecutive parts of one long lecture. Write a "
        "title and overview for the whole lecture and a quiz whose questions "
        "are spread across all parts. Every correct_answer must be copied "
        "exactly from its options.\n\n" + "\n\n".join(parts_text)
    )
    final = await _generate(prompt, FinalDigest, max_output_tokens=4096)

    all_notes = [note for d in digests for note in d.notes]
    return _build_summary(video_id, final.title, final.overview, all_notes, final.quiz)


# ------------------------------------------- fallback: Gemini watches video


async def summarize_video_url(
    video_id: str, duration: int | None, on_progress: ProgressCallback
) -> VideoSummaryResponse:
    """
    Used when there is no transcript (or YouTube blocks our IP). Gemini can
    read a public YouTube URL directly.

    Long videos are cut into clips with start/end offsets and run through
    the same map-reduce as transcripts. If we don't know the length we send
    the whole video in one go at low resolution (fits ~2.5 hours).
    """
    url = f"https://www.youtube.com/watch?v={video_id}"
    clip = settings.VIDEO_SEGMENT_SECONDS

    if not duration or duration <= clip:
        await on_progress(0, 1, "Gemini is watching the video")
        prompt = (
            "Create a study guide for this video. start_seconds of each note "
            "must be where that topic starts in the video, and timestamp the "
            "same time as MM:SS or HH:MM:SS. Every correct_answer must be "
            "copied exactly from its options."
        )
        contents = types.Content(
            parts=[types.Part(file_data=types.FileData(file_uri=url)), types.Part(text=prompt)]
        )
        digest = await _generate(
            contents, SinglePassDigest, max_output_tokens=8192, low_media_resolution=True
        )
        await on_progress(1, 1, "Done")
        limit = duration or 10**9
        notes = [_clamp_note(n, 0, limit) for n in digest.notes]
        return _build_summary(video_id, digest.title, digest.overview, notes, digest.quiz)

    clips = [(start, min(start + clip, duration)) for start in range(0, duration, clip)]
    total = len(clips)
    steps = total + 1
    done = 0
    await on_progress(0, steps, f"Gemini is watching {total} clips in parallel")

    async def summarise_clip(index: int, start: int, end: int) -> SegmentDigest:
        nonlocal done
        prompt = (
            f"This is clip {index + 1} of {total} of a lecture, covering "
            f"{format_timestamp(start)} to {format_timestamp(end)} of the full "
            "video. Write notes for this clip. start_seconds must be measured "
            "from the start of the FULL video."
        )
        contents = types.Content(
            parts=[
                types.Part(
                    file_data=types.FileData(file_uri=url),
                    video_metadata=types.VideoMetadata(start_offset=f"{start}s", end_offset=f"{end}s"),
                ),
                types.Part(text=prompt),
            ]
        )
        digest = await _generate(
            contents, SegmentDigest, max_output_tokens=4096, low_media_resolution=True
        )
        digest.notes = [_clamp_note(n, start, end) for n in digest.notes]
        done += 1
        await on_progress(done, steps, f"Watched {done} of {total} clips")
        return digest

    digests = await _run_all([summarise_clip(i, s, e) for i, (s, e) in enumerate(clips)])
    await on_progress(done, steps, "Writing overview and quiz")
    return await _reduce(digests, [format_timestamp(s) for s, _ in clips], video_id)


# ------------------------------------------------------ cleaning the output
#
# The JSON schema guarantees the SHAPE of Gemini's answer, not that the
# content makes sense. These helpers fix the things a model can get wrong.


def _snap_to_chunks(notes: list[TimestampedNote], chunks: list[dict]) -> list[TimestampedNote]:
    """
    Move every note's start time to the start of the closest real transcript
    chunk inside the part it came from. This makes timestamps trustworthy
    even if the model makes one up, and keeps notes from part 3 from
    pointing into part 7.
    """
    starts = [c["start_seconds"] for c in chunks]
    for note in notes:
        target = min(max(note.start_seconds, starts[0]), starts[-1])
        i = bisect.bisect_left(starts, target)
        # Pick whichever neighbour (i-1 or i) is closer to the target.
        candidates = [starts[j] for j in (i - 1, i) if 0 <= j < len(starts)]
        note.start_seconds = min(candidates, key=lambda s: abs(s - target))
        note.timestamp = format_timestamp(note.start_seconds)
    return notes


def _clamp_note(note: TimestampedNote, start: int, end: int) -> TimestampedNote:
    """
    Keep a note from a video clip inside that clip's time range. Models
    sometimes count from the start of the clip instead of the start of the
    video; a time smaller than the clip start is treated that way.
    """
    seconds = note.start_seconds
    if seconds < start:
        seconds += start
    note.start_seconds = min(max(seconds, start), max(end - 1, start))
    note.timestamp = format_timestamp(note.start_seconds)
    return note


def _fix_quiz(quiz: list[QuizQuestion], video_id: str) -> list[QuizQuestion]:
    """Keep only questions with 4 options and an answer that is one of them."""
    valid = []
    for q in quiz:
        if len(q.options) != 4:
            logger.warning("Dropping quiz question with %d options (%s)", len(q.options), video_id)
            continue
        if q.correct_answer not in q.options:
            # Common near miss: different case or extra spaces. Repair it.
            match = next(
                (o for o in q.options if o.strip().lower() == q.correct_answer.strip().lower()),
                None,
            )
            if match is None:
                logger.warning("Dropping quiz question with unknown answer (%s)", video_id)
                continue
            q.correct_answer = match
        valid.append(q)
    return valid


def _build_summary(
    video_id: str,
    title: str,
    overview: str,
    notes: list[TimestampedNote],
    quiz: list[QuizQuestion],
) -> VideoSummaryResponse:
    """Assemble the final response and apply the last clean-ups."""
    # Sort by time and drop exact duplicates (same moment and same heading).
    seen = set()
    unique_notes = []
    for note in sorted(notes, key=lambda n: n.start_seconds):
        key = (note.start_seconds, note.heading.strip().lower())
        if key not in seen:
            seen.add(key)
            unique_notes.append(note)

    if not unique_notes:
        raise LLMError("Gemini didn't return any notes for this video.")

    return VideoSummaryResponse(
        video_id=video_id,
        title=title.strip()[:255],  # matches the String(255) DB column
        overview=overview.strip(),
        notes=unique_notes,
        quiz=_fix_quiz(quiz, video_id),
    )
