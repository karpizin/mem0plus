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
from app.repositories.jobs import JobRepository
from app.workers.runner import WorkerRunner


def test_two_workers_execute_one_pending_job_once() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "worker-claim-race.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        try:
            with TestClient(create_app()) as client:
                context = client.post(
                    "/v1/adapters/openclaw/bootstrap",
                    json={
                        "namespace_name": "openclaw:race:worker-claim",
                        "agent_name": "planner",
                        "external_ref": "openclaw:race:worker-claim",
                    },
                ).json()
                event_response = client.post(
                    "/v1/adapters/openclaw/events",
                    json={
                        "namespace_id": context["namespace_id"],
                        "agent_id": context["agent_id"],
                        "session_id": "race-03",
                        "event_type": "architecture_decision",
                        "event_origin": "user_input",
                        "space_hint": "project-space",
                        "messages": [
                            {
                                "role": "user",
                                "content": "We decided to use atomic compare-and-set job claims.",
                            }
                        ],
                        "dedupe_key": "race-03:single-job",
                    },
                )
                assert event_response.status_code == 201

            gate = threading.Barrier(2)
            original_list_pending_ids = JobRepository.list_pending_ids

            def synchronized_list_pending_ids(
                repository: JobRepository,
                *,
                now=None,
            ) -> list[str]:
                pending_ids = original_list_pending_ids(repository, now=now)
                gate.wait(timeout=10)
                return pending_ids

            with patch.object(JobRepository, "list_pending_ids", synchronized_list_pending_ids):
                with ThreadPoolExecutor(max_workers=2) as executor:
                    processed_counts = list(
                        executor.map(
                            lambda index: WorkerRunner.run_pending_jobs(worker_id=f"race-worker-{index}"),
                            range(2),
                        )
                    )

            assert sorted(processed_counts) == [0, 1]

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
