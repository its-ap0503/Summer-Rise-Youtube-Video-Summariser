"""
Pydantic models that describe the data going in and out of the app.

There are two groups:

1. API models (VideoRequest, VideoSummaryResponse, JobResponse) - what the
   browser sends and receives. VideoSummaryResponse is also what we store in
   Redis and PostgreSQL, so changing it changes the stored format.

2. LLM models (SegmentDigest, FinalDigest) - the exact JSON shapes we ask
   Gemini to return. Gemini's "structured output" mode is given these
   classes as a schema, so its reply is guaranteed to parse into them.
   The `description` texts are read by the model, so they double as
   instructions.
"""

from enum import Enum

from pydantic import BaseModel, Field

# ============================================================== API models


class VideoRequest(BaseModel):
    url: str = Field(
        ...,
        max_length=500,
        description="Any common YouTube link: watch, youtu.be, shorts, embed or live.",
        examples=["https://www.youtube.com/watch?v=dQw4w9WgXcQ"],
    )


class TimestampedNote(BaseModel):
    timestamp: str = Field(..., description="Start time shown in the UI, MM:SS or HH:MM:SS.")
    start_seconds: int = Field(..., description="Start time in whole seconds from the start of the video.")
    heading: str = Field(..., description="Short title of this topic (max ~8 words).")
    summary: str = Field(..., description="2-3 sentence explanation of this topic.")


class QuizQuestion(BaseModel):
    question: str = Field(..., description="Question testing understanding of a key idea.")
    options: list[str] = Field(..., description="Exactly 4 answer options.")
    correct_answer: str = Field(..., description="Copied exactly from one of the options.")
    explanation: str = Field(..., description="Why the correct answer is right.")


class VideoSummaryResponse(BaseModel):
    """The finished study guide for one video."""

    video_id: str = Field(..., description="11-character YouTube video id.")
    title: str = Field(..., description="Descriptive title of the video.")
    overview: str = Field(..., description="3-sentence overview of the whole video.")
    notes: list[TimestampedNote] = Field(..., description="Notes in chronological order.")
    quiz: list[QuizQuestion] = Field(..., description="Multiple choice revision questions.")


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class JobResponse(BaseModel):
    """
    What the browser gets back from POST /api/summarize and while polling
    GET /api/jobs/{job_id}.

    The job id is simply the video id: there is never more than one job per
    video, so the browser and the server agree on the id without having to
    store anything extra.
    """

    job_id: str
    status: JobStatus
    # Human readable progress, e.g. "Summarising part 3 of 12".
    stage: str = ""
    progress_done: int = 0
    progress_total: int = 0
    error: str | None = None
    # Only set when status == "done".
    summary: VideoSummaryResponse | None = None


# ============================================================== LLM models


class SinglePassDigest(BaseModel):
    """What Gemini returns for a short video summarised in one call."""

    title: str = Field(..., description="Descriptive title of the video.")
    overview: str = Field(..., description="3-sentence overview of the whole video.")
    notes: list[TimestampedNote] = Field(
        ..., description="Chronological notes. Use the start times given in the transcript."
    )
    quiz: list[QuizQuestion] = Field(..., description="3 to 5 multiple choice questions.")


class SegmentDigest(BaseModel):
    """What Gemini returns for ONE part of a long video (the "map" step)."""

    notes: list[TimestampedNote] = Field(
        ...,
        description="2 to 5 notes covering this part in order. Use the start times given in the transcript.",
    )
    key_points: list[str] = Field(
        ...,
        description="3 to 6 one-sentence facts or ideas from this part that would make good exam questions.",
    )


class FinalDigest(BaseModel):
    """What Gemini returns when combining all parts (the "reduce" step)."""

    title: str = Field(..., description="Descriptive title for the whole video.")
    overview: str = Field(..., description="3-sentence overview of the whole video.")
    quiz: list[QuizQuestion] = Field(
        ..., description="5 to 8 questions spread across the whole video."
    )
