from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone
from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import func, select

import app.models.memory_event as memory_event_model
import app.services.ingestion as ingestion_module
from app.config import get_settings
from app.database import Base, get_engine, get_session_factory, reset_database_caches
from app.main import create_app
from app.models.audit_log import AuditLog
from app.models.episode import Episode
from app.models.job import Job
from app.models.memory_event import MemoryEvent
from app.models.memory_unit import MemoryUnit
from app.workers.runner import WorkerRunner


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def test_equal_instants_with_different_offsets_have_one_stable_order(monkeypatch) -> None:
    monkeypatch.setattr(
        ingestion_module,
        "_utcnow",
        lambda: datetime(2031, 1, 1, 9, 0, tzinfo=timezone.utc),
    )
    event_ids = iter(
        (
            UUID("00000000-0000-0000-0000-000000000001"),
            UUID("00000000-0000-0000-0000-000000000002"),
        )
    )
    monkeypatch.setattr(memory_event_model, "uuid4", lambda: next(event_ids))

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "timezone-equivalent-events.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        try:
            with TestClient(create_app()) as client:
                context = client.post(
                    "/v1/adapters/bunkerai/bootstrap",
                    json={
                        "namespace_name": "bunkerai:time:equivalent-offsets",
                        "agent_name": "planner",
                        "external_ref": "bunkerai:time:equivalent-offsets",
                    },
                ).json()
                namespace_id = context["namespace_id"]
                agent_id = context["agent_id"]

                def ingest(*, content: str, timestamp: str, dedupe_key: str):
                    response = client.post(
                        "/v1/adapters/bunkerai/events",
                        json={
                            "namespace_id": namespace_id,
                            "agent_id": agent_id,
                            "session_id": "time-01",
                            "event_type": "architecture_decision",
                            "event_origin": "user_input",
                            "timestamp": timestamp,
                            "space_hint": "project-space",
                            "messages": [{"role": "user", "content": content}],
                            "metadata": {},
                            "dedupe_key": dedupe_key,
                        },
                    )
                    assert response.status_code == 201
                    return response.json()["event"]

                durable_fact = "We use Postgres as the primary database for memory-runtime."

                first = ingest(
                    content=durable_fact,
                    timestamp="2031-01-01T12:00:00+03:00",
                    dedupe_key="time-01:first-fact",
                )
                retry = ingest(
                    content=durable_fact,
                    timestamp="2031-01-01T05:00:00-04:00",
                    dedupe_key="time-01:first-fact",
                )
                second = ingest(
                    content=durable_fact,
                    timestamp="2031-01-01T05:00:00-04:00",
                    dedupe_key="time-01:second-fact",
                )

                assert first["id"] == retry["id"]
                assert first["episode_id"] == retry["episode_id"]
                assert first["id"] < second["id"]

                while WorkerRunner.run_pending_jobs(worker_id="time-01-worker"):
                    pass

            expected_instant = datetime(2031, 1, 1, 9, 0, tzinfo=timezone.utc)
            with get_session_factory()() as session:
                events = list(
                    session.execute(
                        select(MemoryEvent)
                        .where(MemoryEvent.namespace_id == namespace_id)
                        .order_by(MemoryEvent.id.asc())
                    ).scalars()
                )
                active_memories = list(
                    session.execute(
                        select(MemoryUnit).where(
                            MemoryUnit.namespace_id == namespace_id,
                            MemoryUnit.status == "active",
                        )
                    ).scalars()
                )
                stale_count = session.scalar(
                    select(func.count(AuditLog.id)).where(
                        AuditLog.namespace_id == namespace_id,
                        AuditLog.action == "memory_candidate_discarded_stale",
                    )
                )
                supersede_count = session.scalar(
                    select(func.count(AuditLog.id)).where(
                        AuditLog.namespace_id == namespace_id,
                        AuditLog.action == "memory_unit_superseded",
                    )
                )
                episode_count = session.scalar(
                    select(func.count(Episode.id)).where(Episode.namespace_id == namespace_id)
                )
                job_count = session.scalar(select(func.count(Job.id)))

            assert len(events) == 2
            assert {_as_utc(event.event_ts) for event in events} == {expected_instant}
            assert episode_count == 2
            assert job_count == 4
            assert len(active_memories) == 1
            assert active_memories[0].content == durable_fact
            assert stale_count == 0
            assert supersede_count == 0
        finally:
            reset_database_caches()
            for key in (
                "MEMORY_RUNTIME_POSTGRES_DSN",
                "MEMORY_RUNTIME_AUTO_CREATE_TABLES",
                "MEMORY_RUNTIME_ENV",
            ):
                os.environ.pop(key, None)
            get_settings.cache_clear()
            reset_database_caches()
