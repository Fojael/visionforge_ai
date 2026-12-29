from io import StringIO
import os
import struct
import unittest
import uuid
import zlib
from contextlib import ExitStack, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.db.backends.base.base import BaseDatabaseWrapper

from assets.models import GeneratedClip, MediaAsset
from generation import services
from generation.management.commands.run_generation_worker import (
    Command as GenerationWorkerCommand,
)
from generation.models import GenerationJob, PipelineJob
from generation.serializers import GenerationJobStatusSerializer
from inference.adapters import (
    InferenceResult,
    LocalFFmpegPreviewAdapter,
    StableDiffusionCppImageAdapter,
    get_local_adapter,
)


def _chunk(kind, data):
    checksum = zlib.crc32(kind + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)


def _valid_png(width=256, height=256):
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + b"\x00" * width * 3
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(row * height))
        + _chunk(b"IEND", b"")
    )


class LocalImageWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.database_guard = patch.object(
            BaseDatabaseWrapper,
            "ensure_connection",
            side_effect=AssertionError("Workflow unit test attempted a database connection."),
        )
        self.database_guard.start()
        self.addCleanup(self.database_guard.stop)

        self.events = []
        self.persistence_attempts = 0
        self.actor = SimpleNamespace(pk=uuid.uuid4())
        self.project = SimpleNamespace(pk=uuid.uuid4(), owner=self.actor)
        self.job = SimpleNamespace(
            pk=uuid.uuid4(),
            project_id=self.project.pk,
            project=self.project,
            requested_by=self.actor,
            job_type=PipelineJob.Type.GENERATION,
            status=PipelineJob.Status.RUNNING,
            error_code="",
            progress=20,
        )
        self.deployment = SimpleNamespace(
            provider=SimpleNamespace(adapter_key="local_stable_diffusion_cpp"),
            model_version=SimpleNamespace(minimum_vram_mb=None),
        )
        self.details = SimpleNamespace(
            pk=uuid.uuid4(),
            mode=GenerationJob.Mode.IMAGE_GENERATION,
            provider_model=self.deployment,
            prompt_revision=SimpleNamespace(
                positive_text="A quiet forest",
                negative_text="",
                parameters={},
            ),
            settings_snapshot={},
            scene_id=None,
            scene=None,
            clips=SimpleNamespace(count=Mock(return_value=0)),
        )
        self.asset = SimpleNamespace(
            pk=uuid.uuid4(),
            project_id=self.project.pk,
            status=MediaAsset.Status.PUBLISHED,
            kind=MediaAsset.Kind.IMAGE,
            metadata={"streams": [{"width": 256, "height": 256}]},
        )
        self.image_result = InferenceResult(
            file_bytes=_valid_png(),
            filename="generated.png",
            kind="image",
            content_type="image/png",
            width=256,
            height=256,
        )

    def test_image_job_prompt_snapshot_uses_only_approved_visual_references(self):
        character = SimpleNamespace(
            name="Mira",
            description="Silver pendant.",
            approval_status="approved",
        )
        scene = SimpleNamespace(
            image_prompt="A quiet harbor.",
            position=0,
            scene_description="Boats sit under the fog.",
            original_excerpt="Mira arrives at the North Harbor.",
            settings={},
            continuity=None,
            character_links=SimpleNamespace(
                all=Mock(
                    return_value=[
                        SimpleNamespace(
                            character=character,
                            presence_status="confirmed",
                        )
                    ]
                )
            ),
        )
        storyboard = SimpleNamespace(
            project=SimpleNamespace(settings={}),
            metadata={
                "visual_bible": {
                    "schema_version": 1,
                    "locations": [
                        {
                            "id": "location-0123456789abcdef",
                            "name": "North Harbor",
                            "description": "A foggy port.",
                            "evidence": [],
                            "scene_numbers": [1],
                            "approval_status": "approved",
                        }
                    ],
                    "objects": [],
                    "style": None,
                }
            }
        )

        prompt = services._resolve_image_generation_prompt(
            SimpleNamespace(positive_text="Original user prompt"),
            scene,
            storyboard,
        )

        self.assertIn("Original user prompt", prompt)
        self.assertIn("A quiet harbor.", prompt)
        self.assertIn("Mira: Silver pendant.", prompt)
        self.assertIn("North Harbor: A foggy port.", prompt)

    def test_job_status_exposes_resolved_prompt_with_legacy_fallback(self):
        serializer = GenerationJobStatusSerializer()
        details = SimpleNamespace(
            resolved_prompt="Approved scene prompt",
            prompt_revision=SimpleNamespace(positive_text="Original prompt"),
        )

        self.assertEqual(
            serializer.get_effective_prompt(
                SimpleNamespace(generation_details=details)
            ),
            "Approved scene prompt",
        )
        details.resolved_prompt = ""
        self.assertEqual(
            serializer.get_effective_prompt(
                SimpleNamespace(generation_details=details)
            ),
            "Original prompt",
        )

    def _run_execution(
        self,
        *,
        result=None,
        available=(True, "ready", ""),
        recovered_asset=None,
        clip_exists=False,
        cancel_during_persist=False,
        persistence_error=None,
    ):
        adapter = Mock()
        adapter.execute.return_value = self.image_result if result is None else result
        pipeline_query = SimpleNamespace(get=Mock(return_value=self.job))
        details_query = SimpleNamespace(get=Mock(return_value=self.details))
        locked_job_query = SimpleNamespace(get=Mock(return_value=self.job))
        running_status_query = SimpleNamespace(get=Mock(side_effect=lambda **_kwargs: self.job.status))
        clip_query = SimpleNamespace(exists=Mock(return_value=clip_exists))

        def persist_output(*_args, **_kwargs):
            self.persistence_attempts += 1
            if persistence_error is not None:
                raise persistence_error
            self.events.append("asset_published")
            if cancel_during_persist:
                self.job.status = PipelineJob.Status.CANCEL_REQUESTED
            return self.asset

        def transition(_job_id, status, *, message="", error_code=""):
            self.events.append(status)
            self.job.status = status
            self.job.error_code = error_code
            if status == PipelineJob.Status.SUCCEEDED:
                self.job.progress = 100
            return self.job

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    PipelineJob.objects,
                    "select_related",
                    return_value=pipeline_query,
                )
            )
            stack.enter_context(
                patch.object(
                    PipelineJob.objects,
                    "select_for_update",
                    return_value=locked_job_query,
                )
            )
            stack.enter_context(
                patch.object(
                    PipelineJob.objects,
                    "values_list",
                    return_value=running_status_query,
                )
            )
            stack.enter_context(
                patch.object(
                    GenerationJob.objects,
                    "select_related",
                    return_value=details_query,
                )
            )
            stack.enter_context(
                patch.object(
                    services.transaction,
                    "atomic",
                    side_effect=lambda *args, **kwargs: nullcontext(),
                )
            )
            stack.enter_context(
                patch.object(
                    services,
                    "get_deployment_availability",
                    return_value=available,
                )
            )
            stack.enter_context(
                patch.object(
                    services,
                    "_find_recoverable_correlated_asset",
                    return_value=(
                        recovered_asset,
                        f"gen:{self.details.pk}",
                    ),
                )
            )
            stack.enter_context(patch.object(services, "get_local_adapter", return_value=adapter))
            stack.enter_context(
                patch.object(
                    services,
                    "persist_generated_asset",
                    side_effect=persist_output,
                )
            )
            stack.enter_context(
                patch.object(services, "transition_job_status", side_effect=transition)
            )
            stack.enter_context(
                patch.object(
                    services.GeneratedClip.objects,
                    "filter",
                    return_value=clip_query,
                )
            )
            stack.enter_context(
                patch.object(
                    services.GeneratedClip.objects,
                    "create",
                    side_effect=lambda **_kwargs: self.events.append("clip_created"),
                )
            )
            stack.enter_context(
                patch.object(
                    services.GenerationHistory.objects,
                    "create",
                    side_effect=lambda **_kwargs: self.events.append("history_created"),
                )
            )
            return services.execute_generation_job(self.job.pk), adapter

    def test_adapter_registry_keeps_image_and_preview_routes_separate(self):
        self.assertIsInstance(
            get_local_adapter("local_stable_diffusion_cpp"),
            StableDiffusionCppImageAdapter,
        )
        self.assertIsInstance(
            get_local_adapter("local_ffmpeg"),
            LocalFFmpegPreviewAdapter,
        )

    def test_generated_clip_accepts_image_asset_only_for_image_generation(self):
        generation_job = GenerationJob(
            mode=GenerationJob.Mode.IMAGE_GENERATION,
            pipeline_job=PipelineJob(
                project_id=self.project.pk,
                job_type=PipelineJob.Type.GENERATION,
            ),
        )
        asset = MediaAsset(
            status=MediaAsset.Status.PUBLISHED,
            kind=MediaAsset.Kind.IMAGE,
            origin=MediaAsset.Origin.GENERATED,
            project_id=self.project.pk,
        )
        clip = GeneratedClip(generation_job=generation_job, asset=asset)

        clip.clean()

        asset.kind = MediaAsset.Kind.VIDEO
        with self.assertRaises(ValidationError):
            clip.clean()

    def test_worker_validates_image_before_persistence_and_succeeds_after_publication(self):
        completed, adapter = self._run_execution()

        self.assertEqual(completed.status, PipelineJob.Status.SUCCEEDED)
        self.assertEqual(
            self.events,
            [
                "asset_published",
                "clip_created",
                "history_created",
                PipelineJob.Status.SUCCEEDED,
            ],
        )
        adapter.execute.assert_called_once()

    def test_invalid_image_is_rejected_before_asset_persistence(self):
        invalid_result = InferenceResult(
            file_bytes=b"\x89PNG\r\n\x1a\ntruncated",
            filename="generated.png",
            kind="image",
            content_type="image/png",
            width=256,
            height=256,
        )

        failed, _adapter = self._run_execution(result=invalid_result)

        self.assertEqual(failed.status, PipelineJob.Status.FAILED)
        self.assertEqual(failed.error_code, "invalid_output")
        self.assertNotIn("asset_published", self.events)
        self.assertNotIn("clip_created", self.events)

    def test_cancellation_during_persistence_does_not_mark_success_or_create_clip(self):
        cancelled, _adapter = self._run_execution(cancel_during_persist=True)

        self.assertEqual(cancelled.status, PipelineJob.Status.CANCELLED)
        self.assertEqual(cancelled.error_code, "cancelled")
        self.assertNotIn(PipelineJob.Status.SUCCEEDED, self.events)
        self.assertNotIn("clip_created", self.events)

    def test_recovery_reuses_published_asset_without_duplicate_clip_or_inference(self):
        recovered, adapter = self._run_execution(
            recovered_asset=self.asset,
            clip_exists=True,
        )

        self.assertEqual(recovered.status, PipelineJob.Status.SUCCEEDED)
        adapter.execute.assert_not_called()
        self.assertNotIn("clip_created", self.events)
        self.assertEqual(self.events[-1], PipelineJob.Status.SUCCEEDED)

    def test_unavailable_runtime_code_is_preserved_on_job_failure(self):
        failed, adapter = self._run_execution(
            available=(
                False,
                "runtime_unavailable",
                "Configured local image runtime is unavailable.",
            )
        )

        self.assertEqual(failed.status, PipelineJob.Status.FAILED)
        self.assertEqual(failed.error_code, "runtime_unavailable")
        adapter.execute.assert_not_called()
        self.assertNotIn("asset_published", self.events)

    def test_generation_worker_fails_unsupported_job_type_explicitly(self):
        self.job.job_type = PipelineJob.Type.RENDER
        failed, adapter = self._run_execution()

        self.assertEqual(failed.status, PipelineJob.Status.FAILED)
        self.assertEqual(failed.error_code, "unsupported_job_type")
        adapter.execute.assert_not_called()

    def test_worker_rejects_unsafe_stale_age_before_reconciliation(self):
        worker_path = "generation.management.commands.run_generation_worker"
        with patch(f"{worker_path}.reconcile_interrupted_jobs") as reconcile:
            with self.assertRaises(CommandError):
                GenerationWorkerCommand().handle(
                    once=True,
                    poll_interval=2.0,
                    stale_seconds=0,
                )
        reconcile.assert_not_called()

    def test_worker_rejects_nonfinite_poll_interval_before_reconciliation(self):
        worker_path = "generation.management.commands.run_generation_worker"
        with patch(f"{worker_path}.reconcile_interrupted_jobs") as reconcile:
            with self.assertRaises(CommandError):
                GenerationWorkerCommand().handle(
                    once=True,
                    poll_interval=float("nan"),
                    stale_seconds=300,
                )
        reconcile.assert_not_called()

    def test_worker_reports_selected_settings_and_preserves_once_mode(self):
        worker_path = "generation.management.commands.run_generation_worker"
        output = StringIO()
        with patch(f"{worker_path}.reconcile_interrupted_jobs", return_value=0) as reconcile, patch(
            f"{worker_path}.claim_next_generation_job",
            return_value=None,
        ) as claim:
            GenerationWorkerCommand(stdout=output).handle(
                once=True,
                poll_interval=2.0,
                stale_seconds=300,
            )

        self.assertIn(
            f"Using Django settings module: {settings.SETTINGS_MODULE}",
            output.getvalue(),
        )
        reconcile.assert_called_once_with(stale_after_seconds=300)
        claim.assert_called_once_with()

    def test_persistence_failure_marks_job_failed_without_creating_clip(self):
        failed, adapter = self._run_execution(
            persistence_error=OSError("storage unavailable"),
        )

        self.assertEqual(self.persistence_attempts, 1)
        self.assertEqual(failed.status, PipelineJob.Status.FAILED)
        self.assertEqual(failed.error_code, "output_persistence_failed")
        self.assertNotIn("asset_published", self.events)
        self.assertNotIn("clip_created", self.events)
        adapter.execute.assert_called_once()

    def test_idempotent_request_match_detects_different_output_parameters(self):
        existing = SimpleNamespace(
            prompt_revision_id=uuid.uuid4(),
            provider_model_id=uuid.uuid4(),
            mode=GenerationJob.Mode.IMAGE_GENERATION,
            scene_id=None,
            settings_snapshot={"width": 256, "height": 256},
        )
        args = {
            "prompt_revision_id": existing.prompt_revision_id,
            "provider_model_id": existing.provider_model_id,
            "mode": existing.mode,
            "scene_id": None,
            "settings_snapshot": {"width": 256, "height": 256},
        }

        self.assertTrue(services._matching_idempotent_generation(existing, **args))
        self.assertFalse(
            services._matching_idempotent_generation(
                existing,
                **{**args, "settings_snapshot": {"width": 512, "height": 512}},
            )
        )


if __name__ == "__main__":
    unittest.main()
