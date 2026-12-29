from dataclasses import dataclass
from pathlib import Path
import shutil
import struct
import subprocess
import zlib

from django.conf import settings
from django.core.exceptions import ValidationError


LOCAL_IMAGE_BACKEND_CHOICES = frozenset({"cpu", "cuda0", "vulkan0"})
LOCAL_IMAGE_MAX_DIMENSION = 1024
LOCAL_IMAGE_MAX_STEPS = 50
LOCAL_IMAGE_MAX_PROMPT_LENGTH = 2000
LOCAL_IMAGE_MAX_OUTPUT_BYTES = 16 * 1024 * 1024
LOCAL_IMAGE_PARAMETER_KEYS = frozenset(
    {"width", "height", "steps", "guidance_scale", "num_outputs", "seed"}
)
CLI_HELP_TIMEOUT_SECONDS = 5
CLI_REQUIRED_OPTIONS = (
    "--model",
    "--prompt",
    "--negative-prompt",
    "--output",
    "--width",
    "--height",
    "--steps",
    "--cfg-scale",
    "--seed",
    "--backend",
)


class LocalImageRuntimeError(RuntimeError):
    def __init__(self, message, *, error_code):
        super().__init__(message)
        self.error_code = error_code


class LocalImageRuntimeTimeoutError(TimeoutError):
    error_code = "runtime_timeout"


class InvalidImageOutputError(LocalImageRuntimeError):
    def __init__(self, message="Local image runtime produced an invalid PNG."):
        super().__init__(message, error_code="invalid_output")


@dataclass(frozen=True)
class LocalImageRuntimeDiagnostic:
    ready: bool
    code: str
    message: str
    backend: str = ""
    model_size_bytes: int | None = None


def local_image_generation_limits():
    max_dimension = getattr(settings, "STABLE_DIFFUSION_CPP_MAX_DIMENSION", 512)
    max_steps = getattr(settings, "STABLE_DIFFUSION_CPP_MAX_STEPS", 4)
    timeout = getattr(settings, "STABLE_DIFFUSION_CPP_TIMEOUT_SECONDS", 900)
    if type(max_dimension) is not int or not 256 <= max_dimension <= LOCAL_IMAGE_MAX_DIMENSION:
        raise ValidationError(
            "STABLE_DIFFUSION_CPP_MAX_DIMENSION must be between 256 and 1024."
        )
    if type(max_steps) is not int or not 1 <= max_steps <= LOCAL_IMAGE_MAX_STEPS:
        raise ValidationError(
            "STABLE_DIFFUSION_CPP_MAX_STEPS must be between 1 and 50."
        )
    if type(timeout) is not int or timeout < 1:
        raise ValidationError(
            "STABLE_DIFFUSION_CPP_TIMEOUT_SECONDS must be a positive integer."
        )
    return max_dimension, max_steps, timeout


def local_image_backend():
    backend = getattr(settings, "STABLE_DIFFUSION_CPP_BACKEND", "cpu")
    if backend not in LOCAL_IMAGE_BACKEND_CHOICES:
        raise ValidationError(
            "STABLE_DIFFUSION_CPP_BACKEND must be cpu, cuda0, or vulkan0."
        )
    return backend


def validate_image_generation_options(
    params,
    *,
    max_dimension,
    max_steps,
):
    if not isinstance(params, dict):
        raise ValidationError("Image-generation parameters must be a JSON object.")
    unsupported = set(params) - LOCAL_IMAGE_PARAMETER_KEYS
    if unsupported:
        raise ValidationError(
            {
                "parameters": (
                    "Unsupported image-generation options: "
                    f"{', '.join(sorted(str(key) for key in unsupported))}."
                )
            }
        )

    default_dimension = min(512, max_dimension)
    width = params.get("width", default_dimension)
    height = params.get("height", default_dimension)
    steps = params.get("steps", 1)
    guidance_scale = params.get("guidance_scale", 1.0)
    num_outputs = params.get("num_outputs", 1)
    seed = params.get("seed")

    for name, value in (("width", width), ("height", height)):
        if (
            type(value) is not int
            or not 256 <= value <= max_dimension
            or value % 64
        ):
            raise ValidationError(
                f"{name} must be a multiple of 64 between 256 and {max_dimension}."
            )
    if type(steps) is not int or not 1 <= steps <= max_steps:
        raise ValidationError(f"steps must be an integer between 1 and {max_steps}.")
    if (
        isinstance(guidance_scale, bool)
        or not isinstance(guidance_scale, (int, float))
        or not 0 <= guidance_scale <= 30
    ):
        raise ValidationError("guidance_scale must be a number between 0 and 30.")
    if type(num_outputs) is not int or num_outputs != 1:
        raise ValidationError("Local image generation supports exactly one output.")
    if seed is not None and (type(seed) is not int or not 0 <= seed <= 2**63 - 1):
        raise ValidationError("seed must be an integer between 0 and 2**63 - 1.")
    return width, height, steps, guidance_scale, seed


