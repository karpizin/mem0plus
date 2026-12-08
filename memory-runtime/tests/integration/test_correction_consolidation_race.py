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
from app.models.job import Job
from app.models.memory_unit import MemoryUnit
from app.repositories.memory_units import MemoryUnitRepository
from app.workers.runner import WorkerRunner


def test_user_correction_wins_over_stale_consolidation() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "correction-consolidation-race.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        # WAL gives this SQLite compatibility test the same non-blocking reader/
        # writer interleaving that PostgreSQL provides in production.
        with get_engine().connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            connection.commit()

        try:
            with TestClient(create_app()) as client:
                context = client.post(
                    "/v1/adapters/bunkerai/bootstrap",
                    json={
                        "namespace_name": "bunkerai:race:correction",
                        "agent_name": "planner",
                        "external_ref": "bunkerai:race:correction",
                    },
                ).json()
                namespace_id = context["namespace_id"]
                agent_id = context["agent_id"]
                old_content = "We decided to use SQLite for the production memory store."

                initial = client.post(
                    "/v1/adapters/bunkerai/events",
                    json={
                        "namespace_id": namespace_id,
                        "agent_id": agent_id,
                        "session_id": "race-05-seed",
                        "event_type": "architecture_decision",
                        "event_origin": "user_input",
                        "space_hint": "project-space",
                        "messages": [{"role": "user", "content": old_content}],
                        "dedupe_key": "race-05:seed",
                    },
                )
                assert initial.status_code == 201
                assert WorkerRunner.run_pending_jobs(worker_id="seed-worker") == 1
                assert WorkerRunner.run_pending_jobs(worker_id="lifecycle-worker") == 1

                with get_session_factory()() as session:
                    memory = session.scalar(
                        select(MemoryUnit).where(MemoryUnit.namespace_id == namespace_id)
                    )
                    assert memory is not None
                    memory_id = memory.id
                    revision_before_correction = memory.revision

                repeated_old_episode = client.post(
                    "/v1/adapters/bunkerai/events",
                    json={
                        "namespace_id": namespace_id,
                        "agent_id": agent_id,
                        "session_id": "race-05-stale",
                        "event_type": "architecture_decision",
                        "event_origin": "user_input",
                        "space_hint": "project-space",
                        "messages": [{"role": "user", "content": old_content}],
                        "dedupe_key": "race-05:stale-episode",
                    },
                )
                assert repeated_old_episode.status_code == 201
                stale_episode_id = repeated_old_episode.json()["event"]["episode_id"]

                after_old_read = threading.Event()
                resume_stale_worker = threading.Event()
                original_find = MemoryUnitRepository.find_by_merge_key

                def pause_after_old_read(
                    repository: MemoryUnitRepository,
                    **kwargs,
                ) -> MemoryUnit | None:
                    found = original_find(repository, **kwargs)
                    if found is not None and found.id == memory_id:
                        after_old_read.set()
                        if not resume_stale_worker.wait(timeout=10):
                            raise TimeoutError("stale consolidation barrier was not released")
                    return found

                corrected_content = "The production memory store uses PostgreSQL, not SQLite."
                with patch.object(
                    MemoryUnitRepository,
                    "find_by_merge_key",
                    pause_after_old_read,
                ):
                    with ThreadPoolExecutor(max_workers=1) as executor:
                        future = executor.submit(
                            WorkerRunner.run_pending_jobs,
                            worker_id="stale-worker",
                        )
                        assert after_old_read.wait(timeout=10)
                        try:
                            corrected = client.patch(
                                f"/v1/adapters/bunkerai/memories/{memory_id}",
                                params={"namespace_id": namespace_id, "agent_id": agent_id},
                                json={
                                    "content": corrected_content,
                                    "reason": "The original database choice was wrong.",
                                },
                            )
                            assert corrected.status_code == 200
                        finally:
                            resume_stale_worker.set()

                        assert future.result(timeout=10) == 1

            with get_session_factory()() as session:
                corrected_memory = session.get(MemoryUnit, memory_id)
                memory_count = session.scalar(
                    select(func.count(MemoryUnit.id)).where(
                        MemoryUnit.namespace_id == namespace_id
                    )
                )
                stale_job = next(
                    job
                    for job in session.scalars(
                        select(Job).where(Job.job_type == "memory_consolidation")
                    )
                    if job.payload_json["episode_id"] == stale_episode_id
                )
                review_audit_count = session.scalar(
                    select(func.count(AuditLog.id)).where(
                        AuditLog.entity_id == memory_id,
                        AuditLog.action == "memory_review_updated",
                    )
                )
                stale_merge_audit_count = session.scalar(
                    select(func.count(AuditLog.id)).where(
                        AuditLog.entity_id == memory_id,
                        AuditLog.action == "memory_unit_merged",
                    )
                )

            assert corrected_memory is not None
            assert corrected_memory.content == corrected_content
            assert corrected_memory.revision == revision_before_correction + 1
            assert memory_count == 1
            assert stale_job.status == "completed"
            assert stale_job.attempt_count == 1
            assert review_audit_count == 1
            assert stale_merge_audit_count == 0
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
