from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect


class MigrationTests(unittest.TestCase):
    def test_alembic_upgrade_creates_core_tables(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "alembic_runtime.db"
            database_url = f"sqlite:///{db_path}"

            config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
            config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "migrations"))
            config.set_main_option("sqlalchemy.url", database_url)

            old_cwd = os.getcwd()
            try:
                os.chdir(Path(__file__).resolve().parents[2])
                command.upgrade(config, "head")
            finally:
                os.chdir(old_cwd)

            engine = create_engine(database_url)
            inspector = inspect(engine)
            table_names = set(inspector.get_table_names())
            self.assertTrue(
                {"agents", "episodes", "memory_events", "memory_spaces", "namespaces"}.issubset(table_names)
            )
            memory_event_columns = {column["name"] for column in inspector.get_columns("memory_events")}
            self.assertIn("event_origin", memory_event_columns)
            memory_event_indexes = {index["name"]: index for index in inspector.get_indexes("memory_events")}
            self.assertTrue(memory_event_indexes["uq_memory_events_namespace_agent_space_dedupe"]["unique"])
            self.assertTrue(
                memory_event_indexes["uq_memory_events_namespace_agent_dedupe_without_space"]["unique"]
            )
            self.assertTrue(
                memory_event_indexes["uq_memory_events_namespace_space_dedupe_without_agent"]["unique"]
            )
            self.assertTrue(
                memory_event_indexes["uq_memory_events_namespace_dedupe_without_agent_space"]["unique"]
            )
            job_columns = {column["name"] for column in inspector.get_columns("jobs")}
            self.assertIn("lease_owner", job_columns)
            self.assertIn("lease_expires_at", job_columns)
            memory_unit_columns = {column["name"] for column in inspector.get_columns("memory_units")}
            self.assertIn("revision", memory_unit_columns)
            agent_indexes = {index["name"]: index for index in inspector.get_indexes("agents")}
            self.assertTrue(agent_indexes["uq_agents_namespace_external_ref"]["unique"])
            self.assertIn("alembic_version", table_names)
