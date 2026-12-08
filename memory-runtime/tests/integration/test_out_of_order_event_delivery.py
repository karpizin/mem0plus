from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import func, select

import app.services.ingestion as ingestion_module
from app.config import get_settings
from app.database import Base, get_engine, get_session_factory, reset_database_caches
from app.main import create_app
from app.models.audit_log import AuditLog
from app.models.memory_unit import MemoryUnit
from app.workers.runner import WorkerRunner


def test_event_time_and_explicit_correction_priority_control_final_memory(monkeypatch) -> None:
    monkeypatch.setattr(
        ingestion_module,
        "_utcnow",
        lambda: datetime(2031, 1, 5, tzinfo=timezone.utc),
    )
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "out-of-order-events.db")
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
                        "namespace_name": "bunkerai:race:out-of-order",
                        "agent_name": "planner",
                        "external_ref": "bunkerai:race:out-of-order",
                    },
                ).json()
                namespace_id = context["namespace_id"]
                agent_id = context["agent_id"]

                def ingest(*, content: str, timestamp: str, dedupe_key: str, correction: bool = False) -> None:
                    response = client.post(
                        "/v1/adapters/bunkerai/events",
                        json={
                            "namespace_id": namespace_id,
                            "agent_id": agent_id,
                            "session_id": "race-10",
                            "event_type": "architecture_decision",
                            "event_origin": "user_input",
                            "timestamp": timestamp,
                            "space_hint": "project-space",
                            "messages": [{"role": "user", "content": content}],
                            "metadata": {"correction": correction},
                            "dedupe_key": dedupe_key,
                        },
                    )
                    assert response.status_code == 201
                    while WorkerRunner.run_pending_jobs(worker_id=f"worker:{dedupe_key}"):
                        pass

                negative_fact = "We do not use Postgres as the primary database for memory-runtime."
                positive_fact = "We use Postgres as the primary database for memory-runtime."

                ingest(
                    content=negative_fact,
                    timestamp="2031-01-03T00:00:00Z",
                    dedupe_key="race-10:newer-first",
                )
                ingest(
                    content=positive_fact,
                    timestamp="2031-01-01T00:00:00Z",
                    dedupe_key="race-10:older-late",
                )

                with get_session_factory()() as session:
                    active_after_late_event = session.scalar(
                        select(MemoryUnit).where(
                            MemoryUnit.namespace_id == namespace_id,
                            MemoryUnit.status == "active",
                        )
                    )
                    assert active_after_late_event is not None
                    assert active_after_late_event.content == negative_fact

                ingest(
                    content=positive_fact,
                    timestamp="2031-01-02T00:00:00Z",
                    dedupe_key="race-10:explicit-correction",
                    correction=True,
                )
                ingest(
                    content=negative_fact,
                    timestamp="2031-01-04T00:00:00Z",
                    dedupe_key="race-10:newer-unmarked",
                )

            with get_session_factory()() as session:
                active_memories = list(
                    session.execute(
                        select(MemoryUnit).where(
                            MemoryUnit.namespace_id == namespace_id,
                            MemoryUnit.status == "active",
                        )
                    ).scalars()
                )
                memory_count = session.scalar(
                    select(func.count(MemoryUnit.id)).where(MemoryUnit.namespace_id == namespace_id)
                )
                stale_audits = list(
                    session.execute(
                        select(AuditLog)
                        .where(AuditLog.action == "memory_candidate_discarded_stale")
                        .order_by(AuditLog.created_at.asc())
                    ).scalars()
                )
                supersede_count = session.scalar(
                    select(func.count(AuditLog.id)).where(AuditLog.action == "memory_unit_superseded")
                )

            assert len(active_memories) == 1
            assert active_memories[0].content == positive_fact
            assert memory_count == 2
            assert len(stale_audits) == 2
            assert supersede_count == 1
            assert stale_audits[0].details_json["candidate_version"]["priority"] == 0
            assert stale_audits[0].details_json["current_version"]["priority"] == 0
            assert stale_audits[1].details_json["candidate_version"]["priority"] == 0
            assert stale_audits[1].details_json["current_version"]["priority"] == 1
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
