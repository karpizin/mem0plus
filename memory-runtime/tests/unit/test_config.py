import os
import unittest

from app.config import Settings, get_settings


class SettingsTests(unittest.TestCase):
    def tearDown(self) -> None:
        for key in (
            "MEMORY_RUNTIME_APP_NAME",
            "MEMORY_RUNTIME_ENV",
            "MEMORY_RUNTIME_DEBUG",
            "MEMORY_RUNTIME_API_PREFIX",
            "MEMORY_RUNTIME_API_PORT",
            "MEMORY_RUNTIME_WORKER_POLL_SECONDS",
            "MEMORY_RUNTIME_WORKER_STALE_AFTER_SECONDS",
            "MEMORY_RUNTIME_STALLED_JOB_AFTER_SECONDS",
            "MEMORY_RUNTIME_MAX_FUTURE_CLOCK_SKEW_SECONDS",
            "MEMORY_RUNTIME_POSTGRES_DSN",
            "MEMORY_RUNTIME_REDIS_URL",
            "MEMORY_RUNTIME_SENSITIVE_MEMORY_POLICY",
            "MEMORY_RUNTIME_MASK_SENSITIVE_MEMORY_OUTPUTS",
        ):
            os.environ.pop(key, None)
        get_settings.cache_clear()

    def test_default_settings(self) -> None:
        get_settings.cache_clear()

        settings = get_settings()

        self.assertEqual(
            settings,
            Settings(
                app_name="mem0plus",
                environment="development",
                debug=False,
                api_prefix="/v1",
                api_port=8080,
                worker_poll_seconds=2.0,
                worker_stale_after_seconds=30.0,
                stalled_job_after_seconds=60.0,
                max_future_clock_skew_seconds=300.0,
                postgres_dsn="sqlite+pysqlite:///./memory_runtime.db",
                redis_url="redis://localhost:6379/0",
                auto_create_tables=True,
                mem0_bridge_enabled=False,
                mem0_base_url=None,
                mem0_api_key=None,
                mem0_timeout_seconds=5.0,
                sensitive_memory_policy="reject",
                mask_sensitive_memory_outputs=True,
            ),
        )

    def test_settings_from_environment(self) -> None:
        os.environ["MEMORY_RUNTIME_APP_NAME"] = "Custom Runtime"
        os.environ["MEMORY_RUNTIME_ENV"] = "test"
        os.environ["MEMORY_RUNTIME_DEBUG"] = "true"
        os.environ["MEMORY_RUNTIME_API_PREFIX"] = "/api"
        os.environ["MEMORY_RUNTIME_API_PORT"] = "9090"
        os.environ["MEMORY_RUNTIME_WORKER_POLL_SECONDS"] = "0.5"
        os.environ["MEMORY_RUNTIME_WORKER_STALE_AFTER_SECONDS"] = "15"
        os.environ["MEMORY_RUNTIME_STALLED_JOB_AFTER_SECONDS"] = "45"
        os.environ["MEMORY_RUNTIME_MAX_FUTURE_CLOCK_SKEW_SECONDS"] = "90"
        os.environ["MEMORY_RUNTIME_POSTGRES_DSN"] = "postgresql://db/test"
        os.environ["MEMORY_RUNTIME_REDIS_URL"] = "redis://cache/1"
        os.environ["MEMORY_RUNTIME_SENSITIVE_MEMORY_POLICY"] = "mark"
        os.environ["MEMORY_RUNTIME_MASK_SENSITIVE_MEMORY_OUTPUTS"] = "false"
        get_settings.cache_clear()

        settings = get_settings()

        self.assertEqual(settings.app_name, "Custom Runtime")
        self.assertEqual(settings.environment, "test")
        self.assertTrue(settings.debug)
        self.assertEqual(settings.api_prefix, "/api")
        self.assertEqual(settings.api_port, 9090)
        self.assertEqual(settings.worker_poll_seconds, 0.5)
        self.assertEqual(settings.worker_stale_after_seconds, 15.0)
        self.assertEqual(settings.stalled_job_after_seconds, 45.0)
        self.assertEqual(settings.max_future_clock_skew_seconds, 90.0)
        self.assertEqual(settings.postgres_dsn, "postgresql://db/test")
        self.assertEqual(settings.redis_url, "redis://cache/1")
        self.assertEqual(settings.sensitive_memory_policy, "mark")
        self.assertFalse(settings.mask_sensitive_memory_outputs)
