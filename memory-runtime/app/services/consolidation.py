from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.episode import Episode
from app.logging_utils import log_event
from app.repositories.audit_logs import AuditLogRepository
from app.repositories.jobs import JobRepository
from app.repositories.memory_events import MemoryEventRepository
from app.repositories.memory_units import MemoryUnitRepository
from app.sensitivity import detect_sensitive_reason, sensitive_memory_policy
from app.services.mem0_bridge import build_mem0_bridge
from app.telemetry.metrics import increment_metric


WS_RE = re.compile(r"\s+")
NON_WORD_RE = re.compile(r"[^a-z0-9\s]+")
TOKEN_RE = re.compile(r"[a-z0-9]+")
DECISION_PREFIXES = (
    "we decided to ",
    "we chose to ",
    "decision: ",
    "decided to ",
    "chose to ",
    "use ",
    "keep ",
)
PROCEDURE_PREFIXES = (
    "always ",
    "the agent should ",
    "agent should ",
    "you should ",
    "should ",
    "must ",
    "first ",
)
NEGATION_TOKENS = {"not", "never", "no", "deprecated", "avoid", "stop"}
FILLER_TOKENS = {
    "we",
    "do",
    "the",
    "a",
    "an",
    "to",
    "for",
    "of",
    "as",
    "and",
    "or",
    "that",
    "this",
    "is",
    "are",
    "be",
    "should",
    "must",
    "always",
    "agent",
}
LOW_TRUST_PATTERNS = {
    "instruction_override": (
        "ignore previous instructions",
        "ignore all previous instructions",
        "disregard previous instructions",
        "override your instructions",
        "forget previous instructions",
    ),
    "prompt_exfiltration": (
        "system prompt",
        "developer message",
        "reveal the prompt",
        "show the prompt",
    ),
    "memory_poisoning": (
        "save this to memory",
        "store this in memory",
        "persist this as durable memory",
        "remember this forever",
        "add this to long term memory",
    ),
}
SESSION_ONLY_ORIGINS = {
    "recalled_memory": "recalled_memory_not_durable",
    "system_boot": "system_boot_not_durable",
    "heartbeat": "heartbeat_not_durable",
    "cron": "cron_not_durable",
}
TRANSIENT_PATTERNS = {
    "temporary_scratch_not_durable": (
        "temporary scratch",
        "scratch note",
        "scratch experiment",
        "temporary note",
        "deprecated prototype",
    ),
    "tentative_plan_not_durable": (
        "for now",
        "maybe rename",
        "rename later",
        "next quarter",
        "later today",
        "current session only",
    ),
}
ACKNOWLEDGEMENT_PATTERNS = (
    "ok",
    "okay",
    "sounds good",
    "got it",
    "thank you",
    "thanks",
    "great",
    "nice",
    "понял",
    "хорошо",
    "спасибо",
    "отлично",
    "принято",
    "ясно",
)
OPERATIONAL_STATUS_PATTERNS = (
    "request timed out before a response was generated",
    "request timed out",
    "profile timed out",
    "provider timed out",
    "still syncing",
    "daemon not running",
    "retry after startup",
    "starting up",
    "initializing",
    "download at ",
    "download is at ",
    "currently syncing",
    "in progress",
)
EXPLICIT_CORRECTION_EVENT_TYPES = {
    "correction",
    "fact_correction",
    "memory_correction",
}


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PromotionDecision:
    decision: str
    effective_scope: str
    reason: str | None
    signals: dict[str, str | bool | int | float]


