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
from app.models.agent import Agent
from app.models.memory_space import MemorySpace
from app.models.namespace import Namespace
from app.repositories.namespaces import NamespaceRepository


def test_concurrent_bootstrap_returns_one_complete_agent_scope() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "concurrent-bootstrap.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        try:
            actor_count = 12
            read_gate = threading.Barrier(actor_count)
            call_lock = threading.Lock()
            initial_read_count = 0
            original_get_by_name = NamespaceRepository.get_by_name

            def synchronize_initial_reads(repository: NamespaceRepository, name: str):
                nonlocal initial_read_count
                namespace = original_get_by_name(repository, name)
                with call_lock:
                    should_wait = initial_read_count < actor_count
                    initial_read_count += 1
                if should_wait:
                    read_gate.wait(timeout=10)
                return namespace

            payload = {
                "namespace_name": "openclaw:race:concurrent-bootstrap",
                "agent_name": "planner",
                "external_ref": "openclaw:race:concurrent-bootstrap",
            }

            with TestClient(create_app()) as client:
                with patch.object(NamespaceRepository, "get_by_name", synchronize_initial_reads):
                    with ThreadPoolExecutor(max_workers=actor_count) as executor:
                        responses = list(
                            executor.map(
                                lambda _index: client.post(
                                    "/v1/adapters/openclaw/bootstrap",
                                    json=payload,
                                ),
                                range(actor_count),
                            )
                        )

            assert {response.status_code for response in responses} == {200}
            response_payloads = [response.json() for response in responses]
            assert len({response["namespace_id"] for response in response_payloads}) == 1
            assert len({response["agent_id"] for response in response_payloads}) == 1

            namespace_id = response_payloads[0]["namespace_id"]
            agent_id = response_payloads[0]["agent_id"]
            with get_session_factory()() as session:
                namespace_count = session.scalar(
                    select(func.count(Namespace.id)).where(Namespace.name == payload["namespace_name"])
                )
                agent_count = session.scalar(
                    select(func.count(Agent.id)).where(
                        Agent.namespace_id == namespace_id,
                        Agent.external_ref == payload["external_ref"],
                    )
                )
                spaces = list(
                    session.execute(
                        select(MemorySpace).where(
                            MemorySpace.namespace_id == namespace_id,
                            MemorySpace.agent_id == agent_id,
                        )
                    ).scalars()
                )

            assert namespace_count == 1
            assert agent_count == 1
            assert {space.space_type for space in spaces} == {
                "agent-core",
                "project-space",
                "session-space",
            }
            assert len(spaces) == 3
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
