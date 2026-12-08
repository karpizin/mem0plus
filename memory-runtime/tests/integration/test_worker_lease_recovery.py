from __future__ import annotations

import os
import tempfile
from datetime import datetime, timedelta, timezone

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


def test_expired_worker_lease_is_reclaimed_without_duplicate_effects() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "worker-lease-recovery.db")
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
                        "namespace_name": "openclaw:race:lease-recovery",
                        "agent_name": "planner",
                        "external_ref": "openclaw:race:lease-recovery",
                    },
                ).json()
                response = client.post(
                    "/v1/adapters/openclaw/events",
                    json={
                        "namespace_id": context["namespace_id"],
                        "agent_id": context["agent_id"],
                        "session_id": "race-04",
                        "event_type": "architecture_decision",
                        "event_origin": "user_input",
                        "space_hint": "project-space",
                        "messages": [
                            {
                                "role": "user",
                                "content": "We decided that crashed workers must not strand jobs.",
                            }
                        ],
                        "dedupe_key": "race-04:lease-recovery",
                    },
                )
                assert response.status_code == 201

            with get_session_factory()() as session:
                jobs = JobRepository(session)
                crashed_at = datetime.now(timezone.utc)
                job_id = jobs.list_pending_ids(now=crashed_at)[0]
                claimed = jobs.claim_pending(
                    job_id,
                    lease_owner="crashed-worker",
                    lease_seconds=1,
                    now=crashed_at,
                )
                assert claimed is not None
                session.commit()

            recovered_at = crashed_at + timedelta(minutes=5)
            assert WorkerRunner.run_pending_jobs(worker_id="replacement-worker", now=recovered_at) == 1

            with get_session_factory()() as session:
                job = session.get(Job, job_id)
                memory_count = session.scalar(select(func.count(MemoryUnit.id)))
                creation_audit_count = session.scalar(
                    select(func.count(AuditLog.id)).where(AuditLog.action == "memory_unit_created")
                )

            assert job is not None
            assert job.status == "completed"
            assert job.attempt_count == 2
            assert job.lease_owner is None
            assert job.lease_expires_at is None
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


def test_previous_owner_cannot_complete_a_reclaimed_job() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "worker-lease-fencing.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        try:
            with get_session_factory()() as session:
                jobs = JobRepository(session)
                job = jobs.create(job_type="lease_fencing_probe", payload_json={})
                session.commit()
                job_id = job.id
                initial_time = datetime.now(timezone.utc)
                reclaimed_time = initial_time + timedelta(minutes=5)

                assert jobs.claim_pending(
                    job_id,
                    lease_owner="old-worker",
                    lease_seconds=1,
                    now=initial_time,
                ) is not None
                session.commit()

                assert jobs.requeue_expired_leases(now=reclaimed_time) == 1
                session.commit()
                assert jobs.claim_pending(
                    job_id,
                    lease_owner="new-worker",
                    lease_seconds=60,
                    now=reclaimed_time,
                ) is not None
                session.commit()

                assert not jobs.mark_completed_by_owner(
                    job_id,
                    lease_owner="old-worker",
                    now=reclaimed_time,
                )
                session.rollback()
                assert jobs.mark_completed_by_owner(
                    job_id,
                    lease_owner="new-worker",
                    now=reclaimed_time,
                )
                session.commit()

                completed = session.get(Job, job_id)
                assert completed is not None
                assert completed.status == "completed"
                assert completed.attempt_count == 2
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
