from __future__ import annotations

import logging
import os
import threading
from datetime import datetime
from uuid import uuid4

from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.config import get_settings
from app.database import get_session_factory
from app.logging_utils import current_request_id, log_event
from app.models.episode import Episode
from app.repositories.jobs import JobRepository
from app.repositories.memory_units import MemoryUnitRepository
from app.services.consolidation import ConsolidationService
from app.services.lifecycle import LifecycleService
from app.telemetry.metrics import increment_metric


logger = logging.getLogger(__name__)


class WorkerRunner:
    @classmethod
    def run_pending_jobs(
        cls,
        *,
        worker_id: str | None = None,
        now: datetime | None = None,
    ) -> int:
        session_factory = get_session_factory()
        settings = get_settings()
        effective_worker_id = worker_id or cls._worker_id()
        processed = 0
        session: Session = session_factory()
        try:
            jobs = JobRepository(session)
            consolidation = ConsolidationService(session)
            lifecycle = LifecycleService(session)
            memory_units = MemoryUnitRepository(session)

            reclaimed = jobs.requeue_expired_leases(now=now)
            session.commit()
            if reclaimed:
                log_event(
                    logger,
                    "worker.jobs.reclaimed",
                    worker_id=effective_worker_id,
                    reclaimed=reclaimed,
                )

            pending_job_ids = jobs.list_pending_ids(now=now)
            # End the snapshot read transaction before workers compete for the
            # same rows. Each claim below is an atomic compare-and-set from
            # pending to running, so only one worker can own a job.
            session.rollback()
            for job_id in pending_job_ids:
                job = jobs.claim_pending(
                    job_id,
                    lease_owner=effective_worker_id,
                    lease_seconds=settings.stalled_job_after_seconds,
                    now=now,
                )
                if job is None:
                    session.rollback()
                    continue
                job_type = job.job_type
                job_payload = dict(job.payload_json)
                lease_expires_at = job.lease_expires_at
                # Persist queue ownership before slow external work.  Otherwise
                # SQLite keeps a write lock for the whole LLM extraction call and
                # concurrent ingestion starts failing with "database is locked".
                session.commit()
                token = current_request_id.set(job_payload.get("request_id"))
                external_scope: tuple[str, str | None] | None = None
                try:
                    log_event(
                        logger,
                        "worker.job.started",
                        job_id=job_id,
                        job_type=job_type,
                        worker_id=effective_worker_id,
                        lease_expires_at=lease_expires_at,
                        payload=job_payload,
                    )
                    if job_type == "memory_consolidation":
                        episode = session.get(Episode, job_payload["episode_id"])
                        if episode is None:
                            raise LookupError("Episode not found for consolidation job")
                        space_type = job_payload["space_type"]
                        consolidation.consolidate_episode(episode, space_type)
                    elif job_type in {"memory_decay", "memory_eviction"}:
                        memory_unit = memory_units.get_by_id(job_payload["memory_unit_id"])
                        if memory_unit is None:
                            raise LookupError("Memory unit not found for lifecycle job")
                        lifecycle.apply_transition(
                            memory_unit=memory_unit,
                            space_type=job_payload["space_type"],
                        )
                    elif job_type == "mem0_sync":
                        memory_unit = memory_units.get_by_id(job_payload["memory_unit_id"])
                        episode = session.get(Episode, job_payload["episode_id"])
                        if memory_unit is None or episode is None:
                            raise LookupError("Memory unit or episode not found for Mem0 sync job")
                        external_scope = (memory_unit.namespace_id, memory_unit.agent_id)
                        consolidation.sync_to_mem0(
                            memory_unit,
                            episode,
                            job_payload["space_type"],
                        )
                    if not jobs.mark_completed_by_owner(
                        job_id,
                        lease_owner=effective_worker_id,
                        now=now,
                    ):
                        session.rollback()
                        if external_scope is not None:
                            namespace_id, agent_id = external_scope
                            consolidation.delete_external_scope(
                                namespace_id=namespace_id,
                                agent_id=agent_id,
                            )
                            increment_metric("mem0_sync_compensating_delete_total")
                            log_event(
                                logger,
                                "worker.mem0_sync.compensating_delete",
                                level=logging.WARNING,
                                job_id=job_id,
                                namespace_id=namespace_id,
                                agent_id=agent_id,
                            )
                        log_event(
                            logger,
                            "worker.job.lease_lost",
                            level=logging.WARNING,
                            job_id=job_id,
                            job_type=job_type,
                            worker_id=effective_worker_id,
                        )
                        continue
                    increment_metric("jobs_processed_total")
                    session.commit()
                    processed += 1
                    log_event(
                        logger,
                        "worker.job.completed",
                        job_id=job_id,
                        job_type=job_type,
                        worker_id=effective_worker_id,
                        processed=processed,
                    )
                except StaleDataError as exc:
                    # A user correction or newer worker changed the memory after
                    # this job read it. Discard the stale side effects and finish
                    # the job so the obsolete episode is never replayed.
                    session.rollback()
                    discarded = jobs.mark_completed_by_owner(
                        job_id,
                        lease_owner=effective_worker_id,
                        now=now,
                    )
                    if discarded:
                        increment_metric("jobs_processed_total")
                        increment_metric("jobs_stale_write_discarded_total")
                        session.commit()
                        processed += 1
                    else:
                        session.rollback()
                    log_event(
                        logger,
                        "worker.job.stale_write_discarded",
                        level=logging.WARNING,
                        job_id=job_id,
                        job_type=job_type,
                        worker_id=effective_worker_id,
                        discarded=discarded,
                        error=str(exc),
                    )
                    continue
                except Exception as exc:  # noqa: BLE001
                    session.rollback()
                    marked_failed = jobs.mark_failed_by_owner(
                        job_id,
                        str(exc),
                        lease_owner=effective_worker_id,
                        now=now,
                    )
                    if marked_failed:
                        increment_metric("jobs_failed_total")
                        session.commit()
                    else:
                        session.rollback()
                        log_event(
                            logger,
                            "worker.job.cancelled_during_execution",
                            level=logging.WARNING,
                            job_id=job_id,
                            job_type=job_type,
                            worker_id=effective_worker_id,
                            error=str(exc),
                        )
                        continue
                    log_event(
                        logger,
                        "worker.job.failed",
                        level=logging.ERROR,
                        job_id=job_id,
                        job_type=job_type,
                        worker_id=effective_worker_id,
                        marked_failed=marked_failed,
                        payload=job_payload,
                        error_type=type(exc).__name__,
                    )
                    raise
                finally:
                    current_request_id.reset(token)
            return processed
        finally:
            session.close()

    @staticmethod
    def _worker_id() -> str:
        return f"worker:{os.getpid()}:{threading.get_ident()}:{uuid4().hex[:8]}"
