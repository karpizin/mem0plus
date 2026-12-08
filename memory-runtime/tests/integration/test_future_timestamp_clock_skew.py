from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import select

import app.services.ingestion as ingestion_module
from app.config import get_settings
from app.database import Base, get_engine, get_session_factory, reset_database_caches
from app.main import create_app
from app.models.memory_event import MemoryEvent
from app.models.memory_unit import MemoryUnit
from app.workers.runner import WorkerRunner


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def test_far_future_timestamp_cannot_freeze_memory_order(monkeypatch) -> None:
    server_times = iter(
        (
            datetime(2031, 1, 1, 9, 0, tzinfo=timezone.utc),
            datetime(2031, 1, 1, 9, 1, tzinfo=timezone.utc),
        )
    )
    monkeypatch.setattr(ingestion_module, "_utcnow", lambda: next(server_times))

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = os.path.join(temp_dir, "future-clock-skew.db")
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = f"sqlite+pysqlite:///{db_path}"
        os.environ["MEMORY_RUNTIME_AUTO_CREATE_TABLES"] = "true"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        os.environ["MEMORY_RUNTIME_MAX_FUTURE_CLOCK_SKEW_SECONDS"] = "300"
        get_settings.cache_clear()
        reset_database_caches()
        Base.metadata.create_all(bind=get_engine())

        try:
            with TestClient(create_app()) as client:
                context = client.post(
                    "/v1/adapters/bunkerai/bootstrap",
                    json={
                        "namespace_name": "bunkerai:time:future-skew",
                        "agent_name": "planner",
                        "external_ref": "bunkerai:time:future-skew",
                    },
                ).json()
                namespace_id = context["namespace_id"]
                agent_id = context["agent_id"]

                def ingest(*, content: str, timestamp: str, dedupe_key: str):
                    response = client.post(
                        "/v1/adapters/bunkerai/events",
                        json={
                            "namespace_id": namespace_id,
                            "agent_id": agent_id,
                            "session_id": "time-02",
                            "event_type": "architecture_decision",
                            "event_origin": "user_input",
                            "timestamp": timestamp,
                            "space_hint": "project-space",
                            "messages": [{"role": "user", "content": content}],
                            "metadata": {},
                            "dedupe_key": dedupe_key,
                        },
                    )
                    assert response.status_code == 201
                    return response.json()["event"]

                future_fact = ingest(
                    content="We do not use Postgres as the primary database for memory-runtime.",
                    timestamp="2099-01-01T00:00:00Z",
                    dedupe_key="time-02:skewed-future",
                )
                current_fact = ingest(
                    content="We use Postgres as the primary database for memory-runtime.",
                    timestamp="2031-01-01T09:01:00Z",
                    dedupe_key="time-02:current-correction",
                )

                adjustment = future_fact["payload_json"]["timestamp_adjustment"]
                assert adjustment == {
                    "reason": "future_clock_skew",
                    "claimed_at": "2099-01-01T00:00:00+00:00",
                    "effective_at": "2031-01-01T09:00:00+00:00",
                    "max_future_skew_seconds": 300.0,
                }
                assert "timestamp_adjustment" not in current_fact["payload_json"]

                while WorkerRunner.run_pending_jobs(worker_id="time-02-worker"):
                    pass

            with get_session_factory()() as session:
                events = {
                    event.dedupe_key: event
                    for event in session.execute(
                        select(MemoryEvent).where(MemoryEvent.namespace_id == namespace_id)
                    ).scalars()
                }
                active_memories = list(
                    session.execute(
                        select(MemoryUnit).where(
                            MemoryUnit.namespace_id == namespace_id,
                            MemoryUnit.status == "active",
                        )
                    ).scalars()
                )

            assert _as_utc(events["time-02:skewed-future"].event_ts) == datetime(
                2031, 1, 1, 9, 0, tzinfo=timezone.utc
            )
            assert _as_utc(events["time-02:current-correction"].event_ts) == datetime(
                2031, 1, 1, 9, 1, tzinfo=timezone.utc
            )
            assert len(active_memories) == 1
            assert active_memories[0].content == (
                "We use Postgres as the primary database for memory-runtime."
            )
        finally:
            reset_database_caches()
            for key in (
                "MEMORY_RUNTIME_POSTGRES_DSN",
                "MEMORY_RUNTIME_AUTO_CREATE_TABLES",
                "MEMORY_RUNTIME_ENV",
                "MEMORY_RUNTIME_MAX_FUTURE_CLOCK_SKEW_SECONDS",
            ):
                os.environ.pop(key, None)
            get_settings.cache_clear()
            reset_database_caches()
