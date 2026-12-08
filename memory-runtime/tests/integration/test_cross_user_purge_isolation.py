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
from app.services.adapters import AdapterService
from app.workers.runner import WorkerRunner


def test_purging_user_a_while_user_b_writes_does_not_cross_namespace_boundaries() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "cross-user-purge-isolation.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_MEM0_BRIDGE_ENABLED"] = "false"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        with get_engine().connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            connection.commit()

        purge_snapshot_reached = threading.Event()
        release_purge = threading.Event()
        try:
            app = create_app()
            with TestClient(app) as client:
                scopes: dict[str, dict[str, str]] = {}
                for user_id in ("user-a", "user-b"):
                    response = client.post(
                        "/v1/adapters/bunkerai/bootstrap",
                        json={
                            "namespace_name": f"bunkerai:iso-04:{user_id}",
                            "agent_name": "primary",
                            "external_ref": f"bunkerai:iso-04:{user_id}",
                        },
                    )
                    assert response.status_code == 200
                    scopes[user_id] = response.json()

                def ingest(user_id: str, *, content: str, dedupe_key: str) -> None:
                    scope = scopes[user_id]
                    response = client.post(
                        "/v1/adapters/bunkerai/events",
                        json={
                            "namespace_id": scope["namespace_id"],
                            "agent_id": scope["agent_id"],
                            "event_type": "architecture_decision",
                            "event_origin": "user_input",
                            "space_hint": "project-space",
                            "messages": [{"role": "user", "content": content}],
                            "dedupe_key": dedupe_key,
                        },
                    )
                    assert response.status_code == 201

                ingest(
                    "user-a",
                    content="We decided to preserve the user A baseline marker.",
                    dedupe_key="iso-04:user-a:seed",
                )
                ingest(
                    "user-b",
                    content="We decided to preserve the user B baseline marker.",
                    dedupe_key="iso-04:user-b:seed",
                )
                assert WorkerRunner.run_pending_jobs(worker_id="iso-04-seed-worker") == 2

                with get_session_factory()() as session:
                    user_a_memory_ids = set(
                        session.execute(
                            select(MemoryUnit.id).where(
                                MemoryUnit.namespace_id == scopes["user-a"]["namespace_id"]
                            )
                        ).scalars()
                    )
                    user_a_episode_ids = set(
                        session.execute(
                            select(Episode.id).where(
                                Episode.namespace_id == scopes["user-a"]["namespace_id"]
                            )
                        ).scalars()
                    )
                assert len(user_a_memory_ids) == 1
                assert len(user_a_episode_ids) == 1

                original_delete_jobs = AdapterService._delete_jobs_for_resources

                def pause_user_a_purge(
                    service: AdapterService,
                    *,
                    memory_ids: set[str],
                    episode_ids: set[str],
                ) -> None:
                    if memory_ids == user_a_memory_ids and episode_ids == user_a_episode_ids:
                        purge_snapshot_reached.set()
                        if not release_purge.wait(timeout=15):
                            raise TimeoutError("user A purge barrier was not released")
                    original_delete_jobs(
                        service,
                        memory_ids=memory_ids,
                        episode_ids=episode_ids,
                    )

                def purge_user_a():
                    with TestClient(app) as purge_client:
                        return purge_client.delete(
                            "/v1/adapters/bunkerai/memories",
                            params={
                                "namespace_id": scopes["user-a"]["namespace_id"],
                                "agent_id": scopes["user-a"]["agent_id"],
                            },
                        )

                with patch.object(
                    AdapterService,
                    "_delete_jobs_for_resources",
                    pause_user_a_purge,
                ):
                    with ThreadPoolExecutor(max_workers=1) as executor:
                        purge_future = executor.submit(purge_user_a)
                        assert purge_snapshot_reached.wait(timeout=10)
                        try:
                            for index in range(8):
                                ingest(
                                    "user-b",
                                    content=f"We decided to preserve user B load marker number {index}.",
                                    dedupe_key=f"iso-04:user-b:load:{index}",
                                )

                            search_during_purge = client.post(
                                "/v1/adapters/bunkerai/search",
                                json={
                                    "namespace_id": scopes["user-b"]["namespace_id"],
                                    "agent_id": scopes["user-b"]["agent_id"],
                                    "query": "Which user B baseline marker should be preserved?",
                                    "limit": 20,
                                },
                            )
                            assert search_during_purge.status_code == 200
                            assert any(
                                "user B baseline marker" in result["memory"]
                                for result in search_during_purge.json()["results"]
                            )
                        finally:
                            release_purge.set()

                        purge_response = purge_future.result(timeout=15)
                        assert purge_response.status_code == 204

                while WorkerRunner.run_pending_jobs(worker_id="iso-04-user-b-worker"):
                    pass

                user_a_list = client.get(
                    "/v1/adapters/bunkerai/memories",
                    params={
                        "namespace_id": scopes["user-a"]["namespace_id"],
                        "agent_id": scopes["user-a"]["agent_id"],
                        "include_sessions": True,
                    },
                )
                assert user_a_list.status_code == 200
                assert user_a_list.json()["results"] == []

                user_b_list = client.get(
                    "/v1/adapters/bunkerai/memories",
                    params={
                        "namespace_id": scopes["user-b"]["namespace_id"],
                        "agent_id": scopes["user-b"]["agent_id"],
                    },
                )
                assert user_b_list.status_code == 200
                user_b_results = user_b_list.json()["results"]
                assert len(user_b_results) == 9
                assert any("user B baseline marker" in result["memory"] for result in user_b_results)
                for index in range(8):
                    assert any(
                        f"user B load marker number {index}" in result["memory"]
                        for result in user_b_results
                    )

            with get_session_factory()() as session:
                user_a_namespace_id = scopes["user-a"]["namespace_id"]
                user_b_namespace_id = scopes["user-b"]["namespace_id"]
                user_a_counts = {
                    "events": session.scalar(
                        select(func.count(MemoryEvent.id)).where(
                            MemoryEvent.namespace_id == user_a_namespace_id
                        )
                    ),
                    "episodes": session.scalar(
                        select(func.count(Episode.id)).where(Episode.namespace_id == user_a_namespace_id)
                    ),
                    "memories": session.scalar(
                        select(func.count(MemoryUnit.id)).where(
                            MemoryUnit.namespace_id == user_a_namespace_id
                        )
                    ),
                    "audits": session.scalar(
                        select(func.count(AuditLog.id)).where(AuditLog.namespace_id == user_a_namespace_id)
                    ),
                }
                user_b_counts = {
                    "events": session.scalar(
                        select(func.count(MemoryEvent.id)).where(
                            MemoryEvent.namespace_id == user_b_namespace_id
                        )
                    ),
                    "episodes": session.scalar(
                        select(func.count(Episode.id)).where(Episode.namespace_id == user_b_namespace_id)
                    ),
                    "memories": session.scalar(
                        select(func.count(MemoryUnit.id)).where(
                            MemoryUnit.namespace_id == user_b_namespace_id
                        )
                    ),
                    "audits": session.scalar(
                        select(func.count(AuditLog.id)).where(AuditLog.namespace_id == user_b_namespace_id)
                    ),
                }
                user_b_episode_ids = set(
                    session.execute(
                        select(Episode.id).where(Episode.namespace_id == user_b_namespace_id)
                    ).scalars()
                )
                user_b_memory_ids = set(
                    session.execute(
                        select(MemoryUnit.id).where(MemoryUnit.namespace_id == user_b_namespace_id)
                    ).scalars()
                )
                remaining_jobs = list(session.execute(select(Job)).scalars())

            assert user_a_counts == {"events": 0, "episodes": 0, "memories": 0, "audits": 0}
            assert user_b_counts["events"] == 9
            assert user_b_counts["episodes"] == 9
            assert user_b_counts["memories"] == 9
            assert user_b_counts["audits"] > 0
            assert remaining_jobs
            for job in remaining_jobs:
                payload = job.payload_json or {}
                assert payload.get("episode_id") in user_b_episode_ids or payload.get(
                    "memory_unit_id"
                ) in user_b_memory_ids
        finally:
            release_purge.set()
            reset_database_caches()
            for key in (
                "MEMORY_RUNTIME_POSTGRES_DSN",
                "MEMORY_RUNTIME_AUTO_CREATE_TABLES",
                "MEMORY_RUNTIME_MEM0_BRIDGE_ENABLED",
                "MEMORY_RUNTIME_ENV",
            ):
                os.environ.pop(key, None)
            get_settings.cache_clear()
            reset_database_caches()