def validate_local_image_prompt(value, name, *, required):
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be text.")
    prompt = value.strip()
    if required and not prompt:
        raise ValidationError("A non-empty text prompt is required.")
    if len(prompt) > LOCAL_IMAGE_MAX_PROMPT_LENGTH:
        raise ValidationError(
            f"{name} must be at most {LOCAL_IMAGE_MAX_PROMPT_LENGTH} characters."
        )
    if any(ord(char) < 32 and char not in "\t\n\r" for char in prompt):
        raise ValidationError(f"{name} contains unsupported control characters.")
    return prompt


def _diagnostic_failure(code, message, *, backend="", model_size_bytes=None):
    return LocalImageRuntimeDiagnostic(
        ready=False,
        code=code,
        message=message,
        backend=backend,
        model_size_bytes=model_size_bytes,
    )


def diagnose_local_image_runtime(
    *,
    parameters=None,
    minimum_vram_mb=None,
    help_timeout=CLI_HELP_TIMEOUT_SECONDS,
):
    try:
        max_dimension, max_steps, _timeout = local_image_generation_limits()
        backend = local_image_backend()
        if (
            backend != "cpu"
            and minimum_vram_mb is not None
            and minimum_vram_mb > 2048
        ):
            raise ValidationError(
                "The configured model exceeds the local GPU memory limit."
            )
        if parameters is None:
            diagnostic_dimension = min(512, max_dimension)
            parameters = {
                "width": diagnostic_dimension,
                "height": diagnostic_dimension,
                "steps": 1,
                "guidance_scale": 1,
            }
        validate_image_generation_options(
            parameters,
            max_dimension=max_dimension,
            max_steps=max_steps,
        )
        if type(help_timeout) is not int or help_timeout < 1:
            raise ValidationError("CLI help timeout must be a positive integer.")
    except ValidationError:
        return _diagnostic_failure(
            "invalid_configuration",
            "Local image-generation settings or parameters are invalid.",
        )

    configured_binary = getattr(settings, "STABLE_DIFFUSION_CPP_BINARY", "sd-cli")
    binary = shutil.which(str(configured_binary))
    if binary is None:
        return _diagnostic_failure(
            "runtime_unavailable",
            "Configured local image runtime is unavailable.",
            backend=backend,
        )
    try:
        binary_path = Path(binary)
        if not binary_path.is_file():
            return _diagnostic_failure(
                "runtime_unavailable",
                "Configured local image runtime is unavailable.",
                backend=backend,
            )
        with binary_path.open("rb") as runtime_file:
            if runtime_file.read(2) != b"MZ":
                return _diagnostic_failure(
                    "incompatible_cli",
                    "Configured local image runtime is not a compatible Windows executable.",
                    backend=backend,
                )
    except OSError:
        return _diagnostic_failure(
            "runtime_unavailable",
            "Configured local image runtime is inaccessible.",
            backend=backend,
        )

    configured_model = getattr(settings, "STABLE_DIFFUSION_CPP_MODEL", "")
    if not configured_model:
        return _diagnostic_failure(
            "model_unavailable",
            "Configured local image model is unavailable.",
            backend=backend,
        )
    model_path = Path(configured_model).expanduser()
    try:
        if not model_path.is_file():
            return _diagnostic_failure(
                "model_unavailable",
                "Configured local image model is unavailable.",
                backend=backend,
            )
        model_size = model_path.stat().st_size
        with model_path.open("rb") as model_file:
            model_header = model_file.read(4)
    except OSError:
        return _diagnostic_failure(
            "model_unavailable",
            "Configured local image model is inaccessible.",
            backend=backend,
        )
    if model_size < 4 or (
        model_path.suffix.lower() == ".gguf" and model_header != b"GGUF"
    ):
        return _diagnostic_failure(
            "model_unavailable",
            "Configured local image model is empty or has an invalid GGUF header.",
            backend=backend,
            model_size_bytes=model_size,
        )

    try:
        help_result = subprocess.run(
            [str(binary_path), "--help"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=help_timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return _diagnostic_failure(
            "runtime_timeout",
            "Local image runtime did not respond to its help check in time.",
            backend=backend,
            model_size_bytes=model_size,
        )
    except OSError:
        return _diagnostic_failure(
            "runtime_unavailable",
            "Configured local image runtime could not be started.",
            backend=backend,
            model_size_bytes=model_size,
        )
    if help_result.returncode != 0:
        return _diagnostic_failure(
            "runtime_process_failure",
            "Local image runtime failed its compatibility check.",
            backend=backend,
            model_size_bytes=model_size,
        )
    help_text = f"{help_result.stdout}\n{help_result.stderr}"
    if any(option not in help_text for option in CLI_REQUIRED_OPTIONS):
        return _diagnostic_failure(
            "incompatible_cli",
            "Local image runtime CLI is missing required generation options.",
            backend=backend,
            model_size_bytes=model_size,
        )
    return LocalImageRuntimeDiagnostic(
        ready=True,
        code="ready",
        message="Local image runtime, model, backend, and CLI are available.",
        backend=backend,
        model_size_bytes=model_size,
    )


def validate_generated_png(
    image_bytes,
    *,
    expected_width,
    expected_height,
    max_dimension=LOCAL_IMAGE_MAX_DIMENSION,
):
    def invalid():
        raise InvalidImageOutputError()

    if (
        not isinstance(image_bytes, bytes)
        or len(image_bytes) < 33
        or len(image_bytes) > LOCAL_IMAGE_MAX_OUTPUT_BYTES
        or not image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    ):
        invalid()

    offset = 8
    width = height = bit_depth = color_type = None
    idat_chunks = []
    saw_idat = False
    idat_closed = False
    saw_iend = False
    saw_plte = False
    first_chunk = True
    while offset < len(image_bytes):
        if offset + 12 > len(image_bytes):
            invalid()
        chunk_length = struct.unpack_from(">I", image_bytes, offset)[0]
        chunk_type = image_bytes[offset + 4:offset + 8]
        chunk_end = offset + 12 + chunk_length
        if chunk_end > len(image_bytes):
            invalid()
        chunk_data = image_bytes[offset + 8:offset + 8 + chunk_length]
        chunk_crc = struct.unpack_from(">I", image_bytes, offset + 8 + chunk_length)[0]
        if zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF != chunk_crc:
            invalid()
        if first_chunk and (chunk_type != b"IHDR" or chunk_length != 13):
            invalid()
        first_chunk = False

        if chunk_type == b"IHDR":
            if width is not None or chunk_length != 13:
                invalid()
            width, height, bit_depth, color_type, compression, filter_method, interlace = (
                struct.unpack(">IIBBBBB", chunk_data)
            )
            legal_depths = {
                0: {1, 2, 4, 8, 16},
                2: {8, 16},
                3: {1, 2, 4, 8},
                4: {8, 16},
                6: {8, 16},
            }
            if (
                not width
                or not height
                or width > max_dimension
                or height > max_dimension
                or width != expected_width
                or height != expected_height
                or bit_depth not in legal_depths.get(color_type, set())
                or compression != 0
                or filter_method != 0
                or interlace != 0
            ):
                invalid()
        elif chunk_type == b"IDAT":
            if idat_closed or (
                color_type == 3 and not saw_plte
            ):
                invalid()
            saw_idat = True
            idat_chunks.append(chunk_data)
        elif chunk_type == b"PLTE":
            if (
                saw_plte
                or saw_idat
                or color_type in {0, 4}
                or not chunk_length
                or chunk_length > 768
                or chunk_length % 3
            ):
                invalid()
            saw_plte = True
        elif chunk_type == b"IEND":
            if chunk_length != 0 or not saw_idat:
                invalid()
            saw_iend = True
            if chunk_end != len(image_bytes):
                invalid()
            break
        else:
            if saw_idat:
                idat_closed = True
            if not (chunk_type[0] & 0x20) and chunk_type not in {b"PLTE"}:
                invalid()
        offset = chunk_end

    if not saw_iend or width is None or height is None:
        invalid()
    if color_type == 3 and not saw_plte:
        invalid()
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
    row_bytes = (width * channels * bit_depth + 7) // 8
    expected_raw_size = height * (row_bytes + 1)
    decompressor = zlib.decompressobj()
    try:
        raw_data = decompressor.decompress(
            b"".join(idat_chunks),
            expected_raw_size + 1,
        )
        if len(raw_data) > expected_raw_size or decompressor.unconsumed_tail:
            invalid()
    except zlib.error as exc:
        raise InvalidImageOutputError() from exc
    if (
        len(raw_data) != expected_raw_size
        or not decompressor.eof
        or decompressor.unused_data
        or any(raw_data[row * (row_bytes + 1)] > 4 for row in range(height))
    ):
        invalid()
    return width, height
