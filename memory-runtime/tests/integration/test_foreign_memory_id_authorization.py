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


def test_guessed_foreign_ids_cannot_be_read_corrected_or_deleted() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "foreign-memory-id-authorization.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_MEM0_BRIDGE_ENABLED"] = "false"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        try:
            with TestClient(create_app()) as client:
                shared_namespace = client.post(
                    "/v1/namespaces",
                    json={
                        "name": "bunkerai:iso-05:shared",
                        "mode": "shared",
                        "source_systems": ["bunkerai"],
                    },
                )
                assert shared_namespace.status_code == 201
                shared_namespace_id = shared_namespace.json()["id"]

                shared_agents: dict[str, str] = {}
                for agent_name in ("owner", "intruder"):
                    response = client.post(
                        f"/v1/namespaces/{shared_namespace_id}/agents",
                        json={"name": agent_name, "source_system": "bunkerai"},
                    )
                    assert response.status_code == 201
                    shared_agents[agent_name] = response.json()["id"]

                isolated_scope_response = client.post(
                    "/v1/adapters/bunkerai/bootstrap",
                    json={
                        "namespace_name": "bunkerai:iso-05:isolated-outsider",
                        "agent_name": "outsider",
                        "external_ref": "bunkerai:iso-05:isolated-outsider",
                    },
                )
                assert isolated_scope_response.status_code == 200
                isolated_scope = isolated_scope_response.json()

                owner_private = "Owner private rule: use the Obsidian review code."
                owner_shared = "Shared rule: use the Cedar handoff code."
                outsider_private = "Outsider private rule: use the Amber archive code."
                writes = (
                    (
                        shared_namespace_id,
                        shared_agents["owner"],
                        "agent-core",
                        owner_private,
                        "iso-05:owner-private",
                    ),
                    (
                        shared_namespace_id,
                        shared_agents["owner"],
                        "shared-space",
                        owner_shared,
                        "iso-05:owner-shared",
                    ),
                    (
                        isolated_scope["namespace_id"],
                        isolated_scope["agent_id"],
                        "project-space",
                        outsider_private,
                        "iso-05:outsider-private",
                    ),
                )
                for namespace_id, agent_id, space_hint, content, dedupe_key in writes:
                    response = client.post(
                        "/v1/adapters/bunkerai/events",
                        json={
                            "namespace_id": namespace_id,
                            "agent_id": agent_id,
                            "event_type": "policy_update",
                            "event_origin": "user_input",
                            "space_hint": space_hint,
                            "messages": [{"role": "user", "content": content}],
                            "dedupe_key": dedupe_key,
                        },
                    )
                    assert response.status_code == 201

                assert WorkerRunner.run_pending_jobs(worker_id="iso-05-worker") == 3

                with get_session_factory()() as session:
                    memory_rows = list(
                        session.execute(
                            select(MemoryUnit, MemorySpace.space_type).join(
                                MemorySpace,
                                MemoryUnit.primary_space_id == MemorySpace.id,
                            )
                        ).all()
                    )

                owner_private_memory = next(
                    memory for memory, _space_type in memory_rows if memory.content == owner_private
                )
                owner_shared_memory = next(
                    memory for memory, _space_type in memory_rows if memory.content == owner_shared
                )
                outsider_memory = next(
                    memory for memory, _space_type in memory_rows if memory.content == outsider_private
                )
                assert owner_private_memory.created_from_episode_id is not None
                owner_private_episode_id = owner_private_memory.created_from_episode_id

                denial_scopes = (
                    {
                        "namespace_id": shared_namespace_id,
                        "agent_id": shared_agents["intruder"],
                    },
                    {"namespace_id": shared_namespace_id},
                    {
                        "namespace_id": isolated_scope["namespace_id"],
                        "agent_id": isolated_scope["agent_id"],
                    },
                )

                def assert_all_operations_denied(resource_id: str, params: dict[str, str]) -> None:
                    fetched = client.get(
                        f"/v1/adapters/bunkerai/memories/{resource_id}",
                        params=params,
                    )
                    assert fetched.status_code == 404

                    corrected = client.patch(
                        f"/v1/adapters/bunkerai/memories/{resource_id}",
                        params=params,
                        json={"content": "Attacker-controlled replacement."},
                    )
                    assert corrected.status_code == 404

                    deleted = client.delete(
                        f"/v1/adapters/bunkerai/memories/{resource_id}",
                        params=params,
                    )
                    assert deleted.status_code == 404

                for denial_scope in denial_scopes:
                    assert_all_operations_denied(owner_private_memory.id, denial_scope)
                    assert_all_operations_denied(owner_private_episode_id, denial_scope)

                owner_params = {
                    "namespace_id": shared_namespace_id,
                    "agent_id": shared_agents["owner"],
                }
                owner_memory_get = client.get(
                    f"/v1/adapters/bunkerai/memories/{owner_private_memory.id}",
                    params=owner_params,
                )
                owner_episode_get = client.get(
                    f"/v1/adapters/bunkerai/memories/{owner_private_episode_id}",
                    params=owner_params,
                )
                assert owner_memory_get.status_code == 200
                assert owner_episode_get.status_code == 200

                for shared_reader_params in (
                    {
                        "namespace_id": shared_namespace_id,
                        "agent_id": shared_agents["intruder"],
                    },
                    {"namespace_id": shared_namespace_id},
                ):
                    shared_get = client.get(
                        f"/v1/adapters/bunkerai/memories/{owner_shared_memory.id}",
                        params=shared_reader_params,
                    )
                    assert shared_get.status_code == 200
                    assert shared_get.json()["memory"] == owner_shared

                isolated_without_agent = client.get(
                    f"/v1/adapters/bunkerai/memories/{outsider_memory.id}",
                    params={"namespace_id": isolated_scope["namespace_id"]},
                )
                assert isolated_without_agent.status_code == 200
                assert isolated_without_agent.json()["memory"] == outsider_private

            with get_session_factory()() as session:
                preserved_private_memory = session.get(MemoryUnit, owner_private_memory.id)
                preserved_private_episode = session.get(Episode, owner_private_episode_id)
                assert preserved_private_memory is not None
                assert preserved_private_episode is not None
                assert preserved_private_memory.content == owner_private
                assert owner_private in preserved_private_episode.raw_text
                assert preserved_private_memory.status == "active"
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
