import pytest

from app.core.config import settings
from app.schemas.video import QuizQuestion, TimestampedNote
from app.services import llm_service
from app.services.llm_service import LLMError, summarize_transcript, summarize_video_url
from app.services.transcript_service import window_transcript
from tests.fakes import make_transcript


async def no_progress(done, total, stage):
    pass


async def test_short_video_uses_one_call(gemini):
    chunks = window_transcript(make_transcript(minutes=10))
    summary = await summarize_transcript(chunks, "abcdefghijk", no_progress)

    assert gemini.calls == ["SinglePassDigest"]
    assert summary.video_id == "abcdefghijk"
    assert summary.title == "Short lecture"
    assert len(summary.quiz) == 4


async def test_three_hour_video_uses_parallel_map_reduce(gemini):
    gemini.delay = 0.05
    chunks = window_transcript(make_transcript(minutes=180))
    progress = []

    async def record(done, total, stage):
        progress.append((done, total))

    summary = await summarize_transcript(chunks, "abcdefghijk", record)

    # 15 parts of 12 minutes, then one combine call.
    assert gemini.calls.count("SegmentDigest") == 15
    assert gemini.calls[-1] == "FinalDigest"
    # Parts really ran at the same time, but never above the cap.
    assert 1 < gemini.max_in_flight <= settings.LLM_MAX_CONCURRENCY
    assert summary.title == "Long lecture"
    assert len(summary.quiz) == 6
    # Progress went from 0 to all parts done, out of parts + 1 steps.
    assert progress[0] == (0, 16) and (15, 16) in progress


async def test_notes_snap_to_real_chunks_and_stay_sorted(gemini):
    chunks = window_transcript(make_transcript(minutes=180))
    chunk_starts = {c["start_seconds"] for c in chunks}

    summary = await summarize_transcript(chunks, "abcdefghijk", no_progress)

    starts = [n.start_seconds for n in summary.notes]
    assert starts == sorted(starts)
    # The fake model is 7 s off on purpose; every note must be moved onto
    # the start of a real chunk, with a matching display timestamp.
    assert set(starts) <= chunk_starts
    assert all(n.timestamp == llm_service.format_timestamp(n.start_seconds) for n in summary.notes)
    # Notes cover the whole video, not just the start.
    assert starts[-1] > 170 * 60


async def test_failed_part_fails_the_whole_job(gemini):
    gemini.fail_on_call = 3
    chunks = window_transcript(make_transcript(minutes=180))
    with pytest.raises(LLMError):
        await summarize_transcript(chunks, "abcdefghijk", no_progress)
    # The combine step never ran.
    assert "FinalDigest" not in gemini.calls


async def test_no_transcript_long_video_is_cut_into_clips(gemini):
    summary = await summarize_video_url("abcdefghijk", duration=2 * 60 * 60, on_progress=no_progress)
    clips = 2 * 60 * 60 // settings.VIDEO_SEGMENT_SECONDS
    assert gemini.calls.count("SegmentDigest") == clips
    assert gemini.calls[-1] == "FinalDigest"
    # Each clip's note (at clip-relative 7 s) is moved into that clip.
    assert [n.start_seconds for n in summary.notes] == [
        i * settings.VIDEO_SEGMENT_SECONDS + 7 for i in range(clips)
    ]


async def test_no_transcript_unknown_length_uses_one_call(gemini):
    await summarize_video_url("abcdefghijk", duration=None, on_progress=no_progress)
    assert gemini.calls == ["SinglePassDigest"]


def test_fix_quiz_repairs_case_and_drops_bad_questions():
    good = QuizQuestion(question="q", options=["Alpha", "Beta", "Gamma", "Delta"], correct_answer=" beta ", explanation="")
    wrong_answer = QuizQuestion(question="q", options=["a", "b", "c", "d"], correct_answer="e", explanation="")
    three_options = QuizQuestion(question="q", options=["a", "b", "c"], correct_answer="a", explanation="")

    fixed = llm_service._fix_quiz([good, wrong_answer, three_options], "abcdefghijk")
    assert len(fixed) == 1 and fixed[0].correct_answer == "Beta"


def test_build_summary_removes_duplicate_notes():
    note = TimestampedNote(timestamp="01:00", start_seconds=60, heading="Intro", summary="x")
    dup = TimestampedNote(timestamp="01:00", start_seconds=60, heading="intro ", summary="y")
    summary = llm_service._build_summary("abcdefghijk", " Title ", "o", [note, dup], [])
    assert len(summary.notes) == 1 and summary.title == "Title"


def test_build_summary_without_notes_is_an_error():
    with pytest.raises(LLMError):
        llm_service._build_summary("abcdefghijk", "t", "o", [], [])
