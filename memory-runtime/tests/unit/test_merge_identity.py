import unittest
from types import SimpleNamespace

from app.services.merge_identity import matching_merge_candidate, normalize_merge_key


FIRST = "Мой любимый цвет бирюзовый."
SECOND = "Мой любимый напиток чай."


class MergeIdentityTests(unittest.TestCase):
    def test_distinct_cyrillic_facts_do_not_share_a_key(self) -> None:
        self.assertEqual(
            normalize_merge_key(FIRST), "sha256:cb73074b894fc3aae171c4e5141894df7a7c16d57640386fc534b202e5c82b0b"
        )
        self.assertEqual(
            normalize_merge_key(SECOND), "sha256:e2fcd76f7053cf0533b53a0b7693d3f379e4cb17e19db9b8e0c1651ed463902f"
        )
        self.assertEqual(normalize_merge_key(FIRST, legacy=True), "")
        self.assertEqual(normalize_merge_key(SECOND, legacy=True), "")

    def test_original_ascii_canonicalization_is_preserved(self) -> None:
        left = "We decided to keep the memory runtime Python-first for v1."
        right = "Keep the memory runtime Python-first for v1."
        self.assertEqual(normalize_merge_key(left), normalize_merge_key(right))
        self.assertEqual(normalize_merge_key(left), normalize_merge_key(left, legacy=True))

    def test_legacy_collision_only_matches_actual_content(self) -> None:
        first = SimpleNamespace(content=FIRST, merge_key="")
        second = SimpleNamespace(content=SECOND, merge_key="")
        self.assertIsNone(matching_merge_candidate([first], normalize_merge_key(SECOND)))
        self.assertIs(matching_merge_candidate([first, second], normalize_merge_key(SECOND)), second)
        self.assertIs(matching_merge_candidate([first, second], normalize_merge_key(FIRST.upper())), first)

    def test_legacy_mixed_script_key_cannot_overwrite_ascii_fact(self) -> None:
        mixed = SimpleNamespace(content="Project Atlas утверждён.", merge_key="project atlas")
        self.assertEqual(normalize_merge_key(mixed.content, legacy=True), normalize_merge_key("Project Atlas."))
        self.assertIsNone(matching_merge_candidate([mixed], normalize_merge_key("Project Atlas.")))

    def test_unicode_canonical_equivalence_and_whitespace(self) -> None:
        self.assertEqual(normalize_merge_key("ЧАЙ"), normalize_merge_key("  чаи\u0306. "))

    def test_long_review_content_has_bounded_distinct_keys(self) -> None:
        long_text = "а" * 300
        first = normalize_merge_key(long_text + "б")
        second = normalize_merge_key(long_text + "в")
        self.assertLessEqual(len(first), 255)
        self.assertLessEqual(len(second), 255)
        self.assertNotEqual(first, second)
        self.assertLessEqual(len(normalize_merge_key("a" * 300)), 255)


if __name__ == "__main__":
    unittest.main()
