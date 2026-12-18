import pytest

from app.services.transcript_service import (
    extract_video_id,
    format_timestamp,
    split_into_segments,
    transcript_duration,
    window_transcript,
)
from tests.fakes import make_transcript


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com/watch?v=dQw4w9WgXcQ&t=42s",
        "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ?si=abc",
        "https://www.youtube.com/shorts/dQw4w9WgXcQ",
        "https://www.youtube.com/embed/dQw4w9WgXcQ",
        "https://www.youtube.com/live/dQw4w9WgXcQ",
        "  https://www.youtube.com/watch?v=dQw4w9WgXcQ  ",
    ],
)
def test_extract_video_id_accepts_common_formats(url):
    assert extract_video_id(url) == "dQw4w9WgXcQ"


@pytest.mark.parametrize(
    "url",
    [
        "https://vimeo.com/123456",
        "https://www.youtube.com/watch?v=short",
        "https://evil-youtube.com/watch?v=dQw4w9WgXcQ",
        "not a url",
        "",
    ],
)
def test_extract_video_id_rejects_others(url):
    with pytest.raises(ValueError):
        extract_video_id(url)


def test_format_timestamp():
    assert format_timestamp(0) == "00:00"
    assert format_timestamp(125.9) == "02:05"
    assert format_timestamp(3725) == "01:02:05"


def test_window_transcript_groups_lines_into_minutes():
    chunks = window_transcript(make_transcript(minutes=10))
    assert len(chunks) == 10
    assert [c["start_seconds"] for c in chunks[:3]] == [0, 60, 120]
    assert chunks[1]["timestamp"] == "01:00"
    # No caption text is lost.
    assert sum(c["text"].count("Sentence") for c in chunks) == 120


def test_window_transcript_skips_empty_lines():
    raw = [{"text": " ", "start": 0.0}, {"text": "hi\nthere", "start": 3.0}]
    assert window_transcript(raw) == [{"start_seconds": 3, "timestamp": "00:03", "text": "hi there"}]
    assert window_transcript([]) == []


def test_split_into_segments_for_three_hour_video():
    chunks = window_transcript(make_transcript(minutes=180))
    segments = split_into_segments(chunks, segment_seconds=12 * 60)
    assert len(segments) == 15
    assert all(len(s) == 12 for s in segments)
    # Every chunk ends up in exactly one segment, in order.
    assert [c for s in segments for c in s] == chunks


def test_transcript_duration():
    assert transcript_duration(make_transcript(minutes=2)) == 120
    assert transcript_duration([]) == 0
