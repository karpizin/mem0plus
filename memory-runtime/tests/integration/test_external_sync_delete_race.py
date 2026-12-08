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
from app.workers.runner import WorkerRunner


class BlockingMem0Bridge:
    enabled = True

    def __init__(self) -> None:
        self.sync_started = threading.Event()
        self.release_sync = threading.Event()
        self.remote_memory_ids: set[str] = set()
        self.history: list[str] = []
        self.sync_calls = 0
        self.delete_calls = 0
        self._lock = threading.Lock()

    def sync_memory(self, *, memory_unit, **_kwargs) -> None:
        with self._lock:
            self.sync_calls += 1
            self.history.append("sync_started")
        self.sync_started.set()
        if not self.release_sync.wait(timeout=10):
            raise TimeoutError("external sync barrier was not released")
        with self._lock:
            self.remote_memory_ids.add(memory_unit.id)
            self.history.append("sync_finished")

    def delete_all(self, *, namespace_id: str, agent_id: str | None) -> None:
        del namespace_id, agent_id
        with self._lock:
            self.delete_calls += 1
            self.remote_memory_ids.clear()
            self.history.append("delete")

    def search(self, **_kwargs) -> list:
        return []


def test_purge_compensates_when_external_sync_finishes_after_delete() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "external-sync-delete-race.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        with get_engine().connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            connection.commit()

        bridge = BlockingMem0Bridge()
        try:
            with (
                patch(
                    "app.services.consolidation.build_mem0_bridge",
                    return_value=bridge,
                ),
                patch(
                    "app.services.retrieval.build_mem0_bridge",
                    return_value=bridge,
                ),
                TestClient(create_app()) as client,
            ):
                context = client.post(
                    "/v1/adapters/bunkerai/bootstrap",
                    json={
                        "namespace_name": "bunkerai:race:external-delete",
                        "agent_name": "planner",
                        "external_ref": "bunkerai:race:external-delete",
                    },
                ).json()
                namespace_id = context["namespace_id"]
                agent_id = context["agent_id"]

                created = client.post(
                    "/v1/adapters/bunkerai/events",
                    json={
                        "namespace_id": namespace_id,
                        "agent_id": agent_id,
                        "session_id": "race-07",
                        "event_type": "architecture_decision",
                        "event_origin": "user_input",
                        "space_hint": "project-space",
                        "messages": [
                            {
                                "role": "user",
                                "content": "We decided to synchronize this fact externally.",
                            }
                        ],
                        "dedupe_key": "race-07:external-delete",
                    },
                )
                assert created.status_code == 201
                assert WorkerRunner.run_pending_jobs(worker_id="consolidation-worker") == 1

                with ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(
                        WorkerRunner.run_pending_jobs,
                        worker_id="external-sync-worker",
                    )
                    assert bridge.sync_started.wait(timeout=10)
                    try:
                        purged = client.delete(
                            "/v1/adapters/bunkerai/memories",
                            params={"namespace_id": namespace_id, "agent_id": agent_id},
                        )
                        assert purged.status_code == 204
                    finally:
                        bridge.release_sync.set()

                    future.result(timeout=10)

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
            assert bridge.sync_calls == 1
            assert bridge.delete_calls == 2
            assert bridge.history == ["sync_started", "delete", "sync_finished", "delete"]
            assert bridge.remote_memory_ids == set()
        finally:
            bridge.release_sync.set()
            reset_database_caches()
            for key in (
                "MEMORY_RUNTIME_POSTGRES_DSN",
                "MEMORY_RUNTIME_AUTO_CREATE_TABLES",
                "MEMORY_RUNTIME_ENV",
            ):
                os.environ.pop(key, None)
            get_settings.cache_clear()
            reset_database_caches()
