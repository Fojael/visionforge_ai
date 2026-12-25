from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading

from django.conf import settings
from django.core.exceptions import ValidationError


# Conservative default for 8 GB RAM / 2 GB VRAM Windows local-first hosts.
LOCAL_MAX_VRAM_MB = 2048
LOCAL_MAX_CONCURRENT_JOBS = 1
_LOCAL_EXECUTION_SEMAPHORE = threading.BoundedSemaphore(LOCAL_MAX_CONCURRENT_JOBS)


@dataclass(frozen=True)
class InferenceResult:
    """Output produced by a local inference adapter before durable persistence."""

    file_bytes: bytes
    filename: str
    kind: str
    content_type: str
    duration_ms: int | None = None
    width: int | None = None
    height: int | None = None


class LocalInferenceAdapter(ABC):
    """Contract for local inference adapters."""

    adapter_key: str = ""

    @abstractmethod
    def check_availability(self, deployment) -> tuple[bool, str]:
        """Return (available, reason) without performing external network calls."""

    @abstractmethod
    def execute(
        self,
        *,
        job,
        details,
        progress_callback=None,
        cancel_check=None,
    ) -> InferenceResult:
        """Execute inference locally and return generated media bytes."""


class LocalFFmpegPreviewAdapter(LocalInferenceAdapter):
    """Local deterministic preview generator using installed FFmpeg."""

    adapter_key = "local_ffmpeg"

    def _ffmpeg_path(self):
        configured = getattr(settings, "FFMPEG_BINARY", "ffmpeg")
        return shutil.which(configured)

    def check_availability(self, deployment) -> tuple[bool, str]:
        min_vram = deployment.model_version.minimum_vram_mb
        if min_vram is not None and min_vram > LOCAL_MAX_VRAM_MB:
            return False, (
                f"Model requires {min_vram} MB VRAM, exceeding local {LOCAL_MAX_VRAM_MB} MB limit."
            )
        if self._ffmpeg_path() is None:
            return False, "Local FFmpeg binary is not available on PATH."
        return True, ""

    def execute(
        self,
        *,
        job,
        details,
        progress_callback=None,
        cancel_check=None,
    ) -> InferenceResult:
        ffmpeg = self._ffmpeg_path()
        if ffmpeg is None:
            raise ValidationError("Local FFmpeg binary is not available.")

        if not _LOCAL_EXECUTION_SEMAPHORE.acquire(blocking=False):
            raise ValidationError("Local inference worker is at concurrency capacity.")

        try:
            if cancel_check and cancel_check():
                raise InterruptedError("Generation cancelled before execution.")
            if progress_callback:
                progress_callback(20, "Preparing local inference.")

            params = details.settings_snapshot or {}
            duration_s = max(1, min(int(params.get("duration_seconds", 2)), 10))
            width = max(64, min(int(params.get("width", 320)), 640))
            height = max(64, min(int(params.get("height", 240)), 480))
            fps = max(1, min(int(params.get("fps", 12)), 24))

            with tempfile.TemporaryDirectory(prefix="visionforge-infer-") as tmp_dir:
                out_path = Path(tmp_dir) / "generated.mp4"
                cmd = [
                    ffmpeg,
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    f"color=c=0x1e293b:s={width}x{height}:r={fps}:d={duration_s}",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    str(out_path),
                ]
                try:
                    proc = subprocess.run(
                        cmd,
                        check=False,
                        capture_output=True,
                        timeout=60,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise TimeoutError("Local inference exceeded 60s timeout.") from exc

                if cancel_check and cancel_check():
                    raise InterruptedError("Generation cancelled during execution.")
                if proc.returncode != 0 or not out_path.exists():
                    raise RuntimeError("Local FFmpeg inference failed.")

                if progress_callback:
                    progress_callback(80, "Local inference completed; persisting output.")

                return InferenceResult(
                    file_bytes=out_path.read_bytes(),
                    filename="generated.mp4",
                    kind="video",
                    content_type="video/mp4",
                    duration_ms=duration_s * 1000,
                    width=width,
                    height=height,
                )
        finally:
            _LOCAL_EXECUTION_SEMAPHORE.release()


_ADAPTER_REGISTRY: dict[str, LocalInferenceAdapter] = {
    LocalFFmpegPreviewAdapter.adapter_key: LocalFFmpegPreviewAdapter(),
}


def get_local_adapter(adapter_key: str) -> LocalInferenceAdapter:
    adapter = _ADAPTER_REGISTRY.get(adapter_key)
    if adapter is None:
        raise ValidationError(
            f"Unsupported or uninstalled local inference adapter: {adapter_key!r}."
        )
    return adapter
