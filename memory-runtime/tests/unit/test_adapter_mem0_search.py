from __future__ import annotations

import unittest
from datetime import datetime, timezone


class AdapterMem0SearchTests(unittest.TestCase):
    def test_long_term_search_keeps_raw_evidence_with_mem0_fact(self) -> None:
        from app.schemas.adapters import AdapterMemorySearchRequest
        from app.services.adapters import AdapterService, _AdapterMemoryCandidate
        from app.services.mem0_bridge import ExternalMemoryResult

        source_message_id = "turn-42"
        local_candidate = _AdapterMemoryCandidate(
            id="local-1",
            resource_kind="memory_unit",
            space_type="agent-core",
            memory="Please summarize the finalized launch plan.",
            summary="conversation_turn: Please summarize the finalized launch plan.",
            score=None,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            metadata={"source_message_id": source_message_id},
        )

        class FakeRetrieval:
            @staticmethod
            def external_memory_results(**_kwargs):
                return [
                    ExternalMemoryResult(
                        external_id="fact-1",
                        content="The launch code name is Cedar Lantern and delivery is 2031-04-17.",
                        space_type="agent-core",
                        metadata={"source_message_id": source_message_id},
                        score=0.95,
                    )
                ]

        service = AdapterService.__new__(AdapterService)
        service.retrieval = FakeRetrieval()
        service._validate_adapter_context = lambda **_kwargs: None
        service._long_term_candidates = lambda *_args: [local_candidate]

        response = service.search_memories(
            "bunkerai",
            AdapterMemorySearchRequest(
                namespace_id="namespace-1",
                agent_id="agent-1",
                query="What is the launch code name and delivery date?",
                limit=5,
            ),
        )

        self.assertEqual(len(response.results), 2)
        self.assertEqual(response.results[0].id, "mem0:fact-1")
        self.assertEqual(response.results[0].resource_kind, "external_memory")
        self.assertIn("Cedar Lantern", response.results[0].memory)
        self.assertEqual(response.results[0].metadata["source_message_id"], source_message_id)
        self.assertEqual(response.results[0].metadata["external_provider"], "mem0")
        self.assertEqual(response.results[1].id, "local-1")

    def test_long_term_search_reserves_capacity_for_raw_local_evidence(self) -> None:
        from app.schemas.adapters import AdapterMemorySearchRequest
        from app.services.adapters import AdapterService, _AdapterMemoryCandidate
        from app.services.mem0_bridge import ExternalMemoryResult

        now = datetime.now(timezone.utc)
        local_candidates = [
            _AdapterMemoryCandidate(
                id=f"local-{index}",
                resource_kind="memory_unit",
                space_type="agent-core",
                memory=f"Raw source evidence {index}",
                summary=f"conversation_turn: Raw source evidence {index}",
                score=None,
                created_at=now,
                updated_at=now,
                metadata={"source_message_id": f"turn-{index}"},
            )
            for index in range(4)
        ]

        class FakeRetrieval:
            @staticmethod
            def external_memory_results(**_kwargs):
                return [
                    ExternalMemoryResult(
                        external_id=f"fact-{index}",
                        content=f"Highly ranked extracted evidence {index}",
                        space_type="agent-core",
                        metadata={},
                        score=100 - index,
                    )
                    for index in range(20)
                ]

        service = AdapterService.__new__(AdapterService)
        service.retrieval = FakeRetrieval()
        service._validate_adapter_context = lambda **_kwargs: None
        service._long_term_candidates = lambda *_args: local_candidates

        response = service.search_memories(
            "bunkerai",
            AdapterMemorySearchRequest(
                namespace_id="namespace-1",
                agent_id="agent-1",
                query="source evidence",
                limit=6,
            ),
        )

        local_results = [result for result in response.results if result.resource_kind == "memory_unit"]
        external_results = [result for result in response.results if result.resource_kind == "external_memory"]
        self.assertEqual(len(local_results), 3)
        self.assertEqual(len(external_results), 3)


if __name__ == "__main__":
    unittest.main()
