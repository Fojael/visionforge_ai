import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import zlib

from django.conf import settings
from django.core.exceptions import ValidationError
from django.test import override_settings

if not settings.configured:
    settings.configure(SECRET_KEY="adapter-tests")

from .adapters import LocalFFmpegPreviewAdapter, StableDiffusionCppImageAdapter
from .local_image_runtime import (
    InvalidImageOutputError,
    LocalImageRuntimeDiagnostic,
    LocalImageRuntimeError,
)


def _png_chunk(chunk_type, data):
    checksum = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", checksum)


def _valid_png(width=512, height=512):
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    scanline = b"\x00" + (b"\x00" * width * 3)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(scanline * height))
        + _png_chunk(b"IEND", b"")
    )


PNG_BYTES = _valid_png()


class StableDiffusionCppImageAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.binary_path = Path(self.temp_dir.name) / "sd-cli.exe"
        self.binary_path.write_bytes(b"MZmock executable")
        self.model_path = Path(self.temp_dir.name) / "model.safetensors"
        self.model_path.write_bytes(b"mock model weights")
        self.settings_override = override_settings(
            STABLE_DIFFUSION_CPP_BINARY=str(self.binary_path),
            STABLE_DIFFUSION_CPP_BACKEND="cpu",
            STABLE_DIFFUSION_CPP_MODEL=str(self.model_path),
            STABLE_DIFFUSION_CPP_TIMEOUT_SECONDS=5,
            STABLE_DIFFUSION_CPP_MAX_DIMENSION=512,
            STABLE_DIFFUSION_CPP_MAX_STEPS=4,
        )
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.addCleanup(self.temp_dir.cleanup)
        self.adapter = StableDiffusionCppImageAdapter()
        self.executable_lookup = patch(
            "inference.adapters.shutil.which",
            return_value=str(self.binary_path),
        )
        self.executable_lookup.start()
        self.addCleanup(self.executable_lookup.stop)
        self.diagnostic_patcher = patch(
            "inference.adapters.diagnose_local_image_runtime",
            return_value=LocalImageRuntimeDiagnostic(
                ready=True,
                code="ready",
                message="Local image runtime, model, backend, and CLI are available.",
                backend="cpu",
            ),
        )
        self.diagnostic_mock = self.diagnostic_patcher.start()
        self.addCleanup(self.diagnostic_patcher.stop)
        self.deployment = SimpleNamespace(
            model_version=SimpleNamespace(
                minimum_vram_mb=None,
                supported_tasks=["image_generation"],
            )
        )
        self.details = SimpleNamespace(
            mode="image_generation",
            provider_model=self.deployment,
            prompt_revision=SimpleNamespace(
                positive_text="A quiet forest",
                negative_text="",
                parameters={},
            ),
            settings_snapshot={},
            resolved_prompt="",
        )

    def test_runtime_unavailable(self):
        self.diagnostic_mock.return_value = LocalImageRuntimeDiagnostic(
            ready=False,
            code="runtime_unavailable",
            message="Configured local image runtime is unavailable.",
        )
        available, reason = self.adapter.check_availability(self.deployment)

        self.assertFalse(available)
        self.assertEqual(reason, "Configured local image runtime is unavailable.")

    def test_model_unavailable(self):
        self.diagnostic_mock.return_value = LocalImageRuntimeDiagnostic(
            ready=False,
            code="model_unavailable",
            message="Configured local image model is unavailable.",
        )
        available, reason = self.adapter.check_availability(self.deployment)

        self.assertFalse(available)
        self.assertEqual(reason, "Configured local image model is unavailable.")

    def test_cpu_backend_allows_models_above_local_vram_budget(self):
        self.deployment.model_version.minimum_vram_mb = 4096
        available, reason = self.adapter.check_availability(self.deployment)

        self.assertTrue(available, reason)

    def test_ffmpeg_preview_remains_separate_from_neural_image_generation(self):
        self.assertNotIn(
            "image_generation",
            LocalFFmpegPreviewAdapter.supported_tasks,
        )
        with self.assertRaisesRegex(ValidationError, "does not generate neural images"):
            LocalFFmpegPreviewAdapter().execute(
                job=None,
                details=SimpleNamespace(mode="image_generation"),
            )
        with self.assertRaisesRegex(ValidationError, "does not support this job type"):
            LocalFFmpegPreviewAdapter().execute(
                job=None,
                details=SimpleNamespace(mode="text_to_audio"),
            )

    def test_invalid_prompt_and_generation_parameters_are_rejected(self):
        for prompt, params in (
            ("   ", {}),
            ("A quiet forest", {"width": 513}),
            ("A quiet forest", {"steps": 5}),
            ("A quiet forest", {"num_outputs": 2}),
        ):
            with self.subTest(prompt=prompt, params=params):
                self.details.prompt_revision.positive_text = prompt
                self.details.settings_snapshot = params
                with self.assertRaises(ValidationError):
                    self.adapter.execute(job=None, details=self.details)

    def test_successful_mocked_image_generation(self):
        def finish_generation(command, **_kwargs):
            output_path = Path(command[command.index("-o") + 1])
            output_path.write_bytes(PNG_BYTES)
            return SimpleNamespace(poll=lambda: 0, returncode=0)

        self.details.settings_snapshot = {
            "width": 512,
            "height": 512,
            "steps": 1,
            "guidance_scale": 1,
            "seed": 17,
        }
        with patch(
            "inference.adapters.subprocess.Popen", side_effect=finish_generation
        ) as process:
            result = self.adapter.execute(job=None, details=self.details)

        self.assertEqual(result.file_bytes, PNG_BYTES)
        self.assertEqual(result.kind, "image")
        self.assertEqual(result.content_type, "image/png")
        self.assertEqual((result.width, result.height), (512, 512))
        command = process.call_args.args[0]
        self.assertIn("A quiet forest", command)
        self.assertEqual(command[command.index("--seed") + 1], "17")
        self.assertEqual(command[command.index("--backend") + 1], "cpu")

    def test_generation_uses_the_persisted_effective_prompt_snapshot(self):
        self.details.resolved_prompt = (
            "A quiet forest\n\nApproved visual style: Ink wash"
        )

        def finish_generation(command, **_kwargs):
            output_path = Path(command[command.index("-o") + 1])
            output_path.write_bytes(PNG_BYTES)
            return SimpleNamespace(poll=lambda: 0, returncode=0)

        with patch(
            "inference.adapters.subprocess.Popen", side_effect=finish_generation
        ) as process:
            self.adapter.execute(job=None, details=self.details)

        command = process.call_args.args[0]
        self.assertEqual(
            command[command.index("-p") + 1],
            "A quiet forest\n\nApproved visual style: Ink wash",
        )

    def test_provider_timeout_terminates_process(self):
        process = SimpleNamespace(
            poll=lambda: None,
            returncode=None,
            terminate=Mock(),
            wait=Mock(),
        )
        with override_settings(STABLE_DIFFUSION_CPP_TIMEOUT_SECONDS=1), patch(
            "inference.adapters.subprocess.Popen", return_value=process
        ), patch(
            "inference.adapters.time.monotonic", side_effect=[0, 2]
        ), patch("inference.adapters.time.sleep"):
            with self.assertRaisesRegex(TimeoutError, "1s timeout"):
                self.adapter.execute(job=None, details=self.details)

        process.terminate.assert_called_once()

    def test_provider_failure_is_reported(self):
        process = SimpleNamespace(poll=lambda: 0, returncode=3)
        with patch(
            "inference.adapters.subprocess.Popen", return_value=process
        ):
            with self.assertRaisesRegex(LocalImageRuntimeError, "exit status 3"):
                self.adapter.execute(job=None, details=self.details)

    def test_cancellation_terminates_process(self):
        process = SimpleNamespace(
            poll=lambda: None,
            returncode=None,
            terminate=Mock(),
            wait=Mock(),
        )
        cancel_check = Mock(side_effect=[False, True])
        with patch(
            "inference.adapters.subprocess.Popen", return_value=process
        ):
            with self.assertRaisesRegex(InterruptedError, "cancelled during execution"):
                self.adapter.execute(
                    job=None,
                    details=self.details,
                    cancel_check=cancel_check,
                )

        self.assertGreaterEqual(cancel_check.call_count, 2)
        process.terminate.assert_called_once()

    def test_invalid_png_is_rejected_before_return(self):
        def finish_generation(command, **_kwargs):
            output_path = Path(command[command.index("-o") + 1])
            output_path.write_bytes(b"\x89PNG\r\n\x1a\ntruncated")
            return SimpleNamespace(poll=lambda: 0, returncode=0)

        with patch(
            "inference.adapters.subprocess.Popen", side_effect=finish_generation
        ):
            with self.assertRaises(InvalidImageOutputError):
                self.adapter.execute(job=None, details=self.details)
