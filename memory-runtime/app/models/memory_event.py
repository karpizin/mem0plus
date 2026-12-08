from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class MemoryEvent(Base):
    __tablename__ = "memory_events"
    __table_args__ = (
        Index(
            "uq_memory_events_namespace_agent_space_dedupe",
            "namespace_id",
            "agent_id",
            "space_id",
            "dedupe_key",
            unique=True,
            sqlite_where=text("agent_id IS NOT NULL AND space_id IS NOT NULL AND dedupe_key IS NOT NULL"),
            postgresql_where=text("agent_id IS NOT NULL AND space_id IS NOT NULL AND dedupe_key IS NOT NULL"),
        ),
        Index(
            "uq_memory_events_namespace_agent_dedupe_without_space",
            "namespace_id",
            "agent_id",
            "dedupe_key",
            unique=True,
            sqlite_where=text("agent_id IS NOT NULL AND space_id IS NULL AND dedupe_key IS NOT NULL"),
            postgresql_where=text("agent_id IS NOT NULL AND space_id IS NULL AND dedupe_key IS NOT NULL"),
        ),
        Index(
            "uq_memory_events_namespace_space_dedupe_without_agent",
            "namespace_id",
            "space_id",
            "dedupe_key",
            unique=True,
            sqlite_where=text("agent_id IS NULL AND space_id IS NOT NULL AND dedupe_key IS NOT NULL"),
            postgresql_where=text("agent_id IS NULL AND space_id IS NOT NULL AND dedupe_key IS NOT NULL"),
        ),
        Index(
            "uq_memory_events_namespace_dedupe_without_agent_space",
            "namespace_id",
            "dedupe_key",
            unique=True,
            sqlite_where=text("agent_id IS NULL AND space_id IS NULL AND dedupe_key IS NOT NULL"),
            postgresql_where=text("agent_id IS NULL AND space_id IS NULL AND dedupe_key IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    namespace_id: Mapped[str] = mapped_column(String(36), ForeignKey("namespaces.id"), index=True)
    agent_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("agents.id"), nullable=True, index=True)
    space_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("memory_spaces.id"), nullable=True, index=True)
    session_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    project_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_system: Mapped[str] = mapped_column(String(100))
    event_type: Mapped[str] = mapped_column(String(100))
    event_origin: Mapped[str] = mapped_column(String(50), default="user_input")
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    event_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    dedupe_key: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
