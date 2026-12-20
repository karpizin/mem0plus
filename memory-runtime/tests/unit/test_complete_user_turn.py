import unittest
from types import SimpleNamespace

from app.services.complete_user_turn import (
    DISPLAY_CHARS,
    MAX_EVENT_BYTES,
    compact_summary,
    complete_turn_merge_key,
    requires_complete_user_turn,
    select_complete_user_turn,
)
from app.services.merge_identity import normalize_merge_key


PREFIX = (
    "My workshop inventory and configuration are recorded for later reference. "
    "The durable record is intentionally specific and includes its final identifier. "
)
FIRST = PREFIX + "Inventory code TAIL_COBALT_731."
SECOND = PREFIX + "Inventory code TAIL_AMBER_842."


def turn(messages, *, user="owner", message_id="msg-long", origin="user_input"):
    context = {"namespace_id": f"ns-{user}", "agent_id": f"agent-{user}",
               "space_id": f"space-{user}", "session_id": "general"}
    event = SimpleNamespace(
        **context, id=f"event-{user}-{message_id}", source_system="bunkerai", event_type="conversation_turn",
        event_origin=origin, payload_json={"messages": messages,
                                           "metadata": {"source_message_id": message_id, "channel_id": "general"}},
    )
    episode = SimpleNamespace(
        **context, id=f"episode-{user}-{message_id}", start_event_id=event.id, end_event_id=event.id,
        summary=compact_summary(event.event_type, messages[0]["content"]),
        raw_text="\n".join(f"{message['role']}: {message['content']}" for message in messages),
        importance_hint="normal",
    )
    return episode, event


