import time
from pathlib import Path
from types import SimpleNamespace

from django.core.management.base import BaseCommand, CommandError

from inference.adapters import StableDiffusionCppImageAdapter
from inference.local_image_runtime import (
    diagnose_local_image_runtime,
    local_image_generation_limits,
)


class Command(BaseCommand):
    requires_system_checks = []
    help = (
        "Check the configured local image runtime without accessing the database. "
        "Use --smoke-test to explicitly generate one image."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--smoke-test",
            action="store_true",
            help="Generate exactly one 512x512 image after a successful runtime check.",
        )
        parser.add_argument("--prompt", help="Prompt required for --smoke-test.")
        parser.add_argument(
            "--output",
            type=Path,
            help="New .png output path required for --smoke-test; existing files are not overwritten.",
        )

    def handle(self, *args, **options):
        smoke_test = options["smoke_test"]
        prompt = options["prompt"]
        output_path = options["output"]
        if not smoke_test and (prompt is not None or output_path is not None):
            raise CommandError("--prompt and --output are only valid with --smoke-test.")
        if smoke_test:
            if not isinstance(prompt, str) or not prompt.strip():
                raise CommandError("--smoke-test requires a non-empty --prompt.")
            if output_path is None:
                raise CommandError("--smoke-test requires --output.")
            output_path = output_path.expanduser().absolute()
            if output_path.suffix.lower() != ".png":
                raise CommandError("--output must use the .png extension.")
            if output_path.exists():
                raise CommandError("The smoke-test output already exists; refusing to overwrite it.")

        diagnostic = diagnose_local_image_runtime()
        self.stdout.write(
            f"Runtime diagnostic: {diagnostic.code} (backend={diagnostic.backend or 'unknown'})."
        )
        if not diagnostic.ready:
            raise CommandError(diagnostic.message)
        if diagnostic.model_size_bytes is not None:
            self.stdout.write(f"Model size: {diagnostic.model_size_bytes} bytes.")
        if not smoke_test:
            self.stdout.write("Local image runtime is ready.")
            return
        if diagnostic.backend != "cpu":
            raise CommandError(
                "The smoke test requires the validated CPU backend; GPU inference is unvalidated."
            )

        dimension = min(512, local_image_generation_limits()[0])
        details = SimpleNamespace(
            mode="image_generation",
            provider_model=SimpleNamespace(
                model_version=SimpleNamespace(minimum_vram_mb=None)
            ),
            prompt_revision=SimpleNamespace(
                positive_text=prompt,
                negative_text="",
                parameters={},
            ),
            settings_snapshot={
                "width": dimension,
                "height": dimension,
                "steps": 1,
                "guidance_scale": 1,
                "num_outputs": 1,
            },
        )
        started = time.monotonic()
        result = StableDiffusionCppImageAdapter().execute(
            job=None,
            details=details,
        )
        duration_seconds = time.monotonic() - started

        output_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with output_path.open("xb") as output_file:
                output_file.write(result.file_bytes)
        except FileExistsError as exc:
            raise CommandError(
                "The smoke-test output appeared during generation; refusing to overwrite it."
            ) from exc
        except OSError as exc:
            try:
                if output_path.is_file() and output_path.stat().st_size == 0:
                    output_path.unlink()
            except OSError:
                pass
            raise CommandError("Could not save the smoke-test PNG.") from exc

        self.stdout.write(
            self.style.SUCCESS(
                f"Generated one {result.width}x{result.height} PNG "
                f"({len(result.file_bytes)} bytes) in {duration_seconds:.2f}s: {output_path}"
            )
        )
