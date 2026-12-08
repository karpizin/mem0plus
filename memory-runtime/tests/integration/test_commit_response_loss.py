from __future__ import annotations

import os
import tempfile
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import get_settings
from app.database import Base, get_engine, get_session_factory, reset_database_caches
from app.main import create_app
from app.models.audit_log import AuditLog
from app.models.episode import Episode
from app.models.job import Job
from app.models.memory_event import MemoryEvent
from app.models.memory_unit import MemoryUnit
from app.services.ingestion import IngestionService
from app.workers.runner import WorkerRunner


def test_retry_after_post_commit_response_loss_reuses_the_original_result() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "post-commit-response-loss.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        try:
            with TestClient(create_app(), raise_server_exceptions=False) as client:
                context_response = client.post(
                    "/v1/adapters/openclaw/bootstrap",
                    json={
                        "namespace_name": "openclaw:race:response-loss",
                        "agent_name": "planner",
                        "external_ref": "openclaw:race:response-loss",
                    },
                )
                assert context_response.status_code == 200
                context = context_response.json()
                payload = {
                    "namespace_id": context["namespace_id"],
                    "agent_id": context["agent_id"],
                    "session_id": "race-08",
                    "event_type": "architecture_decision",
                    "event_origin": "user_input",
                    "space_hint": "project-space",
                    "messages": [
                        {
                            "role": "user",
                            "content": "Remember that committed requests may be retried after response loss.",
                        }
                    ],
                    "dedupe_key": "race-08:post-commit-response-loss",
                }

                original_build_event_read = IngestionService._build_event_read
                response_attempts = 0

                def lose_first_response(event, *, episode_id: str):
                    nonlocal response_attempts
                    response_attempts += 1
                    if response_attempts == 1:
                        raise ConnectionError("simulated connection loss after commit")
                    return original_build_event_read(event, episode_id=episode_id)

                with patch.object(
                    IngestionService,
                    "_build_event_read",
                    staticmethod(lose_first_response),
                ):
                    lost_response = client.post("/v1/adapters/openclaw/events", json=payload)
                    assert lost_response.status_code == 500

                    with get_session_factory()() as session:
                        committed_event = session.scalar(
                            select(MemoryEvent).where(
                                MemoryEvent.dedupe_key == payload["dedupe_key"]
                            )
                        )
                        assert committed_event is not None
                        committed_episode = session.scalar(
                            select(Episode).where(Episode.start_event_id == committed_event.id)
                        )
                        assert committed_episode is not None

                    retry_response = client.post("/v1/adapters/openclaw/events", json=payload)
                    assert retry_response.status_code == 201
                    retry_event = retry_response.json()["event"]
                    assert retry_event["id"] == committed_event.id
                    assert retry_event["episode_id"] == committed_episode.id

                    repeated_retry = client.post("/v1/adapters/openclaw/events", json=payload)
                    assert repeated_retry.status_code == 201
                    assert repeated_retry.json()["event"] == retry_event

            with get_session_factory()() as session:
                assert session.scalar(select(func.count(MemoryEvent.id))) == 1
                assert session.scalar(select(func.count(Episode.id))) == 1
                assert (
                    session.scalar(
                        select(func.count(Job.id)).where(Job.job_type == "memory_consolidation")
                    )
                    == 1
                )

            assert WorkerRunner.run_pending_jobs(worker_id="race-08-worker") == 1

            with get_session_factory()() as session:
                consolidation_jobs = list(
                    session.execute(
                        select(Job).where(Job.job_type == "memory_consolidation")
                    ).scalars()
                )
                memory_count = session.scalar(select(func.count(MemoryUnit.id)))
                creation_audit_count = session.scalar(
                    select(func.count(AuditLog.id)).where(AuditLog.action == "memory_unit_created")
                )

            assert len(consolidation_jobs) == 1
            assert consolidation_jobs[0].status == "completed"
            assert consolidation_jobs[0].attempt_count == 1
            assert memory_count == 1
            assert creation_audit_count == 1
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