class CompleteUserTurnTests(unittest.TestCase):
    def test_selects_entire_user_message_not_first_assistant_or_tool(self):
        self.assertGreater(len(PREFIX), DISPLAY_CHARS)
        episode, event = turn([
            {"role": "assistant", "content": "ASSISTANT_ONLY_CANARY"},
            {"role": "tool", "content": "TOOL_ONLY_CANARY"},
            {"role": "user", "content": FIRST},
        ])
        selected = select_complete_user_turn(episode, event)
        self.assertEqual(selected.content, FIRST)
        self.assertIsNone(selected.reason)
        self.assertEqual(episode.summary, "conversation_turn: ASSISTANT_ONLY_CANARY")
        self.assertEqual(compact_summary(event.event_type, selected.content), f"conversation_turn: {FIRST[:120]}...")
        self.assertNotIn("TAIL_COBALT_731", compact_summary(event.event_type, selected.content))

    def test_identical_preview_distinct_long_tail_key_and_exact_repeat(self):
        self.assertEqual(compact_summary("conversation_turn", FIRST), compact_summary("conversation_turn", SECOND))
        self.assertNotEqual(complete_turn_merge_key(FIRST), complete_turn_merge_key(SECOND))
        self.assertNotEqual(complete_turn_merge_key(FIRST), complete_turn_merge_key(FIRST.rstrip(".")))
        self.assertEqual(complete_turn_merge_key(FIRST), complete_turn_merge_key(FIRST))
        self.assertLessEqual(len(complete_turn_merge_key(FIRST)), 255)
        short = "Мой любимый цвет бирюзовый."
        self.assertEqual(complete_turn_merge_key(short), normalize_merge_key(short))

    def test_incomplete_for_ambiguous_missing_or_unproven_user(self):
        for messages, message_id, reason in (
            ([{"role": "assistant", "content": "no user"}], "msg", "missing_user_message"),
            ([{"role": "user", "content": FIRST}, {"role": "user", "content": SECOND}], "msg", "ambiguous_user_messages"),
            ([{"role": "user", "content": FIRST}], "", "missing_source_message_id"),
            ([{"role": "user", "content": "(empty user message)"}], "msg", "missing_user_message"),
        ):
            with self.subTest(reason=reason):
                episode, event = turn(messages, message_id=message_id)
                selected = select_complete_user_turn(episode, event)
                self.assertIsNone(selected.content)
                self.assertEqual(selected.reason, reason)

    def test_never_uses_an_event_from_another_owner_or_changed_episode(self):
        messages = [{"role": "user", "content": FIRST}]
        episode, _ = turn(messages)
        _, peer = turn(messages, user="peer")
        self.assertEqual(select_complete_user_turn(episode, peer).reason, "source_event_mismatch")
        for field in ("namespace_id", "agent_id", "space_id", "session_id", "end_event_id"):
            with self.subTest(field=field):
                episode, event = turn(messages)
                setattr(episode, field, "different")
                self.assertEqual(select_complete_user_turn(episode, event).reason, "source_event_mismatch")
        for field in ("summary", "raw_text"):
            with self.subTest(field=field):
                episode, event = turn(messages)
                setattr(episode, field, "reviewed content")
                self.assertEqual(select_complete_user_turn(episode, event).reason, "episode_changed_since_ingestion")
        episode, event = turn(messages)
        event.payload_json["metadata"]["channel_id"] = "foreign-channel"
        self.assertEqual(select_complete_user_turn(episode, event).reason, "source_event_mismatch")
        episode, event = turn(messages)
        event.payload_json["metadata"]["memory_scope"] = "channel_local"
        self.assertEqual(select_complete_user_turn(episode, event).reason, "source_scope_mismatch")

    def test_complete_user_content_beyond_provisional_4000_byte_cap(self):
        for content in ("x" * 4000, "x" * 4001, "я" * 2000, "я" * 2000 + "x", "я💡" * 5000):
            with self.subTest(byte_count=len(content.encode("utf-8"))):
                episode, event = turn([{"role": "user", "content": content}])
                selected = select_complete_user_turn(episode, event)
                self.assertEqual(selected.content, content)
                self.assertIsNone(selected.reason)
                self.assertLessEqual(len(complete_turn_merge_key(content)), 255)

    def test_byte_budget_is_complete_or_incomplete_never_truncated(self):
        # The retained limit is the entire normalized raw event, including
        # role labels and separators, not a second limit on the user message.
        content = "я" * ((MAX_EVENT_BYTES - len("user: ")) // 2)
        episode, event = turn([{"role": "user", "content": content}])
        self.assertEqual(len(episode.raw_text.encode("utf-8")), MAX_EVENT_BYTES)
        self.assertEqual(select_complete_user_turn(episode, event).content, content)
        episode, event = turn([{"role": "user", "content": content + "x"}])
        selected = select_complete_user_turn(episode, event)
        self.assertIsNone(selected.content)
        self.assertEqual(selected.reason, "source_event_over_budget")

        user = "я💡" * 1000
        tool = "x" * (MAX_EVENT_BYTES - len(f"user: {user}\ntool: ".encode("utf-8")))
        episode, event = turn([{"role": "user", "content": user}, {"role": "tool", "content": tool}])
        self.assertEqual(len(episode.raw_text.encode("utf-8")), MAX_EVENT_BYTES)
        self.assertEqual(select_complete_user_turn(episode, event).content, user)
        episode, event = turn([{"role": "user", "content": user}, {"role": "tool", "content": tool + "x"}])
        selected = select_complete_user_turn(episode, event)
        self.assertIsNone(selected.content)
        self.assertEqual(selected.reason, "source_event_over_budget")
        episode, event = turn([{"role": "user", "content": FIRST}, {"role": "tool", "content": "x" * MAX_EVENT_BYTES}])
        selected = select_complete_user_turn(episode, event)
        self.assertIsNone(selected.content)
        self.assertEqual(selected.reason, "source_event_over_budget")

    def test_only_durable_bunkerai_user_input_turns_use_the_new_contract(self):
        _, event = turn([{"role": "user", "content": FIRST}])
        self.assertTrue(requires_complete_user_turn(event, "agent-core"))
        self.assertTrue(requires_complete_user_turn(event, "project-space"))
        self.assertTrue(requires_complete_user_turn(event, "shared-space"))
        self.assertFalse(requires_complete_user_turn(event, "session-space"))
        event.event_origin = "recalled_memory"
        self.assertFalse(requires_complete_user_turn(event, "agent-core"))
        event.event_origin = "user_input"
        event.source_system = "openclaw"
        self.assertFalse(requires_complete_user_turn(event, "agent-core"))


if __name__ == "__main__":
    unittest.main()
