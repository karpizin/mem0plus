from __future__ import annotations

import os
import tempfile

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


def test_namespace_purge_removes_only_its_resources_and_jobs() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "namespace-purge-job-isolation.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_MEM0_BRIDGE_ENABLED"] = "false"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        try:
            with TestClient(create_app()) as client:
                scopes: dict[str, dict[str, object]] = {}
                for scope_name in ("purged", "survivor"):
                    namespace_response = client.post(
                        "/v1/namespaces",
                        json={
                            "name": f"bunkerai:iso-07:{scope_name}",
                            "mode": "shared",
                            "source_systems": ["bunkerai"],
                        },
                    )
                    assert namespace_response.status_code == 201
                    namespace_id = namespace_response.json()["id"]
                    agent_ids: dict[str, str] = {}
                    for agent_name in ("alpha", "beta"):
                        agent_response = client.post(
                            f"/v1/namespaces/{namespace_id}/agents",
                            json={"name": agent_name, "source_system": "bunkerai"},
                        )
                        assert agent_response.status_code == 201
                        agent_ids[agent_name] = agent_response.json()["id"]
                    scopes[scope_name] = {
                        "namespace_id": namespace_id,
                        "agent_ids": agent_ids,
                    }

                def ingest(
                    scope_name: str,
                    *,
                    agent_name: str,
                    space_hint: str,
                    content: str,
                    dedupe_suffix: str,
                ) -> None:
                    scope = scopes[scope_name]
                    agent_ids = scope["agent_ids"]
                    assert isinstance(agent_ids, dict)
                    response = client.post(
                        "/v1/adapters/bunkerai/events",
                        json={
                            "namespace_id": scope["namespace_id"],
                            "agent_id": agent_ids[agent_name],
                            "event_type": "architecture_decision",
                            "event_origin": "user_input",
                            "space_hint": space_hint,
                            "messages": [{"role": "user", "content": content}],
                            "dedupe_key": f"iso-07:{scope_name}:{dedupe_suffix}",
                        },
                    )
                    assert response.status_code == 201

                for scope_name in scopes:
                    ingest(
                        scope_name,
                        agent_name="alpha",
                        space_hint="project-space",
                        content=f"We decided to keep the {scope_name} project baseline marker.",
                        dedupe_suffix="project-seed",
                    )
                    ingest(
                        scope_name,
                        agent_name="beta",
                        space_hint="agent-core",
                        content=f"We decided to keep the {scope_name} agent baseline marker.",
                        dedupe_suffix="agent-seed",
                    )
                    ingest(
                        scope_name,
                        agent_name="alpha",
                        space_hint="shared-space",
                        content=f"We decided to keep the {scope_name} shared baseline marker.",
                        dedupe_suffix="shared-seed",
                    )

                assert WorkerRunner.run_pending_jobs(worker_id="iso-07-seed-worker") == 6

                for scope_name in scopes:
                    ingest(
                        scope_name,
                        agent_name="alpha",
                        space_hint="project-space",
                        content=f"We decided to keep the {scope_name} pending project marker.",
                        dedupe_suffix="project-pending",
                    )
                    ingest(
                        scope_name,
                        agent_name="beta",
                        space_hint="agent-core",
                        content=f"We decided to keep the {scope_name} pending agent marker.",
                        dedupe_suffix="agent-pending",
                    )

                purged_namespace_id = scopes["purged"]["namespace_id"]
                survivor_namespace_id = scopes["survivor"]["namespace_id"]
                assert isinstance(purged_namespace_id, str)
                assert isinstance(survivor_namespace_id, str)

                with get_session_factory()() as session:
                    purged_episode_ids = set(
                        session.execute(
                            select(Episode.id).where(Episode.namespace_id == purged_namespace_id)
                        ).scalars()
                    )
                    purged_memory_ids = set(
                        session.execute(
                            select(MemoryUnit.id).where(MemoryUnit.namespace_id == purged_namespace_id)
                        ).scalars()
                    )
                    survivor_episode_ids_before = set(
                        session.execute(
                            select(Episode.id).where(Episode.namespace_id == survivor_namespace_id)
                        ).scalars()
                    )
                    survivor_memory_ids_before = set(
                        session.execute(
                            select(MemoryUnit.id).where(MemoryUnit.namespace_id == survivor_namespace_id)
                        ).scalars()
                    )
                    jobs_before = list(session.execute(select(Job)).scalars())

                assert len(purged_episode_ids) == 5
                assert len(purged_memory_ids) == 3
                assert len(survivor_episode_ids_before) == 5
                assert len(survivor_memory_ids_before) == 3
                assert len(jobs_before) == 16

                purged = client.delete(
                    "/v1/adapters/bunkerai/memories",
                    params={"namespace_id": purged_namespace_id},
                )
                assert purged.status_code == 204

                with get_session_factory()() as session:
                    purged_counts = {
                        "events": session.scalar(
                            select(func.count(MemoryEvent.id)).where(
                                MemoryEvent.namespace_id == purged_namespace_id
                            )
                        ),
                        "episodes": session.scalar(
                            select(func.count(Episode.id)).where(Episode.namespace_id == purged_namespace_id)
                        ),
                        "memories": session.scalar(
                            select(func.count(MemoryUnit.id)).where(
                                MemoryUnit.namespace_id == purged_namespace_id
                            )
                        ),
                        "audits": session.scalar(
                            select(func.count(AuditLog.id)).where(AuditLog.namespace_id == purged_namespace_id)
                        ),
                    }
                    survivor_counts_before_drain = {
                        "events": session.scalar(
                            select(func.count(MemoryEvent.id)).where(
                                MemoryEvent.namespace_id == survivor_namespace_id
                            )
                        ),
                        "episodes": session.scalar(
                            select(func.count(Episode.id)).where(
                                Episode.namespace_id == survivor_namespace_id
                            )
                        ),
                        "memories": session.scalar(
                            select(func.count(MemoryUnit.id)).where(
                                MemoryUnit.namespace_id == survivor_namespace_id
                            )
                        ),
                    }
                    jobs_after_purge = list(session.execute(select(Job)).scalars())

                assert purged_counts == {"events": 0, "episodes": 0, "memories": 0, "audits": 0}
                assert survivor_counts_before_drain == {"events": 5, "episodes": 5, "memories": 3}
                assert len(jobs_after_purge) == 8
                for job in jobs_after_purge:
                    payload = job.payload_json or {}
                    assert payload.get("episode_id") not in purged_episode_ids
                    assert payload.get("memory_unit_id") not in purged_memory_ids
                    assert payload.get("episode_id") in survivor_episode_ids_before or payload.get(
                        "memory_unit_id"
                    ) in survivor_memory_ids_before

                processed_after_purge = 0
                while processed := WorkerRunner.run_pending_jobs(worker_id="iso-07-survivor-worker"):
                    processed_after_purge += processed
                assert processed_after_purge == 7

                survivor_list = client.get(
                    "/v1/adapters/bunkerai/memories",
                    params={
                        "namespace_id": survivor_namespace_id,
                        "agent_id": scopes["survivor"]["agent_ids"]["alpha"],
                    },
                )
                assert survivor_list.status_code == 200
                survivor_memories = [result["memory"] for result in survivor_list.json()["results"]]
                assert len(survivor_memories) == 3
                assert any("survivor project baseline marker" in memory for memory in survivor_memories)
                assert any("survivor shared baseline marker" in memory for memory in survivor_memories)
                assert any("survivor pending project marker" in memory for memory in survivor_memories)
                assert not any("purged" in memory for memory in survivor_memories)

            with get_session_factory()() as session:
                assert (
                    session.scalar(
                        select(func.count(MemoryEvent.id)).where(
                            MemoryEvent.namespace_id == survivor_namespace_id
                        )
                    )
                    == 5
                )
                assert (
                    session.scalar(
                        select(func.count(Episode.id)).where(Episode.namespace_id == survivor_namespace_id)
                    )
                    == 5
                )
                assert (
                    session.scalar(
                        select(func.count(MemoryUnit.id)).where(
                            MemoryUnit.namespace_id == survivor_namespace_id
                        )
                    )
                    == 5
                )
                survivor_episode_ids_after = set(
                    session.execute(
                        select(Episode.id).where(Episode.namespace_id == survivor_namespace_id)
                    ).scalars()
                )
                survivor_memory_ids_after = set(
                    session.execute(
                        select(MemoryUnit.id).where(MemoryUnit.namespace_id == survivor_namespace_id)
                    ).scalars()
                )
                final_jobs = list(session.execute(select(Job)).scalars())

            assert len(final_jobs) == 10
            assert all(job.status == "completed" for job in final_jobs)
            for job in final_jobs:
                payload = job.payload_json or {}
                assert payload.get("episode_id") in survivor_episode_ids_after or payload.get(
                    "memory_unit_id"
                ) in survivor_memory_ids_after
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
