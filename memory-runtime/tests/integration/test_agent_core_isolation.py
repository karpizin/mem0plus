from __future__ import annotations

import os
import tempfile

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from app.database import Base, get_engine, get_session_factory, reset_database_caches
from app.main import create_app
from app.models.episode import Episode
from app.models.memory_space import MemorySpace
from app.models.memory_unit import MemoryUnit
from app.workers.runner import WorkerRunner


def test_agent_core_is_private_from_other_agents_and_namespace_scoped_reads() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "agent-core-isolation.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_MEM0_BRIDGE_ENABLED"] = "false"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        try:
            with TestClient(create_app()) as client:
                namespace_response = client.post(
                    "/v1/namespaces",
                    json={
                        "name": "bunkerai:iso-03:agent-core",
                        "mode": "shared",
                        "source_systems": ["bunkerai"],
                    },
                )
                assert namespace_response.status_code == 201
                namespace_id = namespace_response.json()["id"]

                agent_ids: dict[str, str] = {}
                for agent_name in ("planner", "researcher"):
                    response = client.post(
                        f"/v1/namespaces/{namespace_id}/agents",
                        json={"name": agent_name, "source_system": "bunkerai"},
                    )
                    assert response.status_code == 201
                    agent_ids[agent_name] = response.json()["id"]

                planner_private = "Planner private rule: use Indigo headers for confidential drafts."
                researcher_private = "Researcher private rule: use Amber headers for confidential drafts."
                shared_fact = "Shared coordination rule: use Green headers for public handoffs."
                writes = (
                    (agent_ids["planner"], "agent-core", planner_private, "planner-private"),
                    (agent_ids["researcher"], "agent-core", researcher_private, "researcher-private"),
                    (agent_ids["planner"], "shared-space", shared_fact, "shared-coordination"),
                )
                for agent_id, space_hint, content, dedupe_key in writes:
                    response = client.post(
                        "/v1/adapters/bunkerai/events",
                        json={
                            "namespace_id": namespace_id,
                            "agent_id": agent_id,
                            "event_type": "policy_update",
                            "event_origin": "user_input",
                            "space_hint": space_hint,
                            "messages": [{"role": "user", "content": content}],
                            "dedupe_key": f"iso-03:{dedupe_key}",
                        },
                    )
                    assert response.status_code == 201

                assert WorkerRunner.run_pending_jobs(worker_id="iso-03-worker") == 3

                with get_session_factory()() as session:
                    memory_rows = list(
                        session.execute(
                            select(MemoryUnit, MemorySpace.space_type)
                            .join(MemorySpace, MemoryUnit.primary_space_id == MemorySpace.id)
                            .where(MemoryUnit.namespace_id == namespace_id)
                        ).all()
                    )
                    episode_rows = list(
                        session.execute(
                            select(Episode, MemorySpace.space_type)
                            .join(MemorySpace, Episode.space_id == MemorySpace.id)
                            .where(Episode.namespace_id == namespace_id)
                        ).all()
                    )

                assert len(memory_rows) == 3
                assert len(episode_rows) == 3
                planner_memory = next(memory for memory, _space in memory_rows if memory.content == planner_private)
                researcher_memory = next(
                    memory for memory, _space in memory_rows if memory.content == researcher_private
                )
                shared_memory = next(memory for memory, _space in memory_rows if memory.content == shared_fact)
                planner_episode = next(episode for episode, _space in episode_rows if planner_private in episode.raw_text)
                researcher_episode = next(
                    episode for episode, _space in episode_rows if researcher_private in episode.raw_text
                )
                shared_episode = next(episode for episode, _space in episode_rows if shared_fact in episode.raw_text)

                researcher_list = client.get(
                    "/v1/adapters/bunkerai/memories",
                    params={"namespace_id": namespace_id, "agent_id": agent_ids["researcher"]},
                )
                assert researcher_list.status_code == 200
                researcher_list_ids = {result["id"] for result in researcher_list.json()["results"]}
                assert researcher_list_ids == {researcher_memory.id, shared_memory.id}
                assert planner_memory.id not in researcher_list_ids

                query = "Which header rules apply to confidential drafts and public handoffs?"
                researcher_search = client.post(
                    "/v1/adapters/bunkerai/search",
                    json={
                        "namespace_id": namespace_id,
                        "agent_id": agent_ids["researcher"],
                        "query": query,
                        "limit": 10,
                    },
                )
                assert researcher_search.status_code == 200
                researcher_search_ids = {result["id"] for result in researcher_search.json()["results"]}
                assert researcher_search_ids == {researcher_memory.id, shared_memory.id}
                assert planner_memory.id not in researcher_search_ids

                researcher_recall = client.post(
                    "/v1/adapters/bunkerai/recall",
                    json={
                        "namespace_id": namespace_id,
                        "agent_id": agent_ids["researcher"],
                        "query": query,
                        "context_budget_tokens": 1000,
                    },
                )
                assert researcher_recall.status_code == 200
                researcher_trace = researcher_recall.json()["trace"]
                assert researcher_trace["candidate_count"] == 2
                assert set(researcher_trace["selected_episode_ids"]) == {
                    researcher_episode.id,
                    shared_episode.id,
                }
                assert planner_episode.id not in researcher_trace["selected_episode_ids"]

                namespace_list = client.get(
                    "/v1/adapters/bunkerai/memories",
                    params={"namespace_id": namespace_id},
                )
                assert namespace_list.status_code == 200
                namespace_list_ids = {result["id"] for result in namespace_list.json()["results"]}
                assert namespace_list_ids == {shared_memory.id}

                namespace_search = client.post(
                    "/v1/adapters/bunkerai/search",
                    json={"namespace_id": namespace_id, "query": query, "limit": 10},
                )
                assert namespace_search.status_code == 200
                namespace_search_ids = {result["id"] for result in namespace_search.json()["results"]}
                assert namespace_search_ids == {shared_memory.id}

                namespace_recall = client.post(
                    "/v1/adapters/bunkerai/recall",
                    json={
                        "namespace_id": namespace_id,
                        "query": query,
                        "context_budget_tokens": 1000,
                    },
                )
                assert namespace_recall.status_code == 200
                namespace_trace = namespace_recall.json()["trace"]
                assert namespace_trace["candidate_count"] == 1
                assert namespace_trace["selected_episode_ids"] == [shared_episode.id]
                assert planner_episode.id not in namespace_trace["selected_episode_ids"]
                assert researcher_episode.id not in namespace_trace["selected_episode_ids"]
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
