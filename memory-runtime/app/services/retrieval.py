from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.config import get_settings
from app.logging_utils import log_event
from app.repositories.audit_logs import AuditLogRepository
from app.repositories.episodes import EpisodeRepository
from app.repositories.namespaces import NamespaceRepository
from app.sensitivity import detect_sensitive_reason, format_sensitive_text, should_mask_sensitive_outputs
from app.schemas.recall import (
    MemoryBrief,
    RecallFeedbackRequest,
    RecallFeedbackResponse,
    RecallRequest,
    RecallResponse,
    RecallSelectionExplanation,
    RecallTrace,
)
from app.services.mem0_bridge import ExternalMemoryResult, build_mem0_bridge
from app.telemetry.metrics import (
    elapsed_milliseconds,
    increment_metric,
    monotonic_timer,
    record_recall_observation,
)


TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+")
STOPWORDS = {
    "the",
    "a",
    "an",
    "and",
    "or",
    "for",
    "to",
    "of",
    "what",
    "when",
    "where",
    "who",
    "why",
    "how",
    "which",
    "did",
    "does",
    "do",
    "is",
    "was",
    "were",
    "has",
    "have",
    "had",
    "would",
    "could",
    "already",
    "about",
    "any",
    "we",
    "keep",
    "how",
    "should",
}
SESSION_INTENT_TOKENS = {"current", "currently", "session", "active", "working"}
LONG_TERM_INTENT_TOKENS = {"durable", "project", "context", "architecture", "long", "term"}
INTEGRATION_INTENT_TOKENS = {"integration", "integrations", "adapter", "adapters", "surface", "surfaces"}
PRIMARY_RUNTIME_INTENT_TOKENS = {"primary", "runtime", "storage", "database", "stack"}
PROCEDURAL_INTENT_TOKENS = {
    "present",
    "update",
    "updates",
    "format",
    "style",
    "guideline",
    "guidelines",
    "procedure",
    "procedures",
    "policy",
}
INFRASTRUCTURE_TOKENS = {"worker", "postgres", "redis", "pgvector", "database", "stack", "deployment"}
INTEGRATION_TOKENS = {"openclaw", "bunkerai", "adapter", "adapters", "integration", "integrations"}
SCRATCH_TOKENS = {"scratch", "temporary", "experiment", "experiments", "deprecated"}
MAX_ITEMS_BY_SLOT = {
    "critical_facts": 1,
    "active_project_context": 2,
    "prior_decisions": 2,
    "standing_procedures": 2,
    "recent_session_carryover": 2,
}


logger = logging.getLogger(__name__)


@dataclass
class RetrievalCandidate:
    episode_id: str
    space_type: str
    event_type: str
    summary: str
    raw_text: str
    importance_hint: str
    created_at: datetime | str
    session_id: str | None
    usefulness_score: float = 0.0
    is_sensitive: bool = False
    sensitivity_reason: str | None = None
    search_tokens: frozenset[str] = frozenset()
    recency_score: float | None = None

    def __post_init__(self) -> None:
        if not self.search_tokens:
            self.search_tokens = frozenset(RetrievalService._normalize_tokens(f"{self.summary} {self.raw_text}"))
        if self.recency_score is None:
            self.recency_score = RetrievalService._recency_score(self.created_at)


