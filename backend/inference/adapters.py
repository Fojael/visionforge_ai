from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time

from django.conf import settings
from django.core.exceptions import ValidationError

from .local_image_runtime import (
    LOCAL_IMAGE_MAX_DIMENSION,
    LOCAL_IMAGE_MAX_PROMPT_LENGTH,
    InvalidImageOutputError,
    LocalImageRuntimeDiagnostic,
    LocalImageRuntimeError,
    LocalImageRuntimeTimeoutError,
    diagnose_local_image_runtime,
    local_image_backend,
    local_image_generation_limits,
    validate_generated_png,
    validate_image_generation_options,
    validate_local_image_prompt,
)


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
    supported_tasks: frozenset[str] | None = None
    supports_cpu_fallback = False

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
    supported_tasks = frozenset(
        {"text_to_video", "image_to_video", "video_to_video", "animation"}
    )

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
        if details.mode not in self.supported_tasks:
            if details.mode == "image_generation":
                raise ValidationError(
                    "The FFmpeg preview adapter does not generate neural images."
                )
            raise ValidationError(
                "The FFmpeg preview adapter does not support this job type."
            )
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


class StableDiffusionCppImageAdapter(LocalInferenceAdapter):
    """Generate a PNG with a locally installed stable-diffusion.cpp CLI."""

    adapter_key = "local_stable_diffusion_cpp"
    supported_tasks = frozenset({"image_generation"})
    supports_cpu_fallback = True
    MIN_DIMENSION = 256
    MAX_SUPPORTED_DIMENSION = LOCAL_IMAGE_MAX_DIMENSION
    MAX_PROMPT_LENGTH = LOCAL_IMAGE_MAX_PROMPT_LENGTH
    HEARTBEAT_INTERVAL_SECONDS = 30

    def _binary_path(self):
        configured = getattr(settings, "STABLE_DIFFUSION_CPP_BINARY", "sd-cli")
        return shutil.which(str(configured))

    def _model_path(self):
        configured = getattr(settings, "STABLE_DIFFUSION_CPP_MODEL", "")
        return Path(configured).expanduser() if configured else None

    def _backend(self):
        return local_image_backend()

    def _limits(self):
        return local_image_generation_limits()

    def check_availability(self, deployment) -> tuple[bool, str]:
        diagnostic = self.availability_diagnostic(deployment)
        return diagnostic.ready, diagnostic.message

    def availability_diagnostic(self, deployment):
        supported_tasks = deployment.model_version.supported_tasks or []
        if "image_generation" not in supported_tasks:
            return LocalImageRuntimeDiagnostic(
                ready=False,
                code="task_unsupported",
                message="The model deployment does not support image generation.",
            )
        return diagnose_local_image_runtime(
            minimum_vram_mb=deployment.model_version.minimum_vram_mb
        )

    @staticmethod
    def _stop_process(process):
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    @classmethod
    def _validate_prompt(cls, value, name, *, required):
        return validate_local_image_prompt(value, name, required=required)

    def _generation_options(self, details):
        prompt_parameters = details.prompt_revision.parameters or {}
        request_settings = details.settings_snapshot or {}
        if not isinstance(prompt_parameters, dict) or not isinstance(request_settings, dict):
            raise ValidationError("Image-generation parameters must be JSON objects.")
        params = {**prompt_parameters, **request_settings}
        max_dimension, max_steps = self._limits()[:2]
        return validate_image_generation_options(
            params,
            max_dimension=max_dimension,
            max_steps=max_steps,
        )

    def execute(
        self,
        *,
        job,
        details,
        progress_callback=None,
        cancel_check=None,
    ) -> InferenceResult:
        if details.mode != "image_generation":
            raise ValidationError(
                "stable-diffusion.cpp only supports image-generation jobs."
            )
        prompt_parameters = details.prompt_revision.parameters or {}
        request_settings = details.settings_snapshot or {}
        if not isinstance(prompt_parameters, dict) or not isinstance(request_settings, dict):
            raise ValidationError("Image-generation parameters must be JSON objects.")
        params = {**prompt_parameters, **request_settings}
        diagnostic = diagnose_local_image_runtime(
            parameters=params,
            minimum_vram_mb=details.provider_model.model_version.minimum_vram_mb,
        )
        if not diagnostic.ready:
            raise LocalImageRuntimeError(
                diagnostic.message,
                error_code=diagnostic.code,
            )
        if not _LOCAL_EXECUTION_SEMAPHORE.acquire(blocking=False):
            raise ValidationError("Local inference worker is at concurrency capacity.")

        try:
            prompt = self._validate_prompt(
                getattr(details, "resolved_prompt", "")
                or details.prompt_revision.positive_text,
                "Prompt",
                required=True,
            )
            negative_prompt = self._validate_prompt(
                details.prompt_revision.negative_text,
                "Negative prompt",
                required=False,
            )
            width, height, steps, guidance_scale, seed = self._generation_options(details)
            if cancel_check and cancel_check():
                raise InterruptedError("Generation cancelled before execution.")
            if progress_callback:
                progress_callback(10, "Preparing local neural image generation.")

            with tempfile.TemporaryDirectory(prefix="visionforge-image-") as tmp_dir:
                output_path = Path(tmp_dir) / "generated.png"
                binary_path = self._binary_path()
                model_path = self._model_path()
                if binary_path is None:
                    raise LocalImageRuntimeError(
                        "Configured local image runtime is unavailable.",
                        error_code="runtime_unavailable",
                    )
                if model_path is None or not model_path.is_file():
                    raise LocalImageRuntimeError(
                        "Configured local image model is unavailable.",
                        error_code="model_unavailable",
                    )
                command = [
                    binary_path,
                    "-m",
                    str(model_path),
                    "-p",
                    prompt,
                    "-o",
                    str(output_path),
                    "-W",
                    str(width),
                    "-H",
                    str(height),
                    "--steps",
                    str(steps),
                    "--cfg-scale",
                    str(guidance_scale),
                    "--backend",
                    self._backend(),
                ]
                if negative_prompt:
                    command.extend(["-n", negative_prompt])
                if seed is not None:
                    command.extend(["--seed", str(seed)])
                if progress_callback:
                    progress_callback(20, "Loading the local model and generating the image.")

                timeout = self._limits()[2]
                try:
                    process = subprocess.Popen(
                        command,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except OSError as exc:
                    raise LocalImageRuntimeError(
                        "Configured local image runtime could not be started.",
                        error_code="runtime_unavailable",
                    ) from exc

                started_at = time.monotonic()
                last_heartbeat = started_at
                try:
                    while process.poll() is None:
                        if cancel_check and cancel_check():
                            raise InterruptedError(
                                "Generation cancelled during execution."
                            )
                        now = time.monotonic()
                        if now - started_at >= timeout:
                            raise LocalImageRuntimeTimeoutError(
                                f"Local image generation exceeded the {timeout}s timeout."
                            )
                        if (
                            progress_callback
                            and now - last_heartbeat >= self.HEARTBEAT_INTERVAL_SECONDS
                        ):
                            progress_callback(
                                20,
                                "Local model is still generating the image.",
                            )
                            last_heartbeat = now
                        time.sleep(0.1)

                    if cancel_check and cancel_check():
                        raise InterruptedError(
                            "Generation cancelled during execution."
                        )
                    if process.returncode != 0:
                        raise LocalImageRuntimeError(
                            "Local image runtime failed during generation "
                            f"(exit status {process.returncode}).",
                            error_code="runtime_process_failure",
                        )
                finally:
                    self._stop_process(process)

                if not output_path.is_file() or output_path.stat().st_size == 0:
                    raise InvalidImageOutputError()
                image_bytes = output_path.read_bytes()
                max_dimension = self._limits()[0]
                validate_generated_png(
                    image_bytes,
                    expected_width=width,
                    expected_height=height,
                    max_dimension=max_dimension,
                )
                if progress_callback:
                    progress_callback(80, "Neural image generated; persisting output.")
                return InferenceResult(
                    file_bytes=image_bytes,
                    filename="generated.png",
                    kind="image",
                    content_type="image/png",
                    width=width,
                    height=height,
                )
        finally:
            _LOCAL_EXECUTION_SEMAPHORE.release()


_ADAPTER_REGISTRY: dict[str, LocalInferenceAdapter] = {
    LocalFFmpegPreviewAdapter.adapter_key: LocalFFmpegPreviewAdapter(),
    StableDiffusionCppImageAdapter.adapter_key: StableDiffusionCppImageAdapter(),
}


def get_local_adapter(adapter_key: str) -> LocalInferenceAdapter:
    adapter = _ADAPTER_REGISTRY.get(adapter_key)
    if adapter is None:
        raise ValidationError(
            f"Unsupported or uninstalled local inference adapter: {adapter_key!r}."
        )
    return adapter
