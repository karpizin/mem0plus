from __future__ import annotations

import os
import tempfile

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from app.database import Base, get_engine, get_session_factory, reset_database_caches
from app.main import create_app
from app.models.episode import Episode
from app.models.memory_event import MemoryEvent
from app.models.memory_space import MemorySpace
from app.models.memory_unit import MemoryUnit
from app.workers.runner import WorkerRunner


def test_shared_and_channel_local_versions_of_one_fact_remain_independent() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "shared-channel-isolation.db")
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
                        "name": "bunkerai:iso-02:shared-channel",
                        "mode": "shared",
                        "source_systems": ["bunkerai"],
                    },
                )
                assert namespace_response.status_code == 201
                namespace_id = namespace_response.json()["id"]

                agent_response = client.post(
                    f"/v1/namespaces/{namespace_id}/agents",
                    json={"name": "primary", "source_system": "bunkerai"},
                )
                assert agent_response.status_code == 201
                agent_id = agent_response.json()["id"]

                fact = "The incident channel uses the Cedar rollback checklist."
                event_ids: set[str] = set()
                episode_ids: set[str] = set()
                for space_hint in ("shared-space", "session-space"):
                    payload = {
                        "namespace_id": namespace_id,
                        "agent_id": agent_id,
                        "session_id": "same-channel-id",
                        "event_type": "conversation_turn",
                        "event_origin": "user_input",
                        "space_hint": space_hint,
                        "messages": [{"role": "user", "content": fact}],
                        "dedupe_key": "same-external-message-id",
                    }
                    response = client.post("/v1/adapters/bunkerai/events", json=payload)
                    assert response.status_code == 201
                    event = response.json()["event"]
                    event_ids.add(event["id"])
                    episode_ids.add(event["episode_id"])

                    retry = client.post("/v1/adapters/bunkerai/events", json=payload)
                    assert retry.status_code == 201
                    assert retry.json()["event"]["id"] == event["id"]
                    assert retry.json()["event"]["episode_id"] == event["episode_id"]

                assert len(event_ids) == 2
                assert len(episode_ids) == 2
                assert WorkerRunner.run_pending_jobs(worker_id="iso-02-worker") == 2

                with get_session_factory()() as session:
                    events_with_spaces = list(
                        session.execute(
                            select(MemoryEvent, MemorySpace.space_type)
                            .join(MemorySpace, MemoryEvent.space_id == MemorySpace.id)
                            .where(MemoryEvent.id.in_(event_ids))
                        ).all()
                    )
                    episodes_with_spaces = list(
                        session.execute(
                            select(Episode, MemorySpace.space_type)
                            .join(MemorySpace, Episode.space_id == MemorySpace.id)
                            .where(Episode.id.in_(episode_ids))
                        ).all()
                    )
                    memories_with_spaces = list(
                        session.execute(
                            select(MemoryUnit, MemorySpace.space_type)
                            .join(MemorySpace, MemoryUnit.primary_space_id == MemorySpace.id)
                            .where(MemoryUnit.namespace_id == namespace_id)
                        ).all()
                    )

                assert {space_type for _event, space_type in events_with_spaces} == {
                    "shared-space",
                    "session-space",
                }
                assert {event.dedupe_key for event, _space_type in events_with_spaces} == {
                    "same-external-message-id"
                }
                assert {space_type for _episode, space_type in episodes_with_spaces} == {
                    "shared-space",
                    "session-space",
                }
                assert len(memories_with_spaces) == 2
                assert {space_type for _memory, space_type in memories_with_spaces} == {
                    "shared-space",
                    "session-space",
                }
                assert {memory.content for memory, _space_type in memories_with_spaces} == {fact}
                assert len({memory.merge_key for memory, _space_type in memories_with_spaces}) == 1

                shared_memory = next(
                    memory for memory, space_type in memories_with_spaces if space_type == "shared-space"
                )
                local_memory = next(
                    memory for memory, space_type in memories_with_spaces if space_type == "session-space"
                )
                updated_shared_fact = "The shared incident process uses the Maple rollback checklist."
                updated = client.patch(
                    f"/v1/adapters/bunkerai/memories/{shared_memory.id}",
                    params={"namespace_id": namespace_id, "agent_id": agent_id},
                    json={"content": updated_shared_fact},
                )
                assert updated.status_code == 200
                assert updated.json()["memory"] == updated_shared_fact

                with get_session_factory()() as session:
                    refreshed_local = session.get(MemoryUnit, local_memory.id)
                    refreshed_shared = session.get(MemoryUnit, shared_memory.id)
                    assert refreshed_local is not None
                    assert refreshed_shared is not None
                    assert refreshed_local.content == fact
                    assert refreshed_shared.content == updated_shared_fact

                shared_search = client.post(
                    "/v1/adapters/bunkerai/search",
                    json={
                        "namespace_id": namespace_id,
                        "agent_id": agent_id,
                        "query": "Which rollback checklist does the shared incident process use?",
                        "limit": 10,
                    },
                )
                assert shared_search.status_code == 200
                shared_results = shared_search.json()["results"]
                assert any(result["id"] == shared_memory.id for result in shared_results)
                assert all(result["id"] != local_memory.id for result in shared_results)

                local_search = client.post(
                    "/v1/adapters/bunkerai/search",
                    json={
                        "namespace_id": namespace_id,
                        "agent_id": agent_id,
                        "session_id": "same-channel-id",
                        "query": "Which rollback checklist does this incident channel use?",
                        "limit": 10,
                    },
                )
                assert local_search.status_code == 200
                local_results = local_search.json()["results"]
                assert len(local_results) == 2
                assert {result["space_type"] for result in local_results} == {
                    "shared-space",
                    "session-space",
                }
                assert all(result["resource_kind"] == "episode" for result in local_results)
                assert all(fact in result["memory"] for result in local_results)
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
