"""Consolidation identity, separate from the existing promotion-policy tokens."""

import hashlib
import re
import unicodedata


WS_RE = re.compile(r"\s+")
LEGACY_NON_WORD_RE = re.compile(r"[^a-z0-9\s]+")
NON_WORD_RE = re.compile(r"[\W_]+")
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


def normalize_merge_key(content: str, *, legacy: bool = False) -> str:
    if not legacy:
        content = unicodedata.normalize("NFC", content)
    pattern = LEGACY_NON_WORD_RE if legacy else NON_WORD_RE
    normalized = WS_RE.sub(" ", pattern.sub(" ", content.strip().lower())).strip()
    prefixes = DECISION_PREFIXES + PROCEDURE_PREFIXES
    while True:
        for prefix in prefixes:
            if normalized.startswith(prefix):
                normalized = normalized[len(prefix) :]
                break
        else:
            normalized = WS_RE.sub(" ", normalized).strip()
            # Keep the existing ASCII key format where possible. New keys
            # must fit VARCHAR(255) and not add plaintext multilingual content
            # to the merge-key audit/log fields.
            if not legacy and (not normalized.isascii() or len(normalized) > 255):
                return "sha256:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()
            return normalized


def matching_merge_candidate(candidates, merge_key: str):
    # Old ASCII-only keys can collide even with new ASCII keys. Never trust
    # the persisted lookup key alone; check the candidate's actual content.
    return next((candidate for candidate in candidates if normalize_merge_key(candidate.content) == merge_key), None)
