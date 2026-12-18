import fakeredis
import pytest

from app.services import cache_service, job_store, llm_service
from tests.fakes import FakeGemini


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch):
    """Every test gets a fresh, empty in-memory Redis (sync and async)."""
    server = fakeredis.FakeServer()
    monkeypatch.setattr(cache_service, "redis_client", fakeredis.FakeRedis(server=server, decode_responses=True))
    monkeypatch.setattr(job_store, "_redis", fakeredis.FakeAsyncRedis(server=server, decode_responses=True))
    return server


@pytest.fixture
def gemini(monkeypatch):
    fake = FakeGemini()
    monkeypatch.setattr(llm_service, "_get_client", lambda: fake)
    # The semaphore belongs to an event loop; each test has its own loop.
    monkeypatch.setattr(llm_service, "_semaphore", None)
    return fake