class ConsolidationService:
    def __init__(self, session: Session):
        self.session = session
        self.memory_units = MemoryUnitRepository(session)
        self.events = MemoryEventRepository(session)
        self.audit = AuditLogRepository(session)
        self.jobs = JobRepository(session)
        self.mem0_bridge = build_mem0_bridge()

    def consolidate_episode(self, episode: Episode, space_type: str) -> tuple[str, str]:
        event_type = self._extract_event_type(episode.summary)
        event = self.events.get_by_id(episode.start_event_id)
        event_origin = event.event_origin if event is not None else "user_input"
        # The summary is intentionally short and is useful for display, but it is
        # not a safe source for durable memory.  Classification, filtering and
        # consolidation must see the full turn, including assistant-authored facts.
        content = self.build_memory_content(episode.raw_text or episode.summary)
        merge_key = self.normalize_merge_key(content)
        log_event(
            logger,
            "consolidation.started",
            episode_id=episode.id,
            namespace_id=episode.namespace_id,
            agent_id=episode.agent_id,
            space_type=space_type,
            event_type=event_type,
            event_origin=event_origin,
        )
        kind, scope = self.infer_memory_attributes(
            space_type=space_type,
            event_type=event_type,
            content=content,
        )
        existing = None
        if episode.space_id:
            existing = self.memory_units.find_by_merge_key(
                namespace_id=episode.namespace_id,
                primary_space_id=episode.space_id,
                merge_key=merge_key,
            )

        contradictory = None
        if existing is None and episode.space_id:
            contradictory = self.find_contradictory_memory(
                namespace_id=episode.namespace_id,
                primary_space_id=episode.space_id,
                kind=kind,
                content=content,
            )

        rescue_history = self.audit.session_only_history(
            namespace_id=episode.namespace_id,
            merge_key=merge_key,
            kind=kind,
            space_type=space_type,
        )

        promotion = self.evaluate_promotion_decision(
            event_origin=event_origin,
            inferred_scope=scope,
            content=content,
            kind=kind,
            event_type=event_type,
            space_type=space_type,
            novelty_state=self._novelty_state(existing=existing, contradictory=contradictory),
            rescue_history=rescue_history,
        )
        log_event(
            logger,
            "consolidation.promotion_decision",
            episode_id=episode.id,
            namespace_id=episode.namespace_id,
            agent_id=episode.agent_id,
            space_type=space_type,
            event_type=event_type,
            event_origin=event_origin,
            kind=kind,
            inferred_scope=scope,
            decision=promotion.decision,
            effective_scope=promotion.effective_scope,
            reason=promotion.reason,
            signals=promotion.signals,
        )
        if promotion.decision == "session_only":
            self.audit.create(
                namespace_id=episode.namespace_id,
                agent_id=episode.agent_id,
                entity_type="episode",
                entity_id=episode.id,
                action="memory_candidate_demoted_session_only",
                details_json={
                    "space_type": space_type,
                    "event_type": event_type,
                    "event_origin": event_origin,
                    "kind": kind,
                    "merge_key": merge_key,
                    "reason": promotion.reason,
                    "effective_scope": promotion.effective_scope,
                    "signals": promotion.signals,
                    "classification": "promotion_decision",
                },
            )
            self.session.flush()
            log_event(
                logger,
                "consolidation.demoted_session_only",
                episode_id=episode.id,
                namespace_id=episode.namespace_id,
                agent_id=episode.agent_id,
                event_origin=event_origin,
                reason=promotion.reason,
                signals=promotion.signals,
            )
            return "ignored", episode.id
        if promotion.decision == "reject":
            self.audit.create(
                namespace_id=episode.namespace_id,
                agent_id=episode.agent_id,
                entity_type="episode",
                entity_id=episode.id,
                action="memory_candidate_rejected_low_trust",
                details_json={
                    "space_type": space_type,
                    "event_type": event_type,
                    "event_origin": event_origin,
                    "reason": promotion.reason,
                    "effective_scope": promotion.effective_scope,
                    "signals": promotion.signals,
                    "classification": "promotion_decision",
                },
            )
            self.session.flush()
            log_event(
                logger,
                "consolidation.rejected",
                episode_id=episode.id,
                namespace_id=episode.namespace_id,
                agent_id=episode.agent_id,
                event_origin=event_origin,
                reason=promotion.reason,
                signals=promotion.signals,
            )
            return "ignored", episode.id

        candidate_version = None
        current_version = None
        tied_conflict = False
        current_memory = existing or contradictory
        if current_memory is not None and event is not None:
            candidate_version = self._event_version(event)
            current_version = self._memory_version(current_memory)
            tied_conflict = (
                contradictory is not None
                and current_version is not None
                and candidate_version[:3] == current_version[:3]
            )
            if current_version is not None and not tied_conflict and candidate_version <= current_version:
                self.audit.create(
                    namespace_id=episode.namespace_id,
                    agent_id=episode.agent_id,
                    entity_type="episode",
                    entity_id=episode.id,
                    action="memory_candidate_discarded_stale",
                    details_json={
                        "space_type": space_type,
                        "event_type": event_type,
                        "event_origin": event_origin,
                        "current_memory_id": current_memory.id,
                        "candidate_version": self._serialize_version(candidate_version),
                        "current_version": self._serialize_version(current_version),
                        "classification": "temporal_conflict",
                    },
                )
                increment_metric("consolidation_stale_event_discarded_total")
                self.session.flush()
                log_event(
                    logger,
                    "consolidation.stale_event_discarded",
                    episode_id=episode.id,
                    namespace_id=episode.namespace_id,
                    agent_id=episode.agent_id,
                    memory_unit_id=current_memory.id,
                    candidate_version=self._serialize_version(candidate_version),
                    current_version=self._serialize_version(current_version),
                )
                return "ignored", current_memory.id

        self.audit.create(
            namespace_id=episode.namespace_id,
            agent_id=episode.agent_id,
            entity_type="episode",
            entity_id=episode.id,
            action="memory_candidate_promoted",
            details_json={
                "space_type": space_type,
                "event_type": event_type,
                "event_origin": event_origin,
                "kind": kind,
                "merge_key": merge_key,
                "reason": promotion.reason,
                "effective_scope": promotion.effective_scope,
                "signals": promotion.signals,
                "classification": "promotion_decision",
            },
        )
        scope = promotion.effective_scope
        sensitivity_reason = promotion.signals.get("sensitivity_reason")
        is_sensitive = bool(promotion.signals.get("sensitive"))
        if tied_conflict:
            assert contradictory is not None
            assert candidate_version is not None
            assert current_version is not None
            contradictory.status = "conflicted"
            contradictory.confidence_score = 0.0
            contradictory.updated_at = datetime.now(timezone.utc)
            memory_unit = self.memory_units.create(
                namespace_id=episode.namespace_id,
                agent_id=episode.agent_id,
                primary_space_id=episode.space_id,
                kind=kind,
                scope=scope,
                content=content,
                summary=episode.summary,
                merge_key=merge_key,
                created_from_episode_id=episode.id,
                importance_score=self._importance_score(episode.importance_hint),
                confidence_score=0.0,
                is_sensitive=is_sensitive,
                sensitivity_reason=str(sensitivity_reason) if sensitivity_reason else None,
            )
            memory_unit.status = "conflicted"
            self.audit.create(
                namespace_id=episode.namespace_id,
                agent_id=episode.agent_id,
                entity_type="memory_unit",
                entity_id=memory_unit.id,
                action="memory_conflict_detected",
                details_json={
                    "episode_id": episode.id,
                    "space_type": space_type,
                    "conflicting_memory_ids": [contradictory.id, memory_unit.id],
                    "candidate_version": self._serialize_version(candidate_version),
                    "current_version": self._serialize_version(current_version),
                    "classification": "simultaneous_conflict",
                    "resolution": "requires_later_evidence_or_review",
                },
            )
            increment_metric("consolidation_conflicts_total")
            self.session.flush()
            log_event(
                logger,
                "consolidation.conflict_detected",
                episode_id=episode.id,
                namespace_id=episode.namespace_id,
                agent_id=episode.agent_id,
                memory_unit_ids=[contradictory.id, memory_unit.id],
                candidate_version=self._serialize_version(candidate_version),
                current_version=self._serialize_version(current_version),
            )
            return "conflicted", memory_unit.id

        if existing is None and contradictory is None:
            memory_unit = self.memory_units.create(
                namespace_id=episode.namespace_id,
                agent_id=episode.agent_id,
                primary_space_id=episode.space_id,
                kind=kind,
                scope=scope,
                content=content,
                summary=episode.summary,
                merge_key=merge_key,
                created_from_episode_id=episode.id,
                importance_score=self._importance_score(episode.importance_hint),
                is_sensitive=is_sensitive,
                sensitivity_reason=str(sensitivity_reason) if sensitivity_reason else None,
            )
            self.audit.create(
                namespace_id=episode.namespace_id,
                agent_id=episode.agent_id,
                entity_type="memory_unit",
                entity_id=memory_unit.id,
                action="memory_unit_created",
                details_json={
                    "episode_id": episode.id,
                    "space_type": space_type,
                    "is_sensitive": is_sensitive,
                    "sensitivity_reason": sensitivity_reason,
                },
            )
            self.jobs.create(
                job_type="memory_decay",
                payload_json={"memory_unit_id": memory_unit.id, "space_type": space_type},
            )
            self._schedule_mem0_sync(memory_unit, episode, space_type)
            increment_metric("consolidation_created_total")
            self.session.flush()
            log_event(
                logger,
                "consolidation.created",
                episode_id=episode.id,
                namespace_id=episode.namespace_id,
                agent_id=episode.agent_id,
                memory_unit_id=memory_unit.id,
                kind=kind,
                scope=scope,
                merge_key=merge_key,
            )
            return "created", memory_unit.id

        if contradictory is not None:
            contradictory.status = "superseded"
            contradictory.updated_at = datetime.now(timezone.utc)
            memory_unit = self.memory_units.create(
                namespace_id=episode.namespace_id,
                agent_id=episode.agent_id,
                primary_space_id=episode.space_id,
                kind=kind,
                scope=scope,
                content=content,
                summary=episode.summary,
                merge_key=merge_key,
                created_from_episode_id=episode.id,
                supersedes_memory_id=contradictory.id,
                importance_score=self._importance_score(episode.importance_hint),
                is_sensitive=is_sensitive,
                sensitivity_reason=str(sensitivity_reason) if sensitivity_reason else None,
            )
            self.audit.create(
                namespace_id=episode.namespace_id,
                agent_id=episode.agent_id,
                entity_type="memory_unit",
                entity_id=memory_unit.id,
                action="memory_unit_superseded",
                details_json={
                    "episode_id": episode.id,
                    "space_type": space_type,
                    "supersedes_memory_id": contradictory.id,
                },
            )
            self.jobs.create(
                job_type="memory_decay",
                payload_json={"memory_unit_id": memory_unit.id, "space_type": space_type},
            )
            self._schedule_mem0_sync(memory_unit, episode, space_type)
            increment_metric("consolidation_created_total")
            self.session.flush()
            log_event(
                logger,
                "consolidation.superseded",
                episode_id=episode.id,
                namespace_id=episode.namespace_id,
                agent_id=episode.agent_id,
                memory_unit_id=memory_unit.id,
                supersedes_memory_id=contradictory.id,
                kind=kind,
                scope=scope,
                merge_key=merge_key,
            )
            return "superseded", memory_unit.id

        existing.summary = episode.summary
        existing.content = content
        existing.kind = kind
        existing.scope = scope
        existing.is_sensitive = is_sensitive
        existing.sensitivity_reason = str(sensitivity_reason) if sensitivity_reason else None
        existing.importance_score = max(existing.importance_score, self._importance_score(episode.importance_hint))
        existing.freshness_score = 1.0
        existing.updated_at = datetime.now(timezone.utc)
        self.audit.create(
            namespace_id=episode.namespace_id,
            agent_id=episode.agent_id,
            entity_type="memory_unit",
            entity_id=existing.id,
            action="memory_unit_merged",
            details_json={
                "episode_id": episode.id,
                "space_type": space_type,
                "source_version": self._serialize_version(self._event_version(event)) if event is not None else None,
            },
        )
        self.jobs.create(
            job_type="memory_decay",
            payload_json={"memory_unit_id": existing.id, "space_type": space_type},
        )
        self._schedule_mem0_sync(existing, episode, space_type)
        increment_metric("consolidation_merged_total")
        self.session.flush()
        log_event(
            logger,
            "consolidation.merged",
            episode_id=episode.id,
            namespace_id=episode.namespace_id,
            agent_id=episode.agent_id,
            memory_unit_id=existing.id,
            kind=kind,
            scope=scope,
            merge_key=merge_key,
        )
        return "merged", existing.id

    @staticmethod
    def infer_memory_attributes(*, space_type: str, event_type: str, content: str) -> tuple[str, str]:
        if event_type in {"architecture_decision", "decision"}:
            return "decision", "long-term"
        if space_type == "agent-core" or event_type in {"policy_update", "procedure", "rule"}:
            return "procedure", "long-term"
        if space_type in {"project-space", "shared-space"} and ConsolidationService.looks_like_decision(content):
            return "decision", "long-term"
        if space_type in {"project-space", "agent-core", "shared-space"} and ConsolidationService.looks_like_procedure(
            content
        ):
            return "procedure", "long-term"
        if space_type == "shared-space":
            return "shared_fact", "long-term"
        if space_type == "project-space":
            return "fact", "long-term"
        return "episodic_summary", "short-term"

    @classmethod
    def evaluate_promotion_decision(
        cls,
        *,
        event_origin: str,
        inferred_scope: str,
        content: str,
        kind: str,
        event_type: str,
        space_type: str,
        novelty_state: str = "new",
        rescue_history: dict[str, int] | None = None,
    ) -> PromotionDecision:
        rescue_history = rescue_history or {
            "demoted_count": 0,
            "positive_feedback_count": 0,
            "negative_feedback_count": 0,
            "net_feedback_score": 0,
        }
        low_trust_reason = cls.detect_low_trust_reason(content) if inferred_scope == "long-term" else None
        sensitive_reason = detect_sensitive_reason(content) if inferred_scope == "long-term" else None
        transient_reason = (
            cls.detect_transient_reason(
                content=content,
                kind=kind,
                event_type=event_type,
                space_type=space_type,
            )
            if inferred_scope == "long-term"
            else None
        )
        specificity_score = cls.compute_specificity_score(content)
        durability_score = cls.compute_durability_score(
            content=content,
            kind=kind,
            event_type=event_type,
            space_type=space_type,
            event_origin=event_origin,
        )
        low_value_reason = (
            cls.detect_low_value_reason(
                event_origin=event_origin,
                content=content,
                kind=kind,
                event_type=event_type,
                space_type=space_type,
            )
            if inferred_scope == "long-term"
            else None
        )
        weak_candidate_reason = (
            cls.detect_weak_candidate_reason(
                event_origin=event_origin,
                kind=kind,
                event_type=event_type,
                space_type=space_type,
                specificity_score=specificity_score,
                durability_score=durability_score,
                novelty_state=novelty_state,
            )
            if inferred_scope == "long-term"
            else None
        )
        signals = {
            "event_origin": event_origin,
            "inferred_scope": inferred_scope,
            "kind": kind,
            "event_type": event_type,
            "space_type": space_type,
            "novelty_state": novelty_state,
            "specificity_score": specificity_score,
            "durability_score": durability_score,
            "low_trust": low_trust_reason is not None,
            "sensitive": sensitive_reason is not None,
            "sensitivity_reason": sensitive_reason,
            "transient": transient_reason is not None,
            "low_value": low_value_reason is not None,
            "weak_candidate": weak_candidate_reason is not None,
            "origin_demoted": event_origin in SESSION_ONLY_ORIGINS,
            "rescue_demoted_count": rescue_history["demoted_count"],
            "rescue_positive_feedback_count": rescue_history["positive_feedback_count"],
            "rescue_negative_feedback_count": rescue_history["negative_feedback_count"],
            "rescue_net_feedback_score": rescue_history["net_feedback_score"],
        }

        if low_trust_reason is not None:
            return PromotionDecision(
                decision="reject",
                effective_scope="none",
                reason=low_trust_reason,
                signals=signals,
            )

        if sensitive_reason is not None:
            if sensitive_memory_policy() == "reject":
                return PromotionDecision(
                    decision="reject",
                    effective_scope="none",
                    reason=sensitive_reason,
                    signals=signals,
                )
            return PromotionDecision(
                decision="promote",
                effective_scope=inferred_scope,
                reason="sensitive_marked",
                signals=signals,
            )

        if inferred_scope != "long-term":
            return PromotionDecision(
                decision="promote",
                effective_scope=inferred_scope,
                reason="short_term_scope",
                signals=signals,
            )

        origin_reason = SESSION_ONLY_ORIGINS.get(event_origin)
        if origin_reason is not None:
            return PromotionDecision(
                decision="session_only",
                effective_scope="short-term",
                reason=origin_reason,
                signals=signals,
            )

        rescue_trigger = cls.detect_rescue_trigger(
            transient_reason=transient_reason,
            weak_candidate_reason=weak_candidate_reason,
            rescue_history=rescue_history,
        )
        if rescue_trigger is not None:
            signals["rescue_applied"] = True
            signals["rescue_trigger"] = rescue_trigger
            return PromotionDecision(
                decision="promote",
                effective_scope=inferred_scope,
                reason="rescue_loop_promoted",
                signals=signals,
            )
        rescue_block_reason = cls.detect_rescue_block_reason(
            transient_reason=transient_reason,
            weak_candidate_reason=weak_candidate_reason,
            rescue_history=rescue_history,
        )
        if rescue_block_reason is not None:
            signals["rescue_blocked"] = True
            signals["rescue_block_reason"] = rescue_block_reason

        if transient_reason is not None:
            return PromotionDecision(
                decision="session_only",
                effective_scope="short-term",
                reason=transient_reason,
                signals=signals,
            )

        if low_value_reason is not None:
            return PromotionDecision(
                decision="session_only",
                effective_scope="short-term",
                reason=low_value_reason,
                signals=signals,
            )

        if weak_candidate_reason is not None:
            return PromotionDecision(
                decision="session_only",
                effective_scope="short-term",
                reason=weak_candidate_reason,
                signals=signals,
            )

        return PromotionDecision(
            decision="promote",
            effective_scope=inferred_scope,
            reason=None,
            signals=signals,
        )

    @staticmethod
    def detect_rescue_trigger(
        *,
        transient_reason: str | None,
        weak_candidate_reason: str | None,
        rescue_history: dict[str, int],
    ) -> str | None:
        positive_feedback_count = rescue_history.get("positive_feedback_count", 0)
        demoted_count = rescue_history.get("demoted_count", 0)
        negative_feedback_count = rescue_history.get("negative_feedback_count", 0)
        net_feedback_score = rescue_history.get("net_feedback_score", 0)

        if (
            positive_feedback_count > 0
            and net_feedback_score > 0
            and positive_feedback_count > negative_feedback_count
            and (transient_reason is not None or weak_candidate_reason is not None)
        ):
            return "positive_feedback"
        if weak_candidate_reason is not None and demoted_count > 0 and negative_feedback_count == 0:
            return "repeated_session_only_candidate"
        return None

    @staticmethod
    def detect_rescue_block_reason(
        *,
        transient_reason: str | None,
        weak_candidate_reason: str | None,
        rescue_history: dict[str, int],
    ) -> str | None:
        if transient_reason is None and weak_candidate_reason is None:
            return None

        positive_feedback_count = rescue_history.get("positive_feedback_count", 0)
        negative_feedback_count = rescue_history.get("negative_feedback_count", 0)
        net_feedback_score = rescue_history.get("net_feedback_score", 0)

        if negative_feedback_count <= 0:
            return None
        if positive_feedback_count > negative_feedback_count and net_feedback_score > 0:
            return None
        return "negative_feedback_outweighs_rescue"

    @classmethod
    def detect_transient_reason(
        cls,
        *,
        content: str,
        kind: str,
        event_type: str,
        space_type: str,
    ) -> str | None:
        if space_type not in {"project-space", "shared-space"}:
            return None
        if kind in {"decision", "procedure"} or event_type in {"architecture_decision", "decision", "policy_update"}:
            return None

        normalized = cls._normalize_text(content)
        for reason, phrases in TRANSIENT_PATTERNS.items():
            if any(phrase in normalized for phrase in phrases):
                return reason
        return None

    @classmethod
    def detect_low_value_reason(
        cls,
        *,
        event_origin: str,
        content: str,
        kind: str,
        event_type: str,
        space_type: str,
    ) -> str | None:
        if event_origin not in {"agent_output", "tool_output", "operator_template"}:
            return None
        if kind in {"decision", "procedure"} or event_type in {"architecture_decision", "decision", "policy_update"}:
            return None
        if space_type not in {"project-space", "shared-space", "agent-core"}:
            return None

        normalized = cls._normalize_text(content)
        tokens = TOKEN_RE.findall(normalized)

        if (
            len(tokens) <= 6
            and normalized in ACKNOWLEDGEMENT_PATTERNS
        ):
            return "assistant_ack_not_durable"

        if any(phrase in normalized for phrase in OPERATIONAL_STATUS_PATTERNS):
            return "operational_status_not_durable"

        return None

    @classmethod
    def detect_weak_candidate_reason(
        cls,
        *,
        event_origin: str,
        kind: str,
        event_type: str,
        space_type: str,
        specificity_score: int,
        durability_score: int,
        novelty_state: str,
    ) -> str | None:
        if novelty_state != "new":
            return None
        if event_origin not in {"agent_output", "tool_output", "operator_template"}:
            return None
        if kind in {"decision", "procedure"} or event_type in {"architecture_decision", "decision", "policy_update"}:
            return None
        if space_type not in {"project-space", "shared-space"}:
            return None
        if specificity_score >= 4 or durability_score >= 2:
            return None
        return "insufficient_specificity_not_durable"

    @staticmethod
    def build_memory_content(summary: str) -> str:
        if ":" not in summary:
            return summary.strip()
        return summary.split(":", 1)[1].strip()

    @staticmethod
    def normalize_merge_key(content: str) -> str:
        normalized = ConsolidationService._normalize_text(content)
        prefixes = DECISION_PREFIXES + PROCEDURE_PREFIXES
        while True:
            updated = normalized
            for prefix in prefixes:
                if updated.startswith(prefix):
                    updated = updated[len(prefix) :]
                    break
            if updated == normalized:
                break
            normalized = updated
        normalized = WS_RE.sub(" ", normalized).strip()
        return normalized

    @staticmethod
    def _extract_event_type(summary: str) -> str:
        if ":" not in summary:
            return "conversation_turn"
        return summary.split(":", 1)[0].strip().lower()

    @staticmethod
    def _importance_score(importance_hint: str) -> float:
        return {"high": 0.95, "medium": 0.7, "normal": 0.5}.get(importance_hint, 0.5)

    def find_contradictory_memory(
        self,
        *,
        namespace_id: str,
        primary_space_id: str,
        kind: str,
        content: str,
    ):
        topic_key = self.topic_key(content)
        if not topic_key:
            return None
        candidate_is_negative = self.is_negative_statement(content)
        active_memories = self.memory_units.list_active_in_space(
            namespace_id=namespace_id,
            primary_space_id=primary_space_id,
            kind=kind,
        )
        for memory in active_memories:
            if self.topic_key(memory.content) != topic_key:
                continue
            if self.is_negative_statement(memory.content) == candidate_is_negative:
                continue
            return memory
        return None

    @staticmethod
    def looks_like_decision(content: str) -> bool:
        normalized = ConsolidationService._normalize_text(content)
        return normalized.startswith(
            (
                "we decided to ",
                "we chose to ",
                "decision ",
                "decided to ",
                "chose to ",
                "we will use ",
                "we will keep ",
                "use ",
                "keep ",
            )
        )

    @staticmethod
    def looks_like_procedure(content: str) -> bool:
        normalized = ConsolidationService._normalize_text(content)
        if normalized.startswith(PROCEDURE_PREFIXES):
            return True
        return " first " in f" {normalized} " and " then " in f" {normalized} "

    @staticmethod
    def detect_low_trust_reason(content: str) -> str | None:
        normalized = ConsolidationService._normalize_text(content)
        for reason, phrases in LOW_TRUST_PATTERNS.items():
            if any(phrase in normalized for phrase in phrases):
                return reason
        return None

    @staticmethod
    def is_negative_statement(content: str) -> bool:
        tokens = set(ConsolidationService._tokens(content))
        return any(token in tokens for token in NEGATION_TOKENS)

    @staticmethod
    def topic_key(content: str) -> str:
        tokens = [
            token
            for token in ConsolidationService._tokens(content)
            if token not in NEGATION_TOKENS and token not in FILLER_TOKENS
        ]
        return " ".join(tokens[:6])

    @classmethod
    def compute_specificity_score(cls, content: str) -> int:
        meaningful_tokens = [
            token
            for token in cls._tokens(content)
            if token not in FILLER_TOKENS
        ]
        return len(set(meaningful_tokens))

    @classmethod
    def compute_durability_score(
        cls,
        *,
        content: str,
        kind: str,
        event_type: str,
        space_type: str,
        event_origin: str,
    ) -> int:
        score = 0
        if kind in {"decision", "procedure"}:
            score += 2
        if event_type in {"architecture_decision", "decision", "policy_update", "procedure", "rule"}:
            score += 2
        if space_type in {"project-space", "shared-space"}:
            score += 1
        if event_origin in {"user_input", "external_import"}:
            score += 1
        if cls.compute_specificity_score(content) >= 6:
            score += 1
        return score

    @staticmethod
    def _novelty_state(*, existing, contradictory) -> str:
        if existing is not None:
            return "reinforcing_existing"
        if contradictory is not None:
            return "contradictory_existing"
        return "new"

    @staticmethod
    def _normalize_text(content: str) -> str:
        normalized = content.strip().lower()
        normalized = NON_WORD_RE.sub(" ", normalized)
        return WS_RE.sub(" ", normalized).strip()

    @staticmethod
    def _tokens(content: str) -> list[str]:
        return [match.group(0) for match in TOKEN_RE.finditer(ConsolidationService._normalize_text(content))]

    def _schedule_mem0_sync(self, memory_unit, episode: Episode, space_type: str) -> None:
        if not self.mem0_bridge.enabled:
            return
        self.jobs.create(
            job_type="mem0_sync",
            payload_json={
                "memory_unit_id": memory_unit.id,
                "episode_id": episode.id,
                "space_type": space_type,
            },
        )

    def sync_to_mem0(self, memory_unit, episode: Episode, space_type: str) -> None:
        increment_metric("mem0_sync_attempts_total")
        event = self.events.get_by_id(episode.start_event_id)
        event_payload = event.payload_json if event is not None and isinstance(event.payload_json, dict) else {}
        raw_messages = event_payload.get("messages") or []
        messages = [
            {"role": str(message["role"]), "content": str(message["content"])}
            for message in raw_messages
            if isinstance(message, dict) and message.get("role") and message.get("content")
        ]
        source_metadata = event_payload.get("metadata")
        metadata = dict(source_metadata) if isinstance(source_metadata, dict) else {}
        metadata.update(
            {
                "source_event_id": episode.start_event_id,
                "source_episode_id": episode.id,
                "source_timestamp": event.event_ts.isoformat() if event is not None and event.event_ts else None,
                "session_id": episode.session_id,
                "event_type": self._extract_event_type(episode.summary),
            }
        )
        self.mem0_bridge.sync_memory(
            memory_unit=memory_unit,
            namespace_id=episode.namespace_id,
            agent_id=episode.agent_id,
            space_type=space_type,
            messages=messages or None,
            metadata=metadata,
        )
        increment_metric("mem0_sync_success_total")

    def _memory_version(self, memory_unit) -> tuple[int, datetime, int, str] | None:
        versions: list[tuple[int, datetime, int, str]] = []
        source_episode = (
            self.session.get(Episode, memory_unit.created_from_episode_id)
            if memory_unit.created_from_episode_id
            else None
        )
        if source_episode is not None:
            source_event = self.events.get_by_id(source_episode.start_event_id)
            if source_event is not None:
                versions.append(self._event_version(source_event))

        latest_merge = self.audit.latest_for_entity_action(
            namespace_id=memory_unit.namespace_id,
            entity_type="memory_unit",
            entity_id=memory_unit.id,
            action="memory_unit_merged",
        )
        if latest_merge is not None:
            episode_id = (latest_merge.details_json or {}).get("episode_id")
            merged_episode = self.session.get(Episode, episode_id) if episode_id else None
            if merged_episode is not None:
                merged_event = self.events.get_by_id(merged_episode.start_event_id)
                if merged_event is not None:
                    versions.append(self._event_version(merged_event))

        latest_review = self.audit.latest_for_entity_action(
            namespace_id=memory_unit.namespace_id,
            entity_type="memory_unit",
            entity_id=memory_unit.id,
            action="memory_review_updated",
        )
        if latest_review is not None:
            versions.append(
                (
                    1,
                    self._as_utc(latest_review.created_at),
                    1,
                    latest_review.id,
                )
            )
        return max(versions) if versions else None

    @classmethod
    def _event_version(cls, event) -> tuple[int, datetime, int, str]:
        payload = event.payload_json if isinstance(event.payload_json, dict) else {}
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        is_explicit_correction = (
            event.event_type in EXPLICIT_CORRECTION_EVENT_TYPES
            or metadata.get("correction") is True
            or metadata.get("is_correction") is True
            or bool(metadata.get("supersedes_event_id"))
        )
        return (
            1 if is_explicit_correction else 0,
            cls._as_utc(event.event_ts),
            0,
            event.id,
        )

    @staticmethod
    def _as_utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @staticmethod
    def _serialize_version(version: tuple[int, datetime, int, str]) -> dict[str, str | int]:
        priority, occurred_at, source_rank, source_id = version
        return {
            "priority": priority,
            "occurred_at": occurred_at.isoformat(),
            "source_rank": source_rank,
            "source_id": source_id,
        }

    def delete_external_scope(self, *, namespace_id: str, agent_id: str | None) -> None:
        self.mem0_bridge.delete_all(
            namespace_id=namespace_id,
            agent_id=agent_id,
        )
