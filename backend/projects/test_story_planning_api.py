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
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIRequestFactory, force_authenticate

from projects.models import VideoProject
from projects.story_document_formats import ComicPage
from projects.story_ingestion import ExtractedStory, StoryImportError
from projects.views import (
    ProjectScenePlanningView,
    ProjectStoryboardCharacterDetailView,
    ProjectStoryboardImportView,
)


class ProjectScenePlanningAPITests(unittest.TestCase):
    def setUp(self):
        self.database_guard = patch.object(
            BaseDatabaseWrapper,
            "ensure_connection",
            side_effect=AssertionError("Story-planning API test attempted a database connection."),
        )
        self.database_guard.start()
        self.addCleanup(self.database_guard.stop)
        self.factory = APIRequestFactory()
        self.user = SimpleNamespace(
            pk=uuid.uuid4(),
            is_authenticated=True,
        )
        self.project_query = Mock()
        self.project_query.first.return_value = SimpleNamespace(pk=uuid.uuid4())
        self.project_lookup = patch.object(
            VideoProject.objects,
            "filter",
            return_value=self.project_query,
        )
        self.project_filter = self.project_lookup.start()
        self.addCleanup(self.project_lookup.stop)

    def _post(self, payload):
        project_id = uuid.uuid4()
        request = self.factory.post(
            f"/api/v1/projects/{project_id}/scene-plan/",
            payload,
            format="json",
        )
        force_authenticate(request, user=self.user)
        return ProjectScenePlanningView.as_view()(request, project_id=project_id)

    def test_authenticated_owner_receives_structured_scene_plan(self):
        response = self._post(
            {
                "story_text": "Mira opened the door. She stepped into the garden.",
                "scene_count": 2,
                "target_duration_seconds": 30,
            }
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["scene_count"], 2)
        self.assertEqual(response.data["planning_method"], "deterministic")
        self.assertEqual(len(response.data["scenes"]), 2)
        mira_id = response.data["character_references"][0]["character_id"]
        self.assertEqual(response.data["scenes"][0]["character_ids"], [mira_id])
        self.assertEqual(
            response.data["scenes"][1]["continuity_character_ids"],
            [mira_id],
        )
        self.assertTrue(
            response.data["scenes"][1]["character_attribution_uncertain"]
        )
        self.assertEqual(
            "".join(
                scene["original_story_excerpt"]
                for scene in response.data["scenes"]
            ),
            "Mira opened the door. She stepped into the garden.",
        )
        self.assertEqual(
            self.project_filter.call_args.kwargs["owner"],
            self.user,
        )

    def test_project_scene_plan_route_is_registered(self):
        project_id = uuid.uuid4()

        match = resolve(f"/api/v1/projects/{project_id}/scene-plan/")

        self.assertEqual(match.url_name, "project-scene-plan")

    def test_unknown_request_fields_are_rejected(self):
        response = self._post(
            {
                "story_text": "A story.",
                "unexpected": True,
            }
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("unexpected", response.data)

    def test_infeasible_scene_count_returns_field_validation_error(self):
        response = self._post(
            {
                "story_text": "A short story.",
                "scene_count": 2,
            }
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("scene_count", response.data)

    def test_missing_owned_project_is_not_found(self):
        self.project_query.first.return_value = None

        response = self._post({"story_text": "A story."})

        self.assertEqual(response.status_code, 404)

    def test_storyboard_import_route_is_registered(self):
        project_id = uuid.uuid4()

        match = resolve(
            f"/api/v1/projects/{project_id}/storyboards/import/"
        )

        self.assertEqual(match.url_name, "project-storyboard-import")

    def test_storyboard_character_reference_route_is_registered(self):
        project_id = uuid.uuid4()
        storyboard_id = uuid.uuid4()

        match = resolve(
            f"/api/v1/projects/{project_id}/storyboards/"
            f"{storyboard_id}/characters/character-mira/"
        )

        self.assertEqual(match.url_name, "project-storyboard-character-detail")

    def test_character_reference_patch_uses_expected_storyboard_version(self):
        project_id = uuid.uuid4()
        storyboard_id = uuid.uuid4()
        storyboard = SimpleNamespace(pk=storyboard_id)
        storyboard_query = Mock()
        storyboard_query.first.return_value = storyboard
        request = self.factory.patch(
            f"/api/v1/projects/{project_id}/storyboards/{storyboard_id}/"
            "characters/character-mira/",
            {
                "expected_version": 3,
                "description": "A red scarf.",
                "approval_status": "approved",
            },
            format="json",
        )
        force_authenticate(request, user=self.user)
        character = SimpleNamespace()

        with (
            patch(
                "projects.views.Storyboard.objects.filter",
                return_value=storyboard_query,
            ),
            patch(
                "projects.views.update_character_reference",
                return_value=character,
            ) as update_reference,
            patch(
                "projects.views.CharacterReferenceSerializer",
                return_value=SimpleNamespace(data={"character_id": "character-mira"}),
            ),
        ):
            response = ProjectStoryboardCharacterDetailView.as_view()(
                request,
                project_id=project_id,
                storyboard_id=storyboard_id,
                character_id="character-mira",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["character_id"], "character-mira")
        self.assertEqual(
            update_reference.call_args.kwargs["expected_version"],
            3,
        )
        self.assertEqual(
            update_reference.call_args.kwargs["changes"],
            {
                "description": "A red scarf.",
                "approval_status": "approved",
            },
        )

    def test_import_passes_extracted_story_and_safe_reference_to_persistence(self):
        project_id = uuid.uuid4()
        request = self.factory.post(
            f"/api/v1/projects/{project_id}/storyboards/import/",
            {
                "file": SimpleUploadedFile("story.txt", b"raw story bytes"),
                "scene_count": "2",
                "target_duration_seconds": "30",
            },
            format="multipart",
            HTTP_IDEMPOTENCY_KEY="story-import-1",
        )
        force_authenticate(request, user=self.user)
        extracted = ExtractedStory(
            text="Mira found the letter.",
            title="Imported title",
            filename="story.txt",
            source_type="text",
            sha256="a" * 64,
        )
        source_asset = SimpleNamespace(pk=uuid.uuid4())

        with (
            patch("projects.views.extract_story", return_value=extracted),
            patch(
                "projects.views.create_quarantined_upload",
                return_value=source_asset,
            ),
            patch(
                "projects.views._publish_import_asset",
                return_value=source_asset,
            ),
            patch(
                "projects.views.create_storyboard_from_story",
                return_value=(SimpleNamespace(), True),
            ) as create_story,
            patch(
                "projects.views.StoryboardSerializer",
                return_value=SimpleNamespace(data={"id": "storyboard-id"}),
            ),
        ):
            response = ProjectStoryboardImportView.as_view()(
                request,
                project_id=project_id,
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data, {"id": "storyboard-id"})
        self.assertEqual(
            create_story.call_args.kwargs["story_text"],
            "Mira found the letter.",
        )
        self.assertEqual(
            create_story.call_args.kwargs["source_reference"],
            {
                "filename": "story.txt",
                "sha256": "a" * 64,
                "source_type": "text",
                "asset_id": str(source_asset.pk),
                "provenance": [],
                "page_assets": [],
            },
        )
        self.assertEqual(
            create_story.call_args.kwargs["idempotency_key"],
            "story-import-1",
        )

    def test_import_reports_unsupported_format_without_persisting(self):
        project_id = uuid.uuid4()
        request = self.factory.post(
            f"/api/v1/projects/{project_id}/storyboards/import/",
            {"file": SimpleUploadedFile("story.cbr", b"rar")},
            format="multipart",
            HTTP_IDEMPOTENCY_KEY="unsupported-import-1",
        )
        force_authenticate(request, user=self.user)

        with (
            patch(
                "projects.views.extract_story",
                side_effect=StoryImportError(
                    "unsupported_story_format",
                    "This file format is not supported.",
                ),
            ),
            patch("projects.views.create_storyboard_from_story") as create_story,
        ):
            response = ProjectStoryboardImportView.as_view()(
                request,
                project_id=project_id,
            )

        self.assertEqual(response.status_code, 415)
        self.assertEqual(response.data["code"], "unsupported_story_format")
        create_story.assert_not_called()

    def test_ocr_required_import_preserves_pages_without_creating_storyboard(self):
        project_id = uuid.uuid4()
        request = self.factory.post(
            f"/api/v1/projects/{project_id}/storyboards/import/",
            {"file": SimpleUploadedFile("comic.cbz", b"archive")},
            format="multipart",
            HTTP_IDEMPOTENCY_KEY="comic-import-1",
        )
        force_authenticate(request, user=self.user)
        source_asset = SimpleNamespace(pk=uuid.uuid4())
        page_asset = SimpleNamespace(pk=uuid.uuid4())
        extracted = ExtractedStory(
            text="",
            title="",
            filename="comic.cbz",
            source_type="cbz",
            sha256="b" * 64,
            provenance=(
                {
                    "page_number": 1,
                    "archive_entry": "1.png",
                    "source_format": "cbz",
                    "ocr_required": True,
                },
            ),
            pages=(
                ComicPage(
                    page_number=1,
                    archive_entry="1.png",
                    filename="1.png",
                    mime_type="image/png",
                    data=b"image",
                ),
            ),
            requires_ocr=True,
            warnings=("ocr_required",),
        )

        with (
            patch("projects.views.extract_story", return_value=extracted),
            patch(
                "projects.views.create_quarantined_upload",
                side_effect=[source_asset, page_asset],
            ),
            patch(
                "projects.views._publish_import_asset",
                side_effect=[source_asset, page_asset],
            ),
            patch("projects.views.create_storyboard_from_story") as create_story,
        ):
            response = ProjectStoryboardImportView.as_view()(
                request,
                project_id=project_id,
            )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.data["code"], "ocr_required")
        self.assertEqual(response.data["source_asset_id"], str(source_asset.pk))
        self.assertEqual(response.data["page_assets"][0]["asset_id"], str(page_asset.pk))
        create_story.assert_not_called()

    def test_source_persistence_failure_does_not_create_storyboard(self):
        project_id = uuid.uuid4()
        request = self.factory.post(
            f"/api/v1/projects/{project_id}/storyboards/import/",
            {"file": SimpleUploadedFile("story.txt", b"story")},
            format="multipart",
            HTTP_IDEMPOTENCY_KEY="failed-import-1",
        )
        force_authenticate(request, user=self.user)
        extracted = ExtractedStory(
            text="A complete story.",
            title="",
            filename="story.txt",
            source_type="text",
            sha256="c" * 64,
        )

        with (
            patch("projects.views.extract_story", return_value=extracted),
            patch(
                "projects.views.create_quarantined_upload",
                side_effect=DjangoValidationError("storage unavailable"),
            ),
            patch("projects.views.create_storyboard_from_story") as create_story,
        ):
            response = ProjectStoryboardImportView.as_view()(
                request,
                project_id=project_id,
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.data["code"],
            "source_asset_persistence_failed",
        )
        create_story.assert_not_called()


if __name__ == "__main__":
    unittest.main()
