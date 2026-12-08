from __future__ import annotations

import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import get_settings
from app.database import Base, get_engine, get_session_factory, reset_database_caches
from app.main import create_app
from app.models.episode import Episode
from app.models.job import Job
from app.models.memory_event import MemoryEvent
from app.schemas.event import EventCreate, EventMessage
from app.services.ingestion import IngestionService


class IngestionIdempotencyIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "ingestion-idempotency.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{self.db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        with TestClient(create_app()) as client:
            response = client.post(
                "/v1/adapters/openclaw/bootstrap",
                json={
                    "namespace_name": "openclaw:race:duplicate-delivery",
                    "agent_name": "planner",
                    "external_ref": "openclaw:race:duplicate-delivery",
                },
            )
        self.assertEqual(response.status_code, 200)
        context = response.json()
        self.namespace_id = context["namespace_id"]
        self.agent_id = context["agent_id"]

    def tearDown(self) -> None:
        reset_database_caches()
        self.temp_dir.cleanup()
        for key in (
            "MEMORY_RUNTIME_POSTGRES_DSN",
            "MEMORY_RUNTIME_AUTO_CREATE_TABLES",
            "MEMORY_RUNTIME_ENV",
        ):
            os.environ.pop(key, None)
        get_settings.cache_clear()
        reset_database_caches()

    def test_duplicate_delivery_storm_has_one_observable_effect(self) -> None:
        actor_count = 16
        start = threading.Barrier(actor_count)
        payload = EventCreate(
            namespace_id=self.namespace_id,
            agent_id=self.agent_id,
            session_id="race-01",
            source_system="openclaw",
            event_type="conversation_turn",
            event_origin="user_input",
            space_hint="project-space",
            messages=[EventMessage(role="user", content="Remember that the pilot uses Postgres.")],
            dedupe_key="race-01:duplicate-delivery",
        )

        def submit() -> tuple[str, str]:
            start.wait(timeout=10)
            session = get_session_factory()()
            try:
                result = IngestionService(session).ingest_event(payload)
                return result.id, result.episode_id
            finally:
                session.close()

        with ThreadPoolExecutor(max_workers=actor_count) as executor:
            results = list(executor.map(lambda _index: submit(), range(actor_count)))

        self.assertEqual(len({event_id for event_id, _episode_id in results}), 1)
        self.assertEqual(len({episode_id for _event_id, episode_id in results}), 1)

        with get_session_factory()() as session:
            event_count = session.scalar(
                select(func.count(MemoryEvent.id)).where(
                    MemoryEvent.namespace_id == self.namespace_id,
                    MemoryEvent.agent_id == self.agent_id,
                    MemoryEvent.dedupe_key == "race-01:duplicate-delivery",
                )
            )
            episode_count = session.scalar(
                select(func.count(Episode.id)).where(Episode.namespace_id == self.namespace_id)
            )
            consolidation_job_count = session.scalar(
                select(func.count(Job.id)).where(Job.job_type == "memory_consolidation")
            )

        self.assertEqual(event_count, 1)
        self.assertEqual(episode_count, 1)
        self.assertEqual(consolidation_job_count, 1)


if __name__ == "__main__":
    unittest.main()
