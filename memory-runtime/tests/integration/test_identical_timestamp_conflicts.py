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
from app.models.memory_unit import MemoryUnit
from app.workers.runner import WorkerRunner


def test_conflicting_facts_at_same_timestamp_remain_explicitly_conflicted(monkeypatch) -> None:
    monkeypatch.setattr(
        ingestion_module,
        "_utcnow",
        lambda: datetime(2031, 1, 2, tzinfo=timezone.utc),
    )
    event_ids = iter(
        (
            UUID("00000000-0000-0000-0000-000000000001"),
            UUID("00000000-0000-0000-0000-000000000002"),
        )
    )
    monkeypatch.setattr(memory_event_model, "uuid4", lambda: next(event_ids))

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "identical-timestamp-conflicts.db")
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
                        "namespace_name": "bunkerai:time:identical-conflict",
                        "agent_name": "planner",
                        "external_ref": "bunkerai:time:identical-conflict",
                    },
                ).json()
                namespace_id = context["namespace_id"]
                agent_id = context["agent_id"]

                def ingest(*, content: str, dedupe_key: str) -> None:
                    response = client.post(
                        "/v1/adapters/bunkerai/events",
                        json={
                            "namespace_id": namespace_id,
                            "agent_id": agent_id,
                            "session_id": "time-03",
                            "event_type": "architecture_decision",
                            "event_origin": "user_input",
                            "timestamp": "2031-01-01T09:00:00Z",
                            "space_hint": "project-space",
                            "messages": [{"role": "user", "content": content}],
                            "metadata": {},
                            "dedupe_key": dedupe_key,
                        },
                    )
                    assert response.status_code == 201

                facts = {
                    "We use Postgres as the primary database for memory-runtime.",
                    "We do not use Postgres as the primary database for memory-runtime.",
                }
                ingest(content=min(facts), dedupe_key="time-03:first")
                ingest(content=max(facts), dedupe_key="time-03:second")

                while WorkerRunner.run_pending_jobs(worker_id="time-03-worker"):
                    pass

                listed = client.get(
                    "/v1/adapters/bunkerai/memories",
                    params={"namespace_id": namespace_id, "agent_id": agent_id},
                )
                assert listed.status_code == 200
                assert listed.json()["results"] == []

            with get_session_factory()() as session:
                memories = list(
                    session.execute(
                        select(MemoryUnit)
                        .where(MemoryUnit.namespace_id == namespace_id)
                        .order_by(MemoryUnit.content.asc())
                    ).scalars()
                )
                conflict_audits = list(
                    session.execute(
                        select(AuditLog).where(
                            AuditLog.namespace_id == namespace_id,
                            AuditLog.action == "memory_conflict_detected",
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

            assert {memory.content for memory in memories} == facts
            assert {memory.status for memory in memories} == {"conflicted"}
            assert {memory.confidence_score for memory in memories} == {0.0}
            assert len(conflict_audits) == 1
            assert stale_count == 0
            assert supersede_count == 0

            conflict = conflict_audits[0].details_json
            assert set(conflict["conflicting_memory_ids"]) == {
                memory.id for memory in memories
            }
            assert conflict["classification"] == "simultaneous_conflict"
            assert conflict["resolution"] == "requires_later_evidence_or_review"
            assert conflict["candidate_version"]["occurred_at"] == (
                conflict["current_version"]["occurred_at"]
            )
            assert conflict["candidate_version"]["source_id"] != (
                conflict["current_version"]["source_id"]
            )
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
