"""Bounded, source-event-backed input for BunkerAI durable user turns."""

import hashlib
from dataclasses import dataclass

from app.services.merge_identity import normalize_merge_key


DISPLAY_CHARS = 120
# No more than the explicit file backend's 4,000-character allowance, and
# never a larger raw event than the compatibility provider's request limit.
MAX_USER_BYTES = 4_000
MAX_EVENT_BYTES = 1_048_576
DURABLE_SPACES = {"agent-core", "project-space", "shared-space"}


@dataclass(frozen=True)
class CompleteUserTurn:
    content: str | None = None
    reason: str | None = None


def compact_summary(event_type: str, content: str) -> str:
    preview = content[:DISPLAY_CHARS] + ("..." if len(content) > DISPLAY_CHARS else "")
    return f"{event_type.strip().lower()}: {preview}"


def requires_complete_user_turn(event, space_type: str) -> bool:
    return (
        event.source_system == "bunkerai"
        and event.event_type == "conversation_turn"
        and event.event_origin == "user_input"
        and space_type in DURABLE_SPACES
    )


def select_complete_user_turn(episode, event) -> CompleteUserTurn:
    if (
        event.id != episode.start_event_id
        or event.id != episode.end_event_id
        or not episode.space_id
        or any(
            getattr(event, key) != getattr(episode, key)
            for key in ("namespace_id", "agent_id", "space_id", "session_id")
        )
    ):
        return CompleteUserTurn(reason="source_event_mismatch")

    payload = event.payload_json
    if not isinstance(payload, dict):
        return CompleteUserTurn(reason="invalid_source_payload")
    metadata = payload.get("metadata")
    source_id = metadata.get("source_message_id") if isinstance(metadata, dict) else None
    if not isinstance(source_id, str) or not source_id.strip():
        return CompleteUserTurn(reason="missing_source_message_id")
    if "channel_id" in metadata and metadata["channel_id"] != event.session_id:
        return CompleteUserTurn(reason="source_event_mismatch")
    if "memory_scope" in metadata and metadata["memory_scope"] != "shared_user":
        return CompleteUserTurn(reason="source_scope_mismatch")
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return CompleteUserTurn(reason="invalid_source_messages")

    raw_parts = []
    user_messages = []
    raw_bytes = 0
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ("user", "assistant", "tool", "system"):
            return CompleteUserTurn(reason="invalid_source_messages")
        role = message["role"]
        content = message.get("content")
        if not isinstance(content, str) or not content:
            return CompleteUserTurn(reason="invalid_source_messages")
        if len(content) > MAX_EVENT_BYTES:
            return CompleteUserTurn(reason="source_event_over_budget")
        if content != " ".join(content.split()):
            return CompleteUserTurn(reason="invalid_source_messages")
        try:
            content_bytes = len(content.encode("utf-8"))
        except UnicodeEncodeError:
            return CompleteUserTurn(reason="invalid_source_messages")
        raw_bytes += len(role) + 2 + content_bytes + (1 if raw_parts else 0)
        if raw_bytes > MAX_EVENT_BYTES:
            return CompleteUserTurn(reason="source_event_over_budget")
        raw_parts.append(f"{role}: {content}")
        if role == "user":
            user_messages.append((content, content_bytes))

    # One bridge source_message_id cannot establish provenance for several
    # user messages. Never substitute assistant/tool text or a partial prefix.
    if len(user_messages) != 1:
        return CompleteUserTurn(reason="ambiguous_user_messages" if user_messages else "missing_user_message")
    content, content_bytes = user_messages[0]
    if content == "(empty user message)":
        return CompleteUserTurn(reason="missing_user_message")
    if content_bytes > MAX_USER_BYTES:
        return CompleteUserTurn(reason="user_content_over_budget")
    if (
        episode.raw_text != "\n".join(raw_parts)
        or episode.summary != compact_summary(event.event_type, messages[0]["content"])
    ):
        return CompleteUserTurn(reason="episode_changed_since_ingestion")
    return CompleteUserTurn(content=content)


def complete_turn_merge_key(content: str) -> str:
    if len(content) <= DISPLAY_CHARS:
        return normalize_merge_key(content)
    # A long turn's exact tail is part of its identity, not a plaintext log
    # key or a lossy normalized prefix. Keep short-turn keys compatible.
    return "bunker-turn-sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
