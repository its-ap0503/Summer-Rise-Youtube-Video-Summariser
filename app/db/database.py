"""
PostgreSQL: the permanent store (L2). Redis forgets a summary after 24
hours; PostgreSQL keeps it for good and also powers the history sidebar.

Table design: one row per video.
  - video_id is the primary key, so looking up a video is a single index hit.
  - title / overview are normal columns because the sidebar lists them.
  - notes / quiz are JSONB: they are always read and written as a whole
    together with their video, so splitting them into child tables would
    only add JOINs without any benefit.
  - created_at has an index because the sidebar sorts by it.
"""

import logging
from collections.abc import Generator
from datetime import datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import DateTime, String, Text, create_engine, func, select, text
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.core.config import settings
from app.schemas.video import VideoSummaryResponse

logger = logging.getLogger(__name__)

# Render/Heroku hand out URLs starting with "postgres://", which SQLAlchemy
# no longer accepts. Rewrite it and pick the psycopg (v3) driver explicitly.
_db_url = settings.DATABASE_URL
for old in ("postgres://", "postgresql://"):
    if _db_url.startswith(old):
        _db_url = "postgresql+psycopg://" + _db_url[len(old):]
        break

# The engine owns a pool of open connections that requests borrow and
# return, instead of opening a new TCP + TLS connection every time.
engine = create_engine(
    _db_url,
    pool_pre_ping=True,  # test a pooled connection before using it (DB restarts, idle timeouts)
    pool_size=5,
    max_overflow=10,
    pool_recycle=1800,  # replace connections older than 30 min
    connect_args={"connect_timeout": 5},  # fail fast if the DB is unreachable
)

SessionLocal = sessionmaker(bind=engine, autoflush=False)


class Base(DeclarativeBase):
    pass


class VideoSummaryModel(Base):
    __tablename__ = "video_summaries"

    video_id: Mapped[str] = mapped_column(String(11), primary_key=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    overview: Mapped[str] = mapped_column(Text, nullable=False)
    notes: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    quiz: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )


def init_db() -> None:
    """
    Create the table if it doesn't exist yet. A database outage at startup
    is logged instead of crashing the app: summaries still work through
    Redis and Gemini, and the sidebar comes back once the DB does.
    """
    try:
        Base.metadata.create_all(bind=engine)
    except SQLAlchemyError as e:
        logger.error("Could not initialise the database: %s", e)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency: one session per request, always closed afterwards."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_summary_from_db(db: Session, video_id: str) -> VideoSummaryResponse | None:
    try:
        record = db.get(VideoSummaryModel, video_id)
    except SQLAlchemyError as e:
        logger.error("DB read failed for %s: %s", video_id, e)
        return None

    if record is None:
        return None

    try:
        return VideoSummaryResponse(
            video_id=record.video_id,
            title=record.title,
            overview=record.overview,
            notes=record.notes,
            quiz=record.quiz,
        )
    except ValidationError as e:
        # Row written by an incompatible older version: regenerate it.
        logger.warning("Stored summary for %s has an outdated format: %s", video_id, e)
        return None


def save_summary(summary: VideoSummaryResponse) -> None:
    """
    Insert or update the row for this video ("upsert").

    Opens its own session because it's called from a background job, after
    the HTTP request that started the job has already finished.

    INSERT ... ON CONFLICT DO UPDATE is a single atomic statement, so two
    workers saving the same video at the same time can't crash on a
    duplicate primary key.
    """
    values = {
        "video_id": summary.video_id,
        "title": summary.title,
        "overview": summary.overview,
        "notes": [n.model_dump() for n in summary.notes],
        "quiz": [q.model_dump() for q in summary.quiz],
    }
    stmt = insert(VideoSummaryModel).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=[VideoSummaryModel.video_id],
        set_={k: stmt.excluded[k] for k in values if k != "video_id"},
    )
    try:
        with SessionLocal() as db, db.begin():
            db.execute(stmt)
    except SQLAlchemyError as e:
        # Not fatal: the user still gets the summary and Redis caches it.
        logger.error("DB save failed for %s: %s", summary.video_id, e)


def get_recent_summaries(db: Session, limit: int = 20) -> list[dict[str, Any]]:
    """Newest first. Only selects the small columns, never the JSONB blobs."""
    stmt = (
        select(
            VideoSummaryModel.video_id,
            VideoSummaryModel.title,
            VideoSummaryModel.overview,
            VideoSummaryModel.created_at,
        )
        .order_by(VideoSummaryModel.created_at.desc())
        .limit(limit)
    )
    try:
        rows = db.execute(stmt).all()
    except SQLAlchemyError as e:
        logger.error("DB history query failed: %s", e)
        return []

    return [
        {
            "video_id": row.video_id,
            "title": row.title,
            "overview": row.overview,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


def db_is_up() -> bool:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except SQLAlchemyError:
        return False