class RetrievalService:
    def __init__(self, session: Session):
        self.session = session
        self.namespaces = NamespaceRepository(session)
        self.episodes = EpisodeRepository(session)
        self.audit = AuditLogRepository(session)
        self.mem0_bridge = build_mem0_bridge(get_settings())

    def recall(self, payload: RecallRequest) -> RecallResponse:
        started_at = monotonic_timer()
        phase_latencies_ms: dict[str, int] = {}
        namespace = self.namespaces.get_by_id(payload.namespace_id)
        if namespace is None:
            raise LookupError(f"Namespace '{payload.namespace_id}' not found")

        space_filters = self.resolve_space_filters(
            namespace_mode=namespace.mode,
            requested_space_filter=payload.space_filter,
        )
        log_event(
            logger,
            "retrieval.started",
            namespace_id=payload.namespace_id,
            agent_id=payload.agent_id,
            session_id=payload.session_id,
            space_filters=space_filters,
            context_budget_tokens=payload.context_budget_tokens,
            query=payload.query,
        )
        phase_started_at = monotonic_timer()
        query_tokens = self._normalize_tokens(payload.query)
        rows = self.episodes.list_for_recall(
            namespace_id=payload.namespace_id,
            agent_id=payload.agent_id,
            session_id=payload.session_id,
            space_types=space_filters,
            query_tokens=query_tokens,
        )
        phase_latencies_ms["candidate_fetch"] = elapsed_milliseconds(phase_started_at)

        phase_started_at = monotonic_timer()
        feedback_scores = self.audit.feedback_score_by_entity(
            namespace_id=payload.namespace_id,
            entity_type="episode",
            entity_ids=[episode.id for episode, _space_type in rows],
        )
        phase_latencies_ms["feedback_lookup"] = elapsed_milliseconds(phase_started_at)

        phase_started_at = monotonic_timer()
        candidates = [self._candidate_from_episode(episode, space_type, feedback_scores) for episode, space_type in rows]
        phase_latencies_ms["candidate_build"] = elapsed_milliseconds(phase_started_at)

        phase_started_at = monotonic_timer()
        external_candidates = self._external_candidates(
            query=payload.query,
            namespace_id=payload.namespace_id,
            agent_id=payload.agent_id,
        )
        candidates.extend(external_candidates)
        phase_latencies_ms["external_lookup"] = elapsed_milliseconds(phase_started_at)

        phase_started_at = monotonic_timer()
        ranked = self.rank_candidates(payload.query, candidates, payload.session_id)
        phase_latencies_ms["ranking"] = elapsed_milliseconds(phase_started_at)

        phase_started_at = monotonic_timer()
        selected = self.select_candidates_for_brief(
            payload.query,
            ranked,
            active_session_id=payload.session_id,
            context_budget_tokens=payload.context_budget_tokens,
        )
        phase_latencies_ms["selection"] = elapsed_milliseconds(phase_started_at)

        phase_started_at = monotonic_timer()
        brief_dict = self.build_memory_brief(selected)
        selected_space_types = self.collect_selected_space_types(selected)
        selected_episode_ids = self.collect_selected_episode_ids(selected)
        selection_explanations = self.build_selection_explanations(
            payload.query,
            selected,
            active_session_id=payload.session_id,
        )
        phase_latencies_ms["brief_build"] = elapsed_milliseconds(phase_started_at)

        selected_count = sum(len(items) for items in brief_dict.values())
        response = RecallResponse(
            brief=MemoryBrief(**brief_dict),
            trace=RecallTrace(
                candidate_count=len(candidates),
                selected_count=selected_count,
                selected_space_types=selected_space_types,
                selected_episode_ids=selected_episode_ids,
                selection_explanations=selection_explanations,
            ),
        )
        phase_started_at = monotonic_timer()
        audit_payload = self._recall_audit_payload(payload=payload, response=response)
        phase_latencies_ms["audit_payload_build"] = elapsed_milliseconds(phase_started_at)
        phase_started_at = monotonic_timer()
        self.audit.create(
            namespace_id=payload.namespace_id,
            agent_id=payload.agent_id,
            entity_type="agent" if payload.agent_id else "namespace",
            entity_id=payload.agent_id or payload.namespace_id,
            action="recall_executed",
            details_json=audit_payload,
        )
        phase_latencies_ms["audit_record"] = elapsed_milliseconds(phase_started_at)
        phase_started_at = monotonic_timer()
        self.session.commit()
        phase_latencies_ms["audit_commit"] = elapsed_milliseconds(phase_started_at)
        total_latency_ms = elapsed_milliseconds(started_at)
        increment_metric("recall_requests_total")
        increment_metric("recall_candidates_total", len(candidates))
        increment_metric("recall_selected_total", selected_count)
        record_recall_observation(
            latency_ms=total_latency_ms,
            candidate_count=len(candidates),
            selected_count=selected_count,
            external_candidate_count=len(external_candidates),
            brief_item_count=selected_count,
            phase_latencies_ms=phase_latencies_ms,
        )
        log_event(
            logger,
            "retrieval.completed",
            namespace_id=payload.namespace_id,
            agent_id=payload.agent_id,
            session_id=payload.session_id,
            candidate_count=len(candidates),
            external_candidate_count=len(external_candidates),
            selected_count=selected_count,
            selected_episode_ids=selected_episode_ids,
            selected_space_types=selected_space_types,
            slot_counts={slot: len(items) for slot, items in brief_dict.items()},
            phase_latencies_ms=phase_latencies_ms,
            latency_ms=total_latency_ms,
        )
        return response

    @classmethod
    def _candidate_from_episode(
        cls,
        episode,
        space_type: str,
        feedback_scores: dict[str, float],
    ) -> RetrievalCandidate:
        sensitivity_reason = detect_sensitive_reason(episode.raw_text)
        search_tokens = frozenset(cls._normalize_tokens(f"{episode.summary} {episode.raw_text}"))
        return RetrievalCandidate(
            episode_id=episode.id,
            space_type=space_type,
            event_type=cls._extract_event_type(episode.summary),
            summary=episode.summary,
            raw_text=episode.raw_text,
            importance_hint=episode.importance_hint,
            created_at=episode.created_at,
            session_id=episode.session_id,
            usefulness_score=feedback_scores.get(episode.id, 0.0),
            is_sensitive=sensitivity_reason is not None,
            sensitivity_reason=sensitivity_reason,
            search_tokens=search_tokens,
            recency_score=cls._recency_score(episode.created_at),
        )

    def record_feedback(self, payload: RecallFeedbackRequest) -> RecallFeedbackResponse:
        namespace = self.namespaces.get_by_id(payload.namespace_id)
        if namespace is None:
            raise LookupError(f"Namespace '{payload.namespace_id}' not found")

        action = "recall_feedback_positive" if payload.helpful else "recall_feedback_negative"
        for episode_id in payload.episode_ids:
            self.audit.create(
                namespace_id=payload.namespace_id,
                agent_id=payload.agent_id,
                entity_type="episode",
                entity_id=episode_id,
                action=action,
                details_json={"query": payload.query, "notes": payload.notes},
            )
        self.session.commit()
        increment_metric(
            "recall_feedback_positive_total" if payload.helpful else "recall_feedback_negative_total",
            len(payload.episode_ids),
        )
        log_event(
            logger,
            "retrieval.feedback_recorded",
            namespace_id=payload.namespace_id,
            agent_id=payload.agent_id,
            helpful=payload.helpful,
            recorded_count=len(payload.episode_ids),
            episode_ids=payload.episode_ids,
            query=payload.query,
        )
        return RecallFeedbackResponse(recorded_count=len(payload.episode_ids), helpful=payload.helpful)

    @staticmethod
    def resolve_space_filters(namespace_mode: str, requested_space_filter: list[str] | None) -> list[str]:
        if requested_space_filter:
            return requested_space_filter

        defaults = ["session-space", "project-space", "agent-core"]
        if namespace_mode == "shared":
            defaults.append("shared-space")
        return defaults

    @classmethod
    def rank_candidates(
        cls,
        query: str,
        candidates: list[RetrievalCandidate],
        active_session_id: str | None = None,
    ) -> list[RetrievalCandidate]:
        query_tokens = cls._normalize_tokens(query)
        return sorted(
            candidates,
            key=lambda candidate: cls._score_candidate(query_tokens, candidate, active_session_id),
            reverse=True,
        )

    @classmethod
    def select_candidates_for_brief(
        cls,
        query: str,
        ranked_candidates: list[RetrievalCandidate],
        *,
        active_session_id: str | None,
        context_budget_tokens: int,
    ) -> list[RetrievalCandidate]:
        if not ranked_candidates:
            return []

        max_items = max(3, min(8, context_budget_tokens // 250))
        query_tokens = cls._normalize_tokens(query)
        top_score, _recency = cls._score_candidate(query_tokens, ranked_candidates[0], active_session_id)
        min_score = max(1.25, top_score * 0.22)
        slot_counts = {slot: 0 for slot in MAX_ITEMS_BY_SLOT}
        selected: list[RetrievalCandidate] = []
        explicit_session_intent = bool(query_tokens & SESSION_INTENT_TOKENS)
        long_term_intent = bool(query_tokens & LONG_TERM_INTENT_TOKENS)
        integration_intent = bool(query_tokens & INTEGRATION_INTENT_TOKENS)
        primary_runtime_intent = bool(query_tokens & PRIMARY_RUNTIME_INTENT_TOKENS)

        for candidate in ranked_candidates:
            score, _recency = cls._score_candidate(query_tokens, candidate, active_session_id)
            slot = cls._slot_for_candidate(candidate)
            if (
                candidate.space_type == "session-space"
                and (long_term_intent or integration_intent or primary_runtime_intent)
                and not explicit_session_intent
            ):
                continue
            if slot_counts[slot] >= MAX_ITEMS_BY_SLOT[slot]:
                continue
            if score < min_score and not (active_session_id and candidate.session_id == active_session_id):
                continue
            selected.append(candidate)
            slot_counts[slot] += 1
            if len(selected) >= max_items:
                break

        if selected and len(selected) < max_items and not explicit_session_intent:
            selected_ids = {candidate.episode_id for candidate in selected}
            for candidate in ranked_candidates:
                if candidate.episode_id in selected_ids:
                    continue
                slot = cls._slot_for_candidate(candidate)
                if slot != "active_project_context" or slot_counts[slot] >= MAX_ITEMS_BY_SLOT[slot]:
                    continue
                score, _recency = cls._score_candidate(query_tokens, candidate, active_session_id)
                if score < 1.0:
                    continue
                if candidate.search_tokens & SCRATCH_TOKENS:
                    continue
                selected.append(candidate)
                slot_counts[slot] += 1
                break

        if selected:
            return selected
        return ranked_candidates[: min(2, len(ranked_candidates))]

    @classmethod
    def build_memory_brief(cls, ranked_candidates: list[RetrievalCandidate]) -> dict[str, list[str]]:
        brief = {
            "critical_facts": [],
            "active_project_context": [],
            "prior_decisions": [],
            "standing_procedures": [],
            "recent_session_carryover": [],
        }

        seen = {key: set() for key in brief}
        for candidate in ranked_candidates:
            item = cls._brief_item(candidate)
            slot = cls._slot_for_candidate(candidate)
            if item not in seen[slot]:
                brief[slot].append(item)
                seen[slot].add(item)
        return brief

    @staticmethod
    def collect_selected_space_types(ranked_candidates: list[RetrievalCandidate]) -> list[str]:
        selected_space_types: list[str] = []
        for candidate in ranked_candidates:
            if candidate.space_type not in selected_space_types:
                selected_space_types.append(candidate.space_type)
        return selected_space_types

    @staticmethod
    def collect_selected_episode_ids(ranked_candidates: list[RetrievalCandidate]) -> list[str]:
        selected_episode_ids: list[str] = []
        for candidate in ranked_candidates:
            if candidate.episode_id.startswith("mem0:"):
                continue
            if candidate.episode_id not in selected_episode_ids:
                selected_episode_ids.append(candidate.episode_id)
        return selected_episode_ids

    @classmethod
    def build_selection_explanations(
        cls,
        query: str,
        ranked_candidates: list[RetrievalCandidate],
        *,
        active_session_id: str | None,
    ) -> list[RecallSelectionExplanation]:
        query_tokens = cls._normalize_tokens(query)
        explanations: list[RecallSelectionExplanation] = []
        for candidate in ranked_candidates:
            components = cls._score_components(query_tokens, candidate, active_session_id)
            decisive_signal = cls._decisive_signal(components)
            slot = cls._slot_for_candidate(candidate)
            explanations.append(
                RecallSelectionExplanation(
                    episode_id=candidate.episode_id,
                    space_type=candidate.space_type,
                    slot=slot,
                    display_text=cls._brief_item(candidate),
                    decisive_signal=decisive_signal,
                    why=cls._explanation_text(slot=slot, decisive_signal=decisive_signal),
                    sensitive=candidate.is_sensitive,
                    sensitivity_reason=candidate.sensitivity_reason,
                    masked=candidate.is_sensitive and should_mask_sensitive_outputs(),
                )
            )
        return explanations

    @classmethod
    def _recall_audit_payload(
        cls,
        *,
        payload: RecallRequest,
        response: RecallResponse,
    ) -> dict[str, object]:
        return {
            "query": payload.query,
            "session_id": payload.session_id,
            "context_budget_tokens": payload.context_budget_tokens,
            "space_filter": payload.space_filter,
            "brief": response.brief.model_dump(),
            "trace": {
                "candidate_count": response.trace.candidate_count,
                "selected_count": response.trace.selected_count,
                "selected_space_types": response.trace.selected_space_types,
                "selected_episode_ids": response.trace.selected_episode_ids,
                "selection_explanations": cls._compact_selection_explanations(
                    response.trace.selection_explanations
                ),
            },
        }

    @staticmethod
    def _compact_selection_explanations(
        explanations: list[RecallSelectionExplanation],
    ) -> list[dict[str, object]]:
        compact: list[dict[str, object]] = []
        for explanation in explanations:
            item: dict[str, object] = {
                "episode_id": explanation.episode_id,
                "space_type": explanation.space_type,
                "slot": explanation.slot,
                "decisive_signal": explanation.decisive_signal,
                "masked": explanation.masked,
            }
            if explanation.sensitive:
                item["sensitive"] = True
            if explanation.sensitivity_reason:
                item["sensitivity_reason"] = explanation.sensitivity_reason
            compact.append(item)
        return compact

    @staticmethod
    def _brief_item(candidate: RetrievalCandidate) -> str:
        if not candidate.is_sensitive:
            return f"{candidate.space_type}: {candidate.summary}"
        return (
            f"{candidate.space_type}: "
            f"{format_sensitive_text(candidate.raw_text, is_sensitive=True, masked=should_mask_sensitive_outputs())}"
        )

    @staticmethod
    def _extract_event_type(summary: str) -> str:
        if ":" not in summary:
            return "conversation_turn"
        return summary.split(":", 1)[0].strip().lower()

    @staticmethod
    def _slot_for_candidate(candidate: RetrievalCandidate) -> str:
        if candidate.space_type == "session-space":
            return "recent_session_carryover"
        if candidate.event_type in {"architecture_decision", "decision"}:
            return "prior_decisions"
        if candidate.space_type == "agent-core" or candidate.event_type in {"policy_update", "procedure", "rule"}:
            return "standing_procedures"
        if candidate.space_type in {"project-space", "shared-space"}:
            return "active_project_context"
        return "critical_facts"

    @staticmethod
    def _normalize_tokens(text: str) -> set[str]:
        normalized: set[str] = set()
        for token in (match.group(0).lower() for match in TOKEN_RE.finditer(text)):
            if token in STOPWORDS or len(token) <= 1:
                continue
            normalized.add(token)
            stem = RetrievalService._light_stem(token)
            if stem != token:
                normalized.add(stem)
        return normalized

    @staticmethod
    def _light_stem(token: str) -> str:
        if len(token) > 5 and token.endswith("ing"):
            stem = token[:-3]
            if len(stem) > 3 and stem[-1] == stem[-2]:
                stem = stem[:-1]
            return stem
        if len(token) > 4 and token.endswith("ied"):
            return f"{token[:-3]}y"
        if len(token) > 4 and token.endswith("ies"):
            return f"{token[:-3]}y"
        if len(token) > 4 and token.endswith("ed"):
            return token[:-2]
        return token

    @classmethod
    def _token_overlap(cls, query_tokens: set[str], text_tokens: frozenset[str]) -> float:
        if not query_tokens:
            return 0.0
        if not text_tokens:
            return 0.0
        return len(query_tokens & text_tokens) / len(query_tokens)

    @staticmethod
    def _recency_score(value: datetime | str) -> float:
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                return 0.0
        else:
            parsed = value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        age_seconds = max((datetime.now(timezone.utc) - parsed).total_seconds(), 0)
        return 1.0 / (1.0 + age_seconds / 3600)

    @classmethod
    def _score_candidate(
        cls,
        query_tokens: set[str],
        candidate: RetrievalCandidate,
        active_session_id: str | None,
    ) -> tuple[float, float]:
        components = cls._score_components(query_tokens, candidate, active_session_id)
        total = sum(components.values())
        recency = components["recency"]
        return total, recency

    @classmethod
    def _score_components(
        cls,
        query_tokens: set[str],
        candidate: RetrievalCandidate,
        active_session_id: str | None,
    ) -> dict[str, float]:
        overlap = cls._token_overlap(query_tokens, candidate.search_tokens)
        importance = {"high": 2.0, "medium": 1.0, "normal": 0.0}.get(candidate.importance_hint, 0.0)
        recency = candidate.recency_score
        usefulness = candidate.usefulness_score * 3.0

        session_boost = 0.0
        long_term_intent = bool(query_tokens & LONG_TERM_INTENT_TOKENS)
        integration_intent = bool(query_tokens & INTEGRATION_INTENT_TOKENS)
        primary_runtime_intent = bool(query_tokens & PRIMARY_RUNTIME_INTENT_TOKENS)
        if active_session_id and candidate.session_id == active_session_id:
            session_boost += 1.0
            if query_tokens & SESSION_INTENT_TOKENS:
                session_boost += 2.0
            if (long_term_intent or integration_intent or primary_runtime_intent) and candidate.space_type == "session-space":
                session_boost -= 2.25
        elif query_tokens & SESSION_INTENT_TOKENS and candidate.space_type != "session-space":
            session_boost -= 0.75

        topical_penalty = 0.0
        if overlap == 0.0 and candidate.space_type == "session-space":
            topical_penalty -= 0.5
        if candidate.search_tokens & SCRATCH_TOKENS:
            topical_penalty -= 5.0

        procedural_boost = 0.0
        if query_tokens & PROCEDURAL_INTENT_TOKENS:
            if candidate.space_type == "agent-core" or candidate.event_type in {
                "policy_update",
                "procedure",
                "rule",
            }:
                procedural_boost += 2.5
            elif candidate.space_type in {"project-space", "shared-space"} and overlap == 0.0:
                procedural_boost -= 0.75

        architectural_boost = 0.0
        candidate_tokens = cls._normalize_tokens(f"{candidate.summary} {candidate.raw_text}")
        if long_term_intent and candidate.space_type in {"project-space", "shared-space"}:
            if candidate_tokens & INFRASTRUCTURE_TOKENS:
                architectural_boost += 2.0

        integration_boost = 0.0
        if integration_intent:
            if candidate.space_type in {"project-space", "shared-space"} and candidate_tokens & INTEGRATION_TOKENS:
                integration_boost += 4.0
            elif candidate.space_type in {"project-space", "shared-space"}:
                integration_boost -= 1.25
            elif candidate.space_type == "session-space":
                integration_boost -= 1.0

        storage_boost = 0.0
        if primary_runtime_intent and candidate.space_type in {"project-space", "shared-space"}:
            if candidate.search_tokens & INFRASTRUCTURE_TOKENS:
                storage_boost += 2.0
            if candidate.search_tokens & SCRATCH_TOKENS:
                storage_boost -= 5.0
            if {"not", "primary"} <= candidate.search_tokens:
                storage_boost -= 2.0

        return {
            "semantic_overlap": overlap * 10.0,
            "importance_hint": importance,
            "active_session": session_boost,
            "recency": recency,
            "feedback_signal": usefulness,
            "topical_penalty": topical_penalty,
            "procedural_policy": procedural_boost,
            "project_infrastructure": architectural_boost,
            "integration_context": integration_boost,
            "primary_runtime": storage_boost,
        }

    @staticmethod
    def _decisive_signal(components: dict[str, float]) -> str:
        preferred_signals = (
            "procedural_policy",
            "integration_context",
            "primary_runtime",
            "project_infrastructure",
            "active_session",
            "feedback_signal",
            "importance_hint",
            "semantic_overlap",
        )
        for signal in preferred_signals:
            if components.get(signal, 0.0) > 0.0:
                return signal
        if components.get("recency", 0.0) > 0.0:
            return "recency"
        return "fallback_selection"

    @staticmethod
    def _explanation_text(*, slot: str, decisive_signal: str) -> str:
        signal_text = {
            "semantic_overlap": "matched the query semantics strongly",
            "importance_hint": "carried a stronger importance hint",
            "active_session": "belonged to the active session context",
            "feedback_signal": "was reinforced by positive recall feedback",
            "procedural_policy": "matched a procedural or policy-style query",
            "project_infrastructure": "matched durable project infrastructure context",
            "integration_context": "matched an integration-focused query",
            "primary_runtime": "matched the primary runtime/storage intent",
            "recency": "was the freshest relevant context available",
            "fallback_selection": "survived the fallback brief selection",
        }.get(decisive_signal, "was selected by the recall ranking")
        return f"Placed in {slot} because it {signal_text}."

    def _external_candidates(
        self,
        *,
        query: str,
        namespace_id: str,
        agent_id: str | None,
    ) -> list[RetrievalCandidate]:
        results = self.external_memory_results(
            query=query,
            namespace_id=namespace_id,
            agent_id=agent_id,
            limit=25,
        )
        return [self._candidate_from_external_result(result) for result in results]

    def external_memory_results(
        self,
        *,
        query: str,
        namespace_id: str,
        agent_id: str | None,
        limit: int,
    ) -> list[ExternalMemoryResult]:
        try:
            increment_metric("mem0_search_requests_total")
            return self.mem0_bridge.search(
                query=query,
                namespace_id=namespace_id,
                agent_id=agent_id,
                limit=limit,
            )
        except Exception:  # noqa: BLE001
            return []

    @staticmethod
    def _candidate_from_external_result(result: ExternalMemoryResult) -> RetrievalCandidate:
        content = result.content.strip()
        summary = f"external_memory: {content}"
        search_tokens = frozenset(RetrievalService._normalize_tokens(f"{summary} {content}"))
        return RetrievalCandidate(
            episode_id=f"mem0:{result.external_id}",
            space_type=result.space_type,
            event_type="external_memory",
            summary=summary,
            raw_text=content,
            importance_hint="medium",
            created_at=datetime.now(timezone.utc),
            session_id=None,
            usefulness_score=result.score or 0.0,
            is_sensitive=False,
            sensitivity_reason=None,
            search_tokens=search_tokens,
            recency_score=1.0,
        )
