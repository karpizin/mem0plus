import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

from app.workers import main as worker_main
from app.workers import runner as worker_runner


class WorkerMainTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.heartbeat_path = Path(temporary.name) / "heartbeat"
        heartbeat = patch.object(worker_main, "HEARTBEAT_PATH", self.heartbeat_path)
        heartbeat.start()
        self.addCleanup(heartbeat.stop)

    @patch("app.workers.main.init_database")
    @patch("app.workers.main.touch_heartbeat")
    @patch("app.workers.main.WorkerRunner.run_pending_jobs")
    def test_stop_event_drains_current_cycle(self, run_pending_jobs, touch_heartbeat, init_database) -> None:
        stop = threading.Event()

        def finish_current(*, should_stop):
            self.assertFalse(should_stop())
            stop.set()
            return 1

        run_pending_jobs.side_effect = finish_current
        self.assertEqual(worker_main.run_forever(poll_seconds=60, stop_event=stop), 1)
        run_pending_jobs.assert_called_once()
        touch_heartbeat.assert_called_once()

    @patch("app.workers.main.init_database")
    def test_already_stopped_worker_does_not_initialize_database(self, init_database) -> None:
        stop = threading.Event()
        stop.set()
        self.assertEqual(worker_main.run_forever(stop_event=stop), 0)
        init_database.assert_not_called()

    def test_runner_commits_current_job_and_does_not_claim_next(self) -> None:
        stop = threading.Event()
        session = Mock()
        jobs = Mock()
        consolidation = Mock()
        first = SimpleNamespace(id="first", job_type="memory_consolidation", payload_json={
            "episode_id": "episode", "space_type": "private_user",
        })
        second = SimpleNamespace(id="second", job_type="memory_consolidation", payload_json={
            "episode_id": "other", "space_type": "private_user",
        })
        jobs.list_pending.return_value = [first, second]

        def complete_current(*_):
            stop.set()
            return "created", None

        consolidation.consolidate_episode.side_effect = complete_current
        with (
            patch.object(worker_runner, "get_session_factory", return_value=lambda: session),
            patch.object(worker_runner, "JobRepository", return_value=jobs),
            patch.object(worker_runner, "ConsolidationService", return_value=consolidation),
            patch.object(worker_runner, "LifecycleService"),
            patch.object(worker_runner, "MemoryUnitRepository"),
            patch.object(worker_runner, "increment_metric"),
        ):
            self.assertEqual(worker_runner.WorkerRunner.run_pending_jobs(should_stop=stop.is_set), 1)
        jobs.mark_running.assert_called_once_with(first)
        jobs.mark_completed.assert_called_once_with(first)
        jobs.mark_failed.assert_not_called()
        session.commit.assert_called_once()
        session.close.assert_called_once()

    @patch("app.workers.main.init_database")
    @patch("app.workers.main.WorkerRunner.run_pending_jobs", return_value=3)
    def test_run_once_initializes_database_and_processes_jobs(self, run_pending_jobs, init_database) -> None:
        processed = worker_main.run_once()

        self.assertEqual(processed, 3)
        init_database.assert_called_once()
        run_pending_jobs.assert_called_once()

    @patch("app.workers.main.time.sleep")
    @patch("app.workers.main.init_database")
    @patch("app.workers.main.WorkerRunner.run_pending_jobs", side_effect=[2, 0])
    def test_run_forever_honors_poll_interval_and_max_cycles(self, run_pending_jobs, init_database, sleep) -> None:
        processed = worker_main.run_forever(poll_seconds=0.25, max_cycles=2)

        self.assertEqual(processed, 2)
        init_database.assert_called_once()
        self.assertEqual(run_pending_jobs.call_count, 2)
        sleep.assert_called_once_with(0.25)

    @patch("app.workers.main.time.sleep")
    @patch("app.workers.main.init_database", side_effect=[RuntimeError("db down"), None])
    @patch("app.workers.main.log_event")
    def test_initialize_database_with_retry_retries_until_success(self, log_event, init_database, sleep) -> None:
        worker_main.initialize_database_with_retry(poll_seconds=0.5, max_attempts=3)

        self.assertEqual(init_database.call_count, 2)
        sleep.assert_called_once_with(0.5)
        log_event.assert_any_call(
            worker_main.logger,
            "worker.database.retrying",
            level=ANY,
            attempts=1,
            poll_seconds=0.5,
            error="db down",
        )

    @patch("app.workers.main.time.sleep")
    @patch("app.workers.main.init_database", side_effect=RuntimeError("db down"))
    def test_initialize_database_with_retry_raises_after_max_attempts(self, init_database, sleep) -> None:
        with self.assertRaises(RuntimeError):
            worker_main.initialize_database_with_retry(poll_seconds=0.5, max_attempts=2)

        self.assertEqual(init_database.call_count, 2)
        self.assertEqual(sleep.call_count, 1)

    @patch("app.workers.main.run_once", return_value=1)
    def test_main_once_returns_zero(self, run_once) -> None:
        exit_code = worker_main.main(["--once"])

        self.assertEqual(exit_code, 0)
        run_once.assert_called_once()

    def test_touch_heartbeat_writes_file(self) -> None:
        worker_main.touch_heartbeat()
        self.assertTrue(self.heartbeat_path.exists())
