"""
Stand-ins for YouTube and Gemini so the whole pipeline can be tested
offline, quickly and for free.

FakeGemini reads the "[MM:SS | 123s]" markers in the prompt and answers
with schema-valid objects built from them, the way the real model would.
It records every call so tests can check how many were made and how many
ran at the same time.
"""

import asyncio
import re
from types import SimpleNamespace

from app.schemas.video import (
    FinalDigest,
    QuizQuestion,
    SegmentDigest,
    SinglePassDigest,
    TimestampedNote,
)

LINE_RE = re.compile(r"\[(\d[\d:]*) \| (\d+)s\]")


def make_transcript(minutes: int, line_seconds: int = 5) -> list[dict]:
    """A fake raw transcript: one caption line every `line_seconds`."""
    return [
        {"text": f"Sentence about topic {t // 600} at second {t}.", "start": float(t), "duration": float(line_seconds)}
        for t in range(0, minutes * 60, line_seconds)
    ]


def _quiz(n: int) -> list[QuizQuestion]:
    return [
        QuizQuestion(
            question=f"Question {i + 1}?",
            options=["A", "B", "C", "D"],
            correct_answer="B",
            explanation="Because B.",
        )
        for i in range(n)
    ]


class FakeGemini:
    def __init__(self, delay: float = 0.0, fail_on_call: int | None = None):
        self.delay = delay
        self.fail_on_call = fail_on_call
        self.calls: list[str] = []
        self.in_flight = 0
        self.max_in_flight = 0
        # Mimic the client.aio.models.generate_content(...) attribute path.
        self.aio = SimpleNamespace(models=SimpleNamespace(generate_content=self._generate))

    async def _generate(self, model, contents, config):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.delay)
            self.calls.append(config.response_schema.__name__)
            if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
                raise RuntimeError("503 UNAVAILABLE")
            text = contents if isinstance(contents, str) else contents.parts[-1].text
            return SimpleNamespace(parsed=self._answer(config.response_schema, text))
        finally:
            self.in_flight -= 1

    def _answer(self, schema, prompt: str):
        seconds = [int(s) for _, s in LINE_RE.findall(prompt)]
        # One note every ~5 minutes of transcript, at a slightly "wrong"
        # time (+7 s) so tests can check the snapping to real chunks.
        picks = seconds[:: max(len(seconds) // 3, 1)] or [0]
        notes = [
            TimestampedNote(timestamp="00:00", start_seconds=s + 7, heading=f"Topic at {s}", summary="Details.")
            for s in picks
        ]
        if schema is SinglePassDigest:
            return SinglePassDigest(title="Short lecture", overview="Overview.", notes=notes, quiz=_quiz(4))
        if schema is SegmentDigest:
            return SegmentDigest(notes=notes, key_points=["Point one.", "Point two.", "Point three."])
        if schema is FinalDigest:
            return FinalDigest(title="Long lecture", overview="Overview of everything.", quiz=_quiz(6))
        raise AssertionError(f"unexpected schema {schema}")
