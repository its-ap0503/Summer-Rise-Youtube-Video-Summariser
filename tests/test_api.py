"""
End-to-end tests of the HTTP API with Redis faked in memory and the
database replaced by a dict. YouTube and Gemini are faked too.
"""

import time

import pytest
from fastapi.testclient import TestClient

from app import main
from app.services import pipeline, transcript_service
from tests.fakes import make_transcript

VIDEO_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
VIDEO_ID = "dQw4w9WgXcQ"


@pytest.fixture
def db(monkeypatch):
    """Stand-in for PostgreSQL: a dict of video_id -> summary."""
    rows = {}
    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(pipeline, "save_summary", lambda s: rows.__setitem__(s.video_id, s))
    monkeypatch.setattr(main, "get_summary_from_db", lambda _db, vid: rows.get(vid))
    monkeypatch.setattr(main, "get_recent_summaries", lambda _db, limit: [
        {"video_id": v, "title": s.title, "overview": s.overview, "created_at": None} for v, s in rows.items()
    ])
    return rows


@pytest.fixture
def transcript(monkeypatch):
    state = {"minutes": 180, "calls": 0, "error": None}

    def fake_fetch(video_id):
        state["calls"] += 1
        if state["error"]:
            raise state["error"]
        return make_transcript(state["minutes"])

    monkeypatch.setattr(pipeline, "fetch_raw_transcript", fake_fetch)
    monkeypatch.setattr(pipeline, "fetch_video_duration", lambda vid: 90 * 60)
    return state


@pytest.fixture
def client(db, gemini, transcript, monkeypatch):
    # The per-request limiter (slowapi) has its own storage; switch it off so
    # tests don't trip over each other's request counts.
    monkeypatch.setattr(main.limiter, "enabled", False)
    with TestClient(main.app) as c:
        yield c


def wait_for(client, job_id, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "failed"):
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_long_video_full_flow(client, gemini, db):
    # First request: nothing saved, a background job starts.
    r = client.post("/api/summarize", json={"url": VIDEO_URL})
    assert r.status_code == 202
    assert r.json()["job_id"] == VIDEO_ID

    job = wait_for(client, VIDEO_ID)
    assert job["status"] == "done", job
    assert job["summary"]["title"] == "Long lecture"
    assert VIDEO_ID in db

    # Second request: served from cache immediately, no new Gemini calls.
    calls_before = len(gemini.calls)
    r = client.post("/api/summarize", json={"url": f"https://youtu.be/{VIDEO_ID}"})
    assert r.status_code == 200
    assert r.json()["status"] == "done"
    assert len(gemini.calls) == calls_before

    # History and the direct summary endpoint see it too.
    assert client.get("/api/history").json()["items"][0]["video_id"] == VIDEO_ID
    assert client.get(f"/api/summaries/{VIDEO_ID}").json()["video_id"] == VIDEO_ID


def test_same_video_twice_starts_only_one_job(client, gemini, transcript):
    gemini.delay = 0.05
    first = client.post("/api/summarize", json={"url": VIDEO_URL})
    second = client.post("/api/summarize", json={"url": VIDEO_URL})
    assert first.status_code == second.status_code == 202
    wait_for(client, VIDEO_ID)
    assert transcript["calls"] == 1
    assert gemini.calls.count("FinalDigest") == 1


def test_db_hit_refills_redis(client, db, gemini):
    client.post("/api/summarize", json={"url": VIDEO_URL})
    wait_for(client, VIDEO_ID)
    from app.services import cache_service
    cache_service.redis_client.flushall()

    r = client.post("/api/summarize", json={"url": VIDEO_URL})
    assert r.status_code == 200
    assert cache_service.get_cached_summary(VIDEO_ID) is not None


def test_no_transcript_falls_back_to_gemini_watching(client, gemini, transcript):
    transcript["error"] = transcript_service.NoTranscriptError("none")
    client.post("/api/summarize", json={"url": VIDEO_URL})
    job = wait_for(client, VIDEO_ID)
    assert job["status"] == "done"
    # 90 minute video, 20 minute clips -> 5 clips + combine.
    assert gemini.calls.count("SegmentDigest") == 5


def test_unavailable_video_fails_with_message(client, transcript):
    transcript["error"] = ValueError("This video is unavailable (private, removed or region locked).")
    client.post("/api/summarize", json={"url": VIDEO_URL})
    job = wait_for(client, VIDEO_ID)
    assert job["status"] == "failed"
    assert "unavailable" in job["error"]


def test_too_long_video_is_refused(client, transcript):
    transcript["minutes"] = 7 * 60
    client.post("/api/summarize", json={"url": VIDEO_URL})
    job = wait_for(client, VIDEO_ID)
    assert job["status"] == "failed" and "maximum" in job["error"]


def test_gemini_outage_fails_cleanly_and_can_retry(client, gemini, db):
    gemini.fail_on_call = 2
    client.post("/api/summarize", json={"url": VIDEO_URL})
    job = wait_for(client, VIDEO_ID)
    assert job["status"] == "failed"
    assert VIDEO_ID not in db  # nothing half-finished is saved

    # The lock was released, so a retry starts a fresh job and succeeds.
    gemini.fail_on_call = None
    assert client.post("/api/summarize", json={"url": VIDEO_URL}).status_code == 202
    job = wait_for(client, VIDEO_ID)
    assert job["status"] == "done", job


def test_invalid_url_is_rejected(client):
    r = client.post("/api/summarize", json={"url": "https://vimeo.com/1"})
    assert r.status_code == 400
    assert client.get("/api/jobs/bad").status_code == 400


def test_unknown_job_and_summary_are_404(client):
    assert client.get("/api/jobs/aaaaaaaaaaa").status_code == 404
    assert client.get("/api/summaries/aaaaaaaaaaa").status_code == 404


def test_new_job_rate_limit(client, monkeypatch):
    monkeypatch.setattr(main.settings, "RATE_LIMIT_MAX_REQUESTS", 2)
    ids = ["aaaaaaaaaa1", "aaaaaaaaaa2", "aaaaaaaaaa3"]
    codes = [client.post("/api/summarize", json={"url": f"https://youtu.be/{i}"}).status_code for i in ids]
    assert codes == [202, 202, 429]


def test_interrupted_job_is_reported_as_failed(client):
    import asyncio
    from app.schemas.video import JobResponse, JobStatus
    from app.services import job_store

    # A "running" job whose worker died: the record exists but no lock.
    asyncio.run(job_store.save_job(JobResponse(job_id=VIDEO_ID, status=JobStatus.RUNNING)))
    job = client.get(f"/api/jobs/{VIDEO_ID}").json()
    assert job["status"] == "failed" and "interrupted" in job["error"]


def test_frontend_is_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "Summer-Rise" in r.text
