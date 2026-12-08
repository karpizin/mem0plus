from __future__ import annotations

import unittest
from types import SimpleNamespace

import httpx


class Mem0BridgeTests(unittest.TestCase):
    def test_http_mem0_bridge_builds_search_request_and_maps_results(self) -> None:
        from app.services.mem0_bridge import HttpMem0Bridge

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), "http://mem0.test/search")
            payload = __import__("json").loads(request.content.decode("utf-8"))
            self.assertEqual(payload["query"], "what stack do we use")
            self.assertEqual(payload["agent_id"], "agent-123")
            self.assertEqual(payload["top_k"], 3)
            self.assertNotIn("limit", payload)
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "mem0-1",
                            "memory": "Use Postgres and Redis for the durable stack.",
                            "score": 0.91,
                            "metadata": {"space_type": "project-space"},
                        }
                    ]
                },
            )

        bridge = HttpMem0Bridge(
            base_url="http://mem0.test",
            timeout_seconds=5.0,
            transport=httpx.MockTransport(handler),
        )

        results = bridge.search(
            query="what stack do we use",
            namespace_id="namespace-1",
            agent_id="agent-123",
            limit=3,
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].external_id, "mem0-1")
        self.assertEqual(results[0].space_type, "project-space")
        self.assertEqual(results[0].score, 0.91)
        self.assertIn("Postgres and Redis", results[0].content)

    def test_http_mem0_bridge_sends_full_turn_for_fact_extraction(self) -> None:
        from app.services.mem0_bridge import HttpMem0Bridge

        long_assistant_fact = "The launch code name is Cedar Lantern and the delivery date is 2031-04-17."

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), "http://mem0.test/memories")
            payload = __import__("json").loads(request.content.decode("utf-8"))
            self.assertTrue(payload["infer"])
            self.assertEqual(
                payload["messages"],
                [
                    {"role": "user", "content": "Please summarize the finalized launch plan."},
                    {"role": "assistant", "content": long_assistant_fact},
                ],
            )
            self.assertEqual(payload["metadata"]["source_message_id"], "message-42")
            self.assertEqual(payload["metadata"]["memory_unit_id"], "memory-7")
            return httpx.Response(200, json={"results": []})

        bridge = HttpMem0Bridge(
            base_url="http://mem0.test",
            timeout_seconds=5.0,
            transport=httpx.MockTransport(handler),
        )
        bridge.sync_memory(
            memory_unit=SimpleNamespace(id="memory-7", content="truncated fallback"),
            namespace_id="namespace-1",
            agent_id="agent-123",
            space_type="agent-core",
            messages=[
                {"role": "user", "content": "Please summarize the finalized launch plan."},
                {"role": "assistant", "content": long_assistant_fact},
            ],
            metadata={"source_message_id": "message-42"},
        )

    def test_http_mem0_bridge_deletes_only_the_requested_scope(self) -> None:
        from app.services.mem0_bridge import HttpMem0Bridge

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "DELETE")
            self.assertEqual(str(request.url), "http://mem0.test/memories?agent_id=agent-123")
            return httpx.Response(200, json={"message": "All relevant memories deleted"})

        bridge = HttpMem0Bridge(
            base_url="http://mem0.test",
            timeout_seconds=5.0,
            transport=httpx.MockTransport(handler),
        )
        bridge.delete_all(namespace_id="namespace-1", agent_id="agent-123")

    def test_null_mem0_bridge_returns_no_results(self) -> None:
        from app.services.mem0_bridge import NullMem0Bridge

        bridge = NullMem0Bridge()

        self.assertEqual(
            bridge.search(query="anything", namespace_id="namespace-1", agent_id="agent-1", limit=5),
            [],
        )
