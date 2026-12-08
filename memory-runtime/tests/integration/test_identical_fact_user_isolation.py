from __future__ import annotations

import os
import tempfile

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import get_settings
from app.database import Base, get_engine, get_session_factory, reset_database_caches
from app.main import create_app
from app.models.episode import Episode
from app.models.job import Job
from app.models.memory_event import MemoryEvent
from app.models.memory_unit import MemoryUnit
from app.workers.runner import WorkerRunner


def test_identical_facts_and_dedupe_keys_remain_isolated_by_user_namespace() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "identical-fact-user-isolation.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_MEM0_BRIDGE_ENABLED"] = "false"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        try:
            with TestClient(create_app()) as client:
                scopes: list[dict[str, str]] = []
                for user_id in ("user-a", "user-b"):
                    response = client.post(
                        "/v1/adapters/bunkerai/bootstrap",
                        json={
                            "namespace_name": f"bunkerai:iso-01:{user_id}",
                            "agent_name": "primary",
                            "external_ref": "same-external-agent-ref",
                        },
                    )
                    assert response.status_code == 200
                    scopes.append(response.json())

                fact = "We decided to use PostgreSQL for the tenant memory store."
                ingested_events: list[dict[str, str]] = []
                for scope in scopes:
                    response = client.post(
                        "/v1/adapters/bunkerai/events",
                        json={
                            "namespace_id": scope["namespace_id"],
                            "agent_id": scope["agent_id"],
                            "session_id": "same-session-id",
                            "event_type": "architecture_decision",
                            "event_origin": "user_input",
                            "space_hint": "project-space",
                            "messages": [{"role": "user", "content": fact}],
                            "dedupe_key": "same-dedupe-key",
                        },
                    )
                    assert response.status_code == 201
                    ingested_events.append(response.json()["event"])

                assert len({event["id"] for event in ingested_events}) == 2
                assert len({event["episode_id"] for event in ingested_events}) == 2
                assert WorkerRunner.run_pending_jobs(worker_id="iso-01-worker") == 2

                with get_session_factory()() as session:
                    memories = list(
                        session.execute(select(MemoryUnit).order_by(MemoryUnit.namespace_id.asc())).scalars()
                    )
                    events_per_namespace = dict(
                        session.execute(
                            select(MemoryEvent.namespace_id, func.count(MemoryEvent.id)).group_by(
                                MemoryEvent.namespace_id
                            )
                        ).all()
                    )
                    episodes_per_namespace = dict(
                        session.execute(
                            select(Episode.namespace_id, func.count(Episode.id)).group_by(Episode.namespace_id)
                        ).all()
                    )
                    consolidation_jobs = session.scalar(
                        select(func.count(Job.id)).where(Job.job_type == "memory_consolidation")
                    )

                namespace_ids = {scope["namespace_id"] for scope in scopes}
                assert len(memories) == 2
                assert {memory.namespace_id for memory in memories} == namespace_ids
                assert {memory.content for memory in memories} == {fact}
                assert len({memory.id for memory in memories}) == 2
                assert len({memory.primary_space_id for memory in memories}) == 2
                assert len({memory.merge_key for memory in memories}) == 1
                assert events_per_namespace == {namespace_id: 1 for namespace_id in namespace_ids}
                assert episodes_per_namespace == {namespace_id: 1 for namespace_id in namespace_ids}
                assert consolidation_jobs == 2

                memory_id_by_namespace = {memory.namespace_id: memory.id for memory in memories}
                episode_id_by_namespace = {
                    scope["namespace_id"]: event["episode_id"]
                    for scope, event in zip(scopes, ingested_events, strict=True)
                }
                for scope in scopes:
                    local_memory_id = memory_id_by_namespace[scope["namespace_id"]]
                    foreign_memory_ids = set(memory_id_by_namespace.values()) - {local_memory_id}
                    search = client.post(
                        "/v1/adapters/bunkerai/search",
                        json={
                            "namespace_id": scope["namespace_id"],
                            "agent_id": scope["agent_id"],
                            "query": "Which database is used for the tenant memory store?",
                            "limit": 10,
                        },
                    )
                    assert search.status_code == 200
                    result_ids = {result["id"] for result in search.json()["results"]}
                    assert local_memory_id in result_ids
                    assert result_ids.isdisjoint(foreign_memory_ids)

                    recall = client.post(
                        "/v1/adapters/bunkerai/recall",
                        json={
                            "namespace_id": scope["namespace_id"],
                            "agent_id": scope["agent_id"],
                            "query": "Which database is used for the tenant memory store?",
                            "context_budget_tokens": 256,
                        },
                    )
                    assert recall.status_code == 200
                    selected_ids = set(recall.json()["trace"]["selected_episode_ids"])
                    local_episode_id = episode_id_by_namespace[scope["namespace_id"]]
                    foreign_episode_ids = set(episode_id_by_namespace.values()) - {local_episode_id}
                    assert local_episode_id in selected_ids
                    assert selected_ids.isdisjoint(foreign_episode_ids)
        finally:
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
