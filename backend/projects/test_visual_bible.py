import unittest
from types import SimpleNamespace

from projects.visual_bible import (
    build_visual_bible,
    compose_scene_image_prompt,
    validate_visual_bible,
)


class VisualBibleTests(unittest.TestCase):
    def test_planner_locations_are_persistable_with_source_evidence(self):
        plan = SimpleNamespace(
            scenes=(
                SimpleNamespace(
                    location="North Harbor",
                    scene_number=1,
                    original_story_excerpt="Mira arrived at North Harbor.",
                ),
                SimpleNamespace(
                    location="North Harbor",
                    scene_number=2,
                    original_story_excerpt="She stayed in North Harbor.",
                ),
            ),
            character_references=(),
        )

        visual_bible = build_visual_bible(plan)

        self.assertEqual(len(visual_bible["locations"]), 1)
        location = visual_bible["locations"][0]
        self.assertEqual(location["scene_numbers"], [1, 2])
        self.assertEqual(location["approval_status"], "draft")
        self.assertEqual(len(location["evidence"]), 2)
        self.assertEqual(location["id"], build_visual_bible(plan)["locations"][0]["id"])

    def test_visual_bible_validates_curated_objects_and_style(self):
        visual_bible = {
            "schema_version": 1,
            "locations": [],
            "objects": [
                {
                    "id": "object-0123456789abcdef",
                    "name": "brass key",
                    "description": "Small brass key.",
                    "evidence": ["Mira held the brass key."],
                    "scene_numbers": [1],
                }
            ],
            "style": {
                "id": "style-fedcba9876543210",
                "name": "Ink wash",
                "description": "Muted ink-wash treatment.",
                "evidence": ["User selected this style."],
            },
        }

        validated = validate_visual_bible(visual_bible)

        self.assertEqual(validated["objects"][0]["approval_status"], "draft")
        self.assertEqual(validated["style"]["approval_status"], "draft")
        self.assertEqual(
            validate_visual_bible(validated),
            validated,
        )

    def test_scene_prompt_includes_only_approved_relevant_references(self):
        character = SimpleNamespace(
            name="Mira",
            description="Short silver hair.",
            approval_status="approved",
        )
        character_link = SimpleNamespace(
            character=character,
            presence_status="confirmed",
        )
        uncertain_link = SimpleNamespace(
            character=SimpleNamespace(
                name="Unknown",
                description="Uncertain person.",
                approval_status="approved",
            ),
            presence_status="uncertain",
        )
        bible = {
            "schema_version": 1,
            "locations": [
                {
                    "id": "location-0123456789abcdef",
                    "name": "North Harbor",
                    "description": "A foggy port.",
                    "evidence": [],
                    "scene_numbers": [2],
                    "approval_status": "approved",
                },
                {
                    "id": "location-fedcba9876543210",
                    "name": "Old Library",
                    "description": "Stone shelves.",
                    "evidence": [],
                    "scene_numbers": [1],
                    "approval_status": "approved",
                },
            ],
            "objects": [
                {
                    "id": "object-0123456789abcdef",
                    "name": "brass key",
                    "description": "Worn at the edges.",
                    "evidence": [],
                    "scene_numbers": [2],
                    "approval_status": "approved",
                },
                {
                    "id": "object-fedcba9876543210",
                    "name": "red book",
                    "description": "",
                    "evidence": [],
                    "scene_numbers": [2],
                    "approval_status": "draft",
                },
            ],
            "style": {
                "id": "style-fedcba9876543210",
                "name": "Ink wash",
                "description": "Muted tones.",
                "evidence": [],
                "approval_status": "approved",
            },
        }

        prompt = compose_scene_image_prompt(
            "Base prompt",
            scene_prompt="Scene direction",
            scene_number=2,
            character_references=[character_link, uncertain_link],
            visual_bible=bible,
        )

        self.assertIn("Mira: Short silver hair.", prompt)
        self.assertIn("North Harbor: A foggy port.", prompt)
        self.assertIn("brass key: Worn at the edges.", prompt)
        self.assertIn("Ink wash: Muted tones.", prompt)
        self.assertNotIn("Unknown", prompt)
        self.assertNotIn("Old Library", prompt)
        self.assertNotIn("red book", prompt)

    def test_visual_bible_rejects_unknown_approval_status(self):
        visual_bible = {
            "schema_version": 1,
            "locations": [],
            "objects": [
                {
                    "id": "object-0123456789abcdef",
                    "name": "brass key",
                    "description": "",
                    "evidence": [],
                    "scene_numbers": [1],
                    "approval_status": "auto_approved",
                }
            ],
            "style": None,
        }

        with self.assertRaises(ValueError):
            validate_visual_bible(visual_bible)

    def test_visual_bible_rejects_unknown_fields_and_invalid_scene_numbers(self):
        invalid = {
            "schema_version": 1,
            "locations": [],
            "objects": [
                {
                    "id": "object-0123456789abcdef",
                    "name": "key",
                    "description": "",
                    "evidence": [],
                    "scene_numbers": [0],
                }
            ],
            "style": None,
            "unexpected": True,
        }

        with self.assertRaises(ValueError):
            validate_visual_bible(invalid)


if __name__ == "__main__":
    unittest.main()
