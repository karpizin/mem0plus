from __future__ import annotations

import os
import tempfile

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import get_settings
from app.database import Base, get_engine, get_session_factory, reset_database_caches
from app.main import create_app
from app.models.memory_space import MemorySpace
from app.models.memory_unit import MemoryUnit
from app.workers.runner import WorkerRunner


def test_shared_and_local_search_duplicates_collapse_without_widening_scope() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "shared-local-search-deduplication.db")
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
                        "name": "bunkerai:iso-06:shared-local",
                        "mode": "shared",
                        "source_systems": ["bunkerai"],
                    },
                )
                assert namespace_response.status_code == 201
                namespace_id = namespace_response.json()["id"]

                agent_ids: dict[str, str] = {}
                for agent_name in ("owner", "viewer", "observer"):
                    response = client.post(
                        f"/v1/namespaces/{namespace_id}/agents",
                        json={"name": agent_name, "source_system": "bunkerai"},
                    )
                    assert response.status_code == 201
                    agent_ids[agent_name] = response.json()["id"]

                fact = "We decided to use the Cedar checklist for release handoffs."
                writes = (
                    (agent_ids["owner"], "shared-space", "shared"),
                    (agent_ids["owner"], "project-space", "owner-local"),
                    (agent_ids["viewer"], "project-space", "viewer-local"),
                )
                for agent_id, space_hint, dedupe_suffix in writes:
                    response = client.post(
                        "/v1/adapters/bunkerai/events",
                        json={
                            "namespace_id": namespace_id,
                            "agent_id": agent_id,
                            "event_type": "architecture_decision",
                            "event_origin": "user_input",
                            "space_hint": space_hint,
                            "messages": [{"role": "user", "content": fact}],
                            "dedupe_key": f"iso-06:{dedupe_suffix}",
                        },
                    )
                    assert response.status_code == 201

                assert WorkerRunner.run_pending_jobs(worker_id="iso-06-worker") == 3

                with get_session_factory()() as session:
                    rows = list(
                        session.execute(
                            select(MemoryUnit, MemorySpace.space_type)
                            .join(MemorySpace, MemoryUnit.primary_space_id == MemorySpace.id)
                            .where(MemoryUnit.namespace_id == namespace_id)
                        ).all()
                    )

                assert len(rows) == 3
                assert {memory.content for memory, _space_type in rows} == {fact}
                assert len({memory.merge_key for memory, _space_type in rows}) == 1
                shared_memory = next(memory for memory, space_type in rows if space_type == "shared-space")
                owner_local = next(
                    memory
                    for memory, space_type in rows
                    if space_type == "project-space" and memory.agent_id == agent_ids["owner"]
                )
                viewer_local = next(
                    memory
                    for memory, space_type in rows
                    if space_type == "project-space" and memory.agent_id == agent_ids["viewer"]
                )

                owner_list = client.get(
                    "/v1/adapters/bunkerai/memories",
                    params={"namespace_id": namespace_id, "agent_id": agent_ids["owner"]},
                )
                assert owner_list.status_code == 200
                assert {result["id"] for result in owner_list.json()["results"]} == {
                    shared_memory.id,
                    owner_local.id,
                }

                query = "Which checklist is used for release handoffs?"

                def search(agent_id: str | None) -> list[dict]:
                    payload = {
                        "namespace_id": namespace_id,
                        "query": query,
                        "limit": 10,
                    }
                    if agent_id is not None:
                        payload["agent_id"] = agent_id
                    response = client.post("/v1/adapters/bunkerai/search", json=payload)
                    assert response.status_code == 200
                    return response.json()["results"]

                owner_results = search(agent_ids["owner"])
                viewer_results = search(agent_ids["viewer"])
                observer_results = search(agent_ids["observer"])
                namespace_results = search(None)

                assert [result["id"] for result in owner_results] == [owner_local.id]
                assert [result["id"] for result in viewer_results] == [viewer_local.id]
                assert [result["id"] for result in observer_results] == [shared_memory.id]
                assert [result["id"] for result in namespace_results] == [shared_memory.id]

                all_result_ids = {
                    result["id"]
                    for results in (
                        owner_results,
                        viewer_results,
                        observer_results,
                        namespace_results,
                    )
                    for result in results
                }
                assert all_result_ids == {
                    shared_memory.id,
                    owner_local.id,
                    viewer_local.id,
                }
                assert owner_local.id not in {
                    result["id"] for result in viewer_results + observer_results + namespace_results
                }
                assert viewer_local.id not in {
                    result["id"] for result in owner_results + observer_results + namespace_results
                }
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
