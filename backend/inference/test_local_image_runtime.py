import subprocess
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings

if not settings.configured:
    settings.configure(SECRET_KEY="runtime-tests")

from .local_image_runtime import (
    InvalidImageOutputError,
    diagnose_local_image_runtime,
    validate_generated_png,
)


def _png_chunk(chunk_type, data):
    checksum = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", checksum)


def _valid_png(width=256, height=256):
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    scanline = b"\x00" + (b"\x00" * width * 3)
    image_data = zlib.compress(scanline * height)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", image_data)
        + _png_chunk(b"IEND", b"")
    )


class LocalImageRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.binary_path = Path(self.temp_dir.name) / "sd-cli.exe"
        self.binary_path.write_bytes(b"MZlocal executable")
        self.model_path = Path(self.temp_dir.name) / "model.gguf"
        self.model_path.write_bytes(b"GGUFmodel")
        self.settings_override = override_settings(
            STABLE_DIFFUSION_CPP_BINARY=str(self.binary_path),
            STABLE_DIFFUSION_CPP_MODEL=str(self.model_path),
            STABLE_DIFFUSION_CPP_BACKEND="cpu",
            STABLE_DIFFUSION_CPP_MAX_DIMENSION=512,
            STABLE_DIFFUSION_CPP_MAX_STEPS=4,
            STABLE_DIFFUSION_CPP_TIMEOUT_SECONDS=900,
        )
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.addCleanup(self.temp_dir.cleanup)

    def _mock_cli(self, *, returncode=0, stdout=None):
        help_text = stdout
        if help_text is None:
            help_text = " ".join(
                (
                    "--model --prompt --negative-prompt --output --width --height "
                    "--steps --cfg-scale --seed --backend"
                ).split()
            )
        return patch(
            "inference.local_image_runtime.subprocess.run",
            return_value=SimpleNamespace(
                returncode=returncode,
                stdout=help_text,
                stderr="",
            ),
        )

    def test_missing_executable_is_not_ready(self):
        with patch("inference.local_image_runtime.shutil.which", return_value=None):
            diagnostic = diagnose_local_image_runtime()

        self.assertFalse(diagnostic.ready)
        self.assertEqual(diagnostic.code, "runtime_unavailable")

    def test_missing_model_is_not_ready(self):
        with override_settings(
            STABLE_DIFFUSION_CPP_MODEL=str(Path(self.temp_dir.name) / "missing.gguf")
        ), patch(
            "inference.local_image_runtime.shutil.which",
            return_value=str(self.binary_path),
        ):
            diagnostic = diagnose_local_image_runtime()

        self.assertFalse(diagnostic.ready)
        self.assertEqual(diagnostic.code, "model_unavailable")

    def test_incompatible_cli_is_not_ready(self):
        with patch(
            "inference.local_image_runtime.shutil.which",
            return_value=str(self.binary_path),
        ), self._mock_cli(stdout="--model --prompt"):
            diagnostic = diagnose_local_image_runtime()

        self.assertFalse(diagnostic.ready)
        self.assertEqual(diagnostic.code, "incompatible_cli")

    def test_cli_help_timeout_is_reported(self):
        with patch(
            "inference.local_image_runtime.shutil.which",
            return_value=str(self.binary_path),
        ), patch(
            "inference.local_image_runtime.subprocess.run",
            side_effect=subprocess.TimeoutExpired("sd-cli", 5),
        ):
            diagnostic = diagnose_local_image_runtime()

        self.assertFalse(diagnostic.ready)
        self.assertEqual(diagnostic.code, "runtime_timeout")

    def test_cli_process_failure_is_reported(self):
        with patch(
            "inference.local_image_runtime.shutil.which",
            return_value=str(self.binary_path),
        ), self._mock_cli(returncode=1):
            diagnostic = diagnose_local_image_runtime()

        self.assertFalse(diagnostic.ready)
        self.assertEqual(diagnostic.code, "runtime_process_failure")

    def test_successful_check_confirms_model_backend_and_cli_without_generation(self):
        with patch(
            "inference.local_image_runtime.shutil.which",
            return_value=str(self.binary_path),
        ), self._mock_cli() as cli_run:
            diagnostic = diagnose_local_image_runtime()

        self.assertTrue(diagnostic.ready, diagnostic.message)
        self.assertEqual(diagnostic.code, "ready")
        self.assertEqual(diagnostic.backend, "cpu")
        self.assertEqual(diagnostic.model_size_bytes, self.model_path.stat().st_size)
        cli_run.assert_called_once()
        self.assertEqual(cli_run.call_args.args[0], [str(self.binary_path), "--help"])

    def test_cpu_backend_allows_model_above_gpu_memory_limit(self):
        with patch(
            "inference.local_image_runtime.shutil.which",
            return_value=str(self.binary_path),
        ), self._mock_cli():
            diagnostic = diagnose_local_image_runtime(minimum_vram_mb=4096)

        self.assertTrue(diagnostic.ready, diagnostic.message)

    def test_invalid_png_is_rejected(self):
        with self.assertRaises(InvalidImageOutputError):
            validate_generated_png(
                b"\x89PNG\r\n\x1a\ntruncated",
                expected_width=256,
                expected_height=256,
            )

    def test_png_is_checked_for_dimensions_and_data_integrity(self):
        png = _valid_png()
        self.assertEqual(
            validate_generated_png(
                png,
                expected_width=256,
                expected_height=256,
            ),
            (256, 256),
        )
        with self.assertRaises(InvalidImageOutputError):
            validate_generated_png(
                png,
                expected_width=512,
                expected_height=512,
            )


if __name__ == "__main__":
    unittest.main()
