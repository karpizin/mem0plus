from __future__ import annotations

import os
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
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
from app.repositories.audit_logs import AuditLogRepository
from app.workers.runner import WorkerRunner


class RecordingMem0Bridge:
    enabled = True

    def __init__(self) -> None:
        self.sync_calls: list[str] = []

    def sync_memory(self, *, memory_unit, **_kwargs) -> None:
        self.sync_calls.append(memory_unit.id)


def test_delete_cancels_in_flight_consolidation_without_resurrection() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "delete-consolidation-race.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        with get_engine().connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            connection.commit()

        try:
            with TestClient(create_app()) as client:
                context = client.post(
                    "/v1/adapters/bunkerai/bootstrap",
                    json={
                        "namespace_name": "bunkerai:race:delete-in-flight",
                        "agent_name": "planner",
                        "external_ref": "bunkerai:race:delete-in-flight",
                    },
                ).json()
                namespace_id = context["namespace_id"]
                agent_id = context["agent_id"]

                created = client.post(
                    "/v1/adapters/bunkerai/events",
                    json={
                        "namespace_id": namespace_id,
                        "agent_id": agent_id,
                        "session_id": "race-06",
                        "event_type": "architecture_decision",
                        "event_origin": "user_input",
                        "space_hint": "project-space",
                        "messages": [
                            {
                                "role": "user",
                                "content": "We decided to retain this memory indefinitely.",
                            }
                        ],
                        "dedupe_key": "race-06:delete-in-flight",
                    },
                )
                assert created.status_code == 201
                episode_id = created.json()["event"]["episode_id"]

                before_first_write = threading.Event()
                resume_cancelled_worker = threading.Event()
                original_create = AuditLogRepository.create

                def pause_before_first_write(
                    repository: AuditLogRepository,
                    **kwargs,
                ) -> AuditLog:
                    if kwargs.get("action") == "memory_candidate_promoted":
                        before_first_write.set()
                        if not resume_cancelled_worker.wait(timeout=10):
                            raise TimeoutError("in-flight delete barrier was not released")
                    return original_create(repository, **kwargs)

                external_bridge = RecordingMem0Bridge()
                with (
                    patch.object(AuditLogRepository, "create", pause_before_first_write),
                    patch(
                        "app.services.consolidation.build_mem0_bridge",
                        return_value=external_bridge,
                    ),
                ):
                    with ThreadPoolExecutor(max_workers=1) as executor:
                        future = executor.submit(
                            WorkerRunner.run_pending_jobs,
                            worker_id="cancelled-writer",
                        )
                        assert before_first_write.wait(timeout=10)
                        try:
                            deleted = client.delete(
                                f"/v1/adapters/bunkerai/memories/{episode_id}",
                                params={"namespace_id": namespace_id, "agent_id": agent_id},
                            )
                            assert deleted.status_code == 204
                        finally:
                            resume_cancelled_worker.set()

                        assert future.result(timeout=10) == 0
                    assert WorkerRunner.run_pending_jobs(worker_id="post-delete-worker") == 0

                listed = client.get(
                    "/v1/adapters/bunkerai/memories",
                    params={
                        "namespace_id": namespace_id,
                        "agent_id": agent_id,
                        "include_sessions": True,
                    },
                )
                assert listed.status_code == 200
                assert listed.json()["results"] == []

            with get_session_factory()() as session:
                event_count = session.scalar(
                    select(func.count(MemoryEvent.id)).where(
                        MemoryEvent.namespace_id == namespace_id
                    )
                )
                episode_count = session.scalar(
                    select(func.count(Episode.id)).where(Episode.namespace_id == namespace_id)
                )
                memory_count = session.scalar(
                    select(func.count(MemoryUnit.id)).where(
                        MemoryUnit.namespace_id == namespace_id
                    )
                )
                audit_count = session.scalar(
                    select(func.count(AuditLog.id)).where(AuditLog.namespace_id == namespace_id)
                )
                job_count = session.scalar(select(func.count(Job.id)))

            assert event_count == 0
            assert episode_count == 0
            assert memory_count == 0
            assert audit_count == 0
            assert job_count == 0
            assert external_bridge.sync_calls == []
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
