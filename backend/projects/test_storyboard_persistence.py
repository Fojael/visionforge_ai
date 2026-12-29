import os
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.backends.base.base import BaseDatabaseWrapper
from django.urls import resolve

from projects.serializers import (
    CharacterReferencePatchSerializer,
    ScenePatchSerializer,
    StoryboardPatchSerializer,
    StoryboardWriteSerializer,
)
from projects.services import (
    _bump_storyboard_version,
    _check_expected_version,
    _ordered_scenes,
    _request_fingerprint,
    _source_provenance_for_excerpt,
    _validate_source_reference,
    create_storyboard_from_story,
)
from projects.models import Storyboard, VideoProject


class StoryboardPersistenceUnitTests(unittest.TestCase):
    def setUp(self):
        self.database_guard = patch.object(
            BaseDatabaseWrapper,
            "ensure_connection",
            side_effect=AssertionError(
                "Storyboard unit tests must not connect to a database."
            ),
        )
        self.database_guard.start()
        self.addCleanup(self.database_guard.stop)

    def test_storyboard_serializer_validates_planning_input(self):
        serializer = StoryboardWriteSerializer(
            data={
                "story_text": "Mira crossed the bridge.",
                "scene_count": 1,
                "target_duration_seconds": 30,
                "source_reference": {"source_type": "pasted_text"},
            },
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["scene_count"], 1)

    def test_storyboard_serializer_requires_story_or_title(self):
        serializer = StoryboardWriteSerializer(data={"scene_count": 2})

        self.assertFalse(serializer.is_valid())
        self.assertIn("story_text", serializer.errors)

    def test_storyboard_patch_requires_expected_version(self):
        serializer = StoryboardPatchSerializer(data={"title": "Revised"})

        self.assertFalse(serializer.is_valid())
        self.assertIn("expected_version", serializer.errors)

    def test_storyboard_patch_accepts_valid_visual_bible_references(self):
        serializer = StoryboardPatchSerializer(
            data={
                "expected_version": 1,
                "visual_bible": {
                    "schema_version": 1,
                    "locations": [],
                    "objects": [
                        {
                            "id": "object-0123456789abcdef",
                            "name": "brass key",
                            "description": "",
                            "evidence": ["Mira held a brass key."],
                            "scene_numbers": [1],
                        }
                    ],
                    "style": None,
                },
            }
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_character_reference_patch_requires_version_and_valid_updates(self):
        serializer = CharacterReferencePatchSerializer(
            data={
                "expected_version": 2,
                "description": "A red scarf and a silver pendant.",
                "approval_status": "approved",
            }
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_character_reference_patch_rejects_empty_or_unknown_fields(self):
        empty = CharacterReferencePatchSerializer(data={"expected_version": 1})
        unknown = CharacterReferencePatchSerializer(
            data={
                "expected_version": 1,
                "character_id": "replace-me",
            }
        )

        self.assertFalse(empty.is_valid())
        self.assertFalse(unknown.is_valid())
        self.assertIn("character_id", unknown.errors)

    def test_scene_patch_accepts_ordered_narration_dialogue_edits(self):
        serializer = ScenePatchSerializer(
            data={
                "expected_version": 2,
                "narration_text": "Mira enters the room.",
                "dialogue_segments": [
                    {
                        "text": "Where did you go?",
                        "speaker_character_id": "character-mira",
                        "attribution_status": "explicit",
                    },
                    {
                        "text": "I went outside.",
                        "attribution_status": "unattributed",
                    },
                ],
            },
            partial=True,
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(len(serializer.validated_data["dialogue_segments"]), 2)
        self.assertEqual(
            serializer.validated_data["dialogue_segments"][0][
                "speaker_character_id"
            ],
            "character-mira",
        )

    def test_source_reference_rejects_filesystem_paths(self):
        with self.assertRaises(DjangoValidationError):
            _validate_source_reference(
                {"source_type": "uploaded", "local_path": "D:\\private\\story.txt"}
            )

    def test_scene_excerpt_maps_back_to_page_and_paragraph_provenance(self):
        story = "First paragraph.\n\nSecond paragraph."
        spans = [
            {
                "page_number": 2,
                "paragraph_index": 1,
                "source_position": 4,
                "text_start": 0,
                "text_end": 16,
            },
            {
                "page_number": 3,
                "paragraph_index": 1,
                "source_position": 12,
                "text_start": 18,
                "text_end": len(story),
            },
        ]

        first, next_position = _source_provenance_for_excerpt(
            story,
            "First paragraph.",
            spans,
        )
        second, _ = _source_provenance_for_excerpt(
            story,
            "Second paragraph.",
            spans,
            next_position,
        )

        self.assertEqual(first[0]["page_number"], 2)
        self.assertEqual(first[0]["source_position"], 4)
        self.assertEqual(second[0]["page_number"], 3)
        self.assertNotIn("text_start", first[0])

    def test_stale_storyboard_versions_are_rejected(self):
        with self.assertRaises(DjangoValidationError):
            _check_expected_version(
                SimpleNamespace(version=4),
                expected_version=3,
            )

    def test_version_bump_records_a_snapshot_after_increment(self):
        storyboard = SimpleNamespace(
            version=2,
            save=Mock(),
        )
        actor = SimpleNamespace(pk=uuid.uuid4())

        with patch("projects.services._record_storyboard_version") as record:
            _bump_storyboard_version(storyboard, actor)

        self.assertEqual(storyboard.version, 3)
        storyboard.save.assert_called_once_with(
            update_fields=["version", "updated_at"]
        )
        record.assert_called_once_with(storyboard, actor)

    def test_scene_order_requires_every_scene_once(self):
        first = SimpleNamespace(pk=uuid.uuid4(), position=0)
        second = SimpleNamespace(pk=uuid.uuid4(), position=1)

        self.assertEqual(
            _ordered_scenes([first, second], [second.pk, first.pk]),
            [second, first],
        )
        with self.assertRaises(DjangoValidationError):
            _ordered_scenes([first, second], [first.pk, first.pk])
        with self.assertRaises(DjangoValidationError):
            _ordered_scenes([first, second], [first.pk])

    def test_story_creation_reuses_matching_idempotency_key(self):
        owner = SimpleNamespace(pk=uuid.uuid4())
        project = SimpleNamespace(
            pk=uuid.uuid4(),
            owner_id=owner.pk,
            deleted_at=None,
        )
        key = "story-creation-once"
        fingerprint = _request_fingerprint(
            story_text="Mira crossed the bridge.",
            title="Crossing",
            scene_count=1,
            target_duration_seconds=None,
            source_reference={},
        )
        existing = SimpleNamespace(request_fingerprint=fingerprint)
        project_query = Mock()
        project_query.first.return_value = project
        storyboard_query = Mock()
        storyboard_query.first.return_value = existing

        with (
            patch.object(VideoProject.objects, "filter", return_value=project_query),
            patch.object(Storyboard.objects, "filter", return_value=storyboard_query),
            patch("projects.services.plan_story_to_scenes") as planner,
        ):
            result, created = create_storyboard_from_story(
                project.pk,
                owner,
                story_text="Mira crossed the bridge.",
                title="Crossing",
                scene_count=1,
                idempotency_key=key,
            )

        self.assertIs(result, existing)
        self.assertFalse(created)
        planner.assert_not_called()

    def test_idempotency_fingerprint_changes_with_story_content(self):
        first = _request_fingerprint(
            story_text="First story.",
            title="Title",
            scene_count=None,
            target_duration_seconds=None,
            source_reference={},
        )
        second = _request_fingerprint(
            story_text="Different story.",
            title="Title",
            scene_count=None,
            target_duration_seconds=None,
            source_reference={},
        )

        self.assertNotEqual(first, second)

    def test_idempotency_key_rejects_different_story_content(self):
        owner = SimpleNamespace(pk=uuid.uuid4())
        project = SimpleNamespace(
            pk=uuid.uuid4(),
            owner_id=owner.pk,
            deleted_at=None,
        )
        existing = SimpleNamespace(request_fingerprint="different-request")
        project_query = Mock()
        project_query.first.return_value = project
        storyboard_query = Mock()
        storyboard_query.first.return_value = existing

        with (
            patch.object(VideoProject.objects, "filter", return_value=project_query),
            patch.object(Storyboard.objects, "filter", return_value=storyboard_query),
        ):
            with self.assertRaises(DjangoValidationError):
                create_storyboard_from_story(
                    project.pk,
                    owner,
                    story_text="Mira crossed the bridge.",
                    title="Crossing",
                    idempotency_key="story-creation-once",
                )

    def test_nested_storyboard_routes_are_registered(self):
        storyboard_id = uuid.uuid4()
        scene_id = uuid.uuid4()

        detail = resolve(
            f"/api/v1/projects/{uuid.uuid4()}/storyboards/{storyboard_id}/"
        )
        scene_patch = resolve(
            f"/api/v1/projects/{uuid.uuid4()}/storyboards/"
            f"{storyboard_id}/scenes/{scene_id}/"
        )
        scene_order = resolve(
            f"/api/v1/projects/{uuid.uuid4()}/storyboards/"
            f"{storyboard_id}/scenes/order/"
        )

        self.assertEqual(detail.url_name, "project-storyboard-detail")
        self.assertEqual(
            scene_patch.url_name,
            "project-storyboard-scene-detail",
        )
        self.assertEqual(
            scene_order.url_name,
            "project-storyboard-scene-order",
        )


if __name__ == "__main__":
    unittest.main()
