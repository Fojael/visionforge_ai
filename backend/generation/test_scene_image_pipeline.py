import os
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.core.exceptions import ValidationError

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.db.backends.base.base import BaseDatabaseWrapper
from django.urls import resolve
from rest_framework.test import APIRequestFactory, force_authenticate

from generation.models import GenerationJob
from generation.services import (
    SceneImageGenerationConflict,
    _ensure_scene_image_generation_allowed,
)
from generation.views import (
    SceneImageBatchGenerationView,
    SceneImageGenerationView,
    SceneGeneratedImageReviewView,
    _image_idempotency_key,
)
from projects.models import Scene


class SceneImagePipelineTests(unittest.TestCase):
    def setUp(self):
        self.database_guard = patch.object(
            BaseDatabaseWrapper,
            "ensure_connection",
            side_effect=AssertionError(
                "Scene image API tests must not connect to a database."
            ),
        )
        self.database_guard.start()
        self.addCleanup(self.database_guard.stop)
        self.factory = APIRequestFactory()
        self.user = SimpleNamespace(pk=uuid.uuid4(), is_authenticated=True)

    def test_image_jobs_require_approved_scenes_and_reject_active_duplicates(self):
        with patch.object(GenerationJob.objects, "filter") as active_query:
            with self.assertRaisesRegex(
                ValidationError,
                "Only approved scenes",
            ):
                _ensure_scene_image_generation_allowed(
                    SimpleNamespace(approval_status=Scene.ApprovalStatus.DRAFT)
                )
            active_query.assert_not_called()

            active_query.return_value.exists.return_value = True
            with self.assertRaises(SceneImageGenerationConflict):
                _ensure_scene_image_generation_allowed(
                    SimpleNamespace(
                        approval_status=Scene.ApprovalStatus.APPROVED,
                    )
                )

    def test_image_idempotency_key_is_stable_and_scene_scoped(self):
        first_scene = uuid.uuid4()
        second_scene = uuid.uuid4()

        first = _image_idempotency_key(self.user, "batch-001", first_scene)

        self.assertEqual(
            first,
            _image_idempotency_key(self.user, "batch-001", first_scene),
        )
        self.assertNotEqual(
            first,
            _image_idempotency_key(self.user, "batch-001", second_scene),
        )
        self.assertNotEqual(
            first,
            _image_idempotency_key(
                SimpleNamespace(pk=uuid.uuid4()),
                "batch-001",
                first_scene,
            ),
        )

    def test_single_scene_endpoint_checks_owner_before_submission(self):
        scene_query = Mock()
        scene_query.select_related.return_value.first.return_value = None
        request = self.factory.post(
            "/api/v1/projects/p/storyboards/b/scenes/s/image-jobs/",
            {"prompt_revision_id": str(uuid.uuid4())},
            format="json",
            HTTP_IDEMPOTENCY_KEY="scene-001",
        )
        force_authenticate(request, user=self.user)

        with (
            patch("generation.views.Scene.objects.filter", return_value=scene_query),
            patch("generation.views.submit_generation_job") as submit,
        ):
            response = SceneImageGenerationView.as_view()(
                request,
                project_id=uuid.uuid4(),
                storyboard_id=uuid.uuid4(),
                scene_id=uuid.uuid4(),
            )

        self.assertEqual(response.status_code, 404)
        submit.assert_not_called()

    def test_batch_queues_approved_scenes_in_story_order(self):
        project_id = uuid.uuid4()
        storyboard_id = uuid.uuid4()
        scenes = [
            SimpleNamespace(
                pk=uuid.uuid4(),
                position=0,
                approval_status=Scene.ApprovalStatus.APPROVED,
                storyboard=SimpleNamespace(project=SimpleNamespace(settings={})),
            ),
            SimpleNamespace(
                pk=uuid.uuid4(),
                position=1,
                approval_status=Scene.ApprovalStatus.DRAFT,
                storyboard=SimpleNamespace(project=SimpleNamespace(settings={})),
            ),
            SimpleNamespace(
                pk=uuid.uuid4(),
                position=2,
                approval_status=Scene.ApprovalStatus.APPROVED,
                storyboard=SimpleNamespace(project=SimpleNamespace(settings={})),
            ),
        ]
        storyboard_query = Mock()
        storyboard_query.select_related.return_value.first.return_value = (
            SimpleNamespace(pk=storyboard_id)
        )
        scene_query = Mock()
        scene_query.select_related.return_value.order_by.return_value = scenes
        request = self.factory.post(
            f"/api/v1/projects/{project_id}/storyboards/{storyboard_id}/image-jobs/batch/",
            {
                "prompt_revision_id": str(uuid.uuid4()),
            },
            format="json",
            HTTP_IDEMPOTENCY_KEY="batch-002",
        )
        force_authenticate(request, user=self.user)
        job_details = [
            SimpleNamespace(provider_model_id=uuid.uuid4()),
            SimpleNamespace(provider_model_id=uuid.uuid4()),
        ]

        with (
            patch(
                "generation.views.Storyboard.objects.filter",
                return_value=storyboard_query,
            ),
            patch(
                "generation.views.Scene.objects.filter",
                return_value=scene_query,
            ),
            patch(
                "generation.views.submit_generation_job",
                side_effect=[
                    (SimpleNamespace(pk=uuid.uuid4()), job_details[0], False),
                    (SimpleNamespace(pk=uuid.uuid4()), job_details[1], False),
                ],
            ) as submit,
            patch(
                "generation.views._generation_job_response",
                side_effect=[{"job": "first"}, {"job": "third"}],
            ),
        ):
            response = SceneImageBatchGenerationView.as_view()(
                request,
                project_id=project_id,
                storyboard_id=storyboard_id,
            )

        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            [call.kwargs["scene_id"] for call in submit.call_args_list],
            [scenes[0].pk, scenes[2].pk],
        )
        self.assertEqual(
            submit.call_args_list[1].kwargs["provider_model_id"],
            job_details[0].provider_model_id,
        )
        self.assertTrue(
            submit.call_args_list[1].kwargs["_availability_checked"]
        )
        self.assertEqual(
            [item["status"] for item in response.data["results"]],
            ["queued", "skipped", "queued"],
        )

    def test_scene_image_api_routes_are_registered(self):
        project_id = uuid.uuid4()
        storyboard_id = uuid.uuid4()
        scene_id = uuid.uuid4()

        match = resolve(
            f"/api/v1/projects/{project_id}/storyboards/{storyboard_id}/"
            f"scenes/{scene_id}/image-jobs/"
        )

        self.assertEqual(match.url_name, "storyboard-scene-image-generate")

        review_match = resolve(
            f"/api/v1/projects/{project_id}/storyboards/{storyboard_id}/"
            f"scenes/{scene_id}/images/{uuid.uuid4()}/review/"
        )
        self.assertEqual(
            review_match.url_name,
            "storyboard-scene-image-review",
        )

    def test_review_endpoint_passes_versioned_decision_to_service(self):
        project_id = uuid.uuid4()
        storyboard_id = uuid.uuid4()
        scene_id = uuid.uuid4()
        clip = SimpleNamespace(pk=uuid.uuid4())
        clip_query = Mock()
        clip_query.get.return_value = clip
        request = self.factory.patch(
            "/review/",
            {"expected_version": 7, "decision": "approve"},
            format="json",
        )
        force_authenticate(request, user=self.user)

        with (
            patch(
                "generation.views.review_scene_generated_image",
                return_value=clip,
            ) as review,
            patch(
                "generation.views.GeneratedClip.objects.select_related",
                return_value=clip_query,
            ),
            patch(
                "generation.views.GeneratedSceneImageSerializer",
                return_value=SimpleNamespace(data={"review_status": "approved"}),
            ),
        ):
            response = SceneGeneratedImageReviewView.as_view()(
                request,
                project_id=project_id,
                storyboard_id=storyboard_id,
                scene_id=scene_id,
                clip_id=clip.pk,
            )

        self.assertEqual(response.status_code, 200)
        review.assert_called_once_with(
            project_id,
            storyboard_id,
            scene_id,
            clip.pk,
            self.user,
            decision="approve",
            expected_version=7,
        )


if __name__ == "__main__":
    unittest.main()
