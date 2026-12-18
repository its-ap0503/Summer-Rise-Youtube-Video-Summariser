"""
Run the real app (real PostgreSQL, real Redis, real HTTP server) with only
YouTube and Gemini replaced by fakes. Useful for clicking through the UI
without an API key:

    python -m tests.e2e.serve_with_fakes      # then open http://localhost:8000

Any video id works; its length in minutes is taken from FAKE_MINUTES
(default 180, i.e. a 3-hour lecture).
"""

import os

import uvicorn

from app import main
from app.services import llm_service, pipeline
from tests.fakes import FakeGemini, make_transcript

minutes = int(os.getenv("FAKE_MINUTES", "180"))
fake = FakeGemini(delay=float(os.getenv("FAKE_GEMINI_DELAY", "0.5")))

llm_service._get_client = lambda: fake
pipeline.fetch_raw_transcript = lambda video_id: make_transcript(minutes)

if __name__ == "__main__":
    uvicorn.run(main.app, host="127.0.0.1", port=int(os.getenv("PORT", "8000")))
