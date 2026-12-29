import hashlib
import json
import logging
import re
import shutil
import subprocess
import tempfile
from datetime import timedelta
from pathlib import Path, PurePosixPath

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files import File
from django.core.files.storage import storages
from django.db import IntegrityError, connections, transaction
from django.db.models import Q
from django.utils import timezone

from projects.models import Scene, VideoProject
from projects.story_ingestion import StoryImportError, extract_story
from .models import (
    AssetDeletionRequest,
    AudioAsset,
    ExportedVideo,
    GeneratedClip,
    MediaAsset,
    SceneAsset,
    SubtitleTrack,
    _ASSET_VERIFICATION_WRITE,
    _ASSET_PUBLICATION_WRITE,
    asset_upload_to,
    validate_verified_asset,
)


logger = logging.getLogger(__name__)

UPLOAD_DB_ALIAS = "default"

UPLOAD_KIND_MAX_BYTES = {
    MediaAsset.Kind.IMAGE: 25 * 1024 * 1024,
    MediaAsset.Kind.VIDEO: 256 * 1024 * 1024,
    MediaAsset.Kind.AUDIO: 128 * 1024 * 1024,
    MediaAsset.Kind.SUBTITLE: 5 * 1024 * 1024,
    MediaAsset.Kind.DOCUMENT: 10 * 1024 * 1024,
}


class UploadTransactionBoundaryError(RuntimeError):
    """Raised when an upload starts inside a caller-owned database transaction."""


def _assert_upload_transaction_boundary():
    if connections[UPLOAD_DB_ALIAS].in_atomic_block:
        raise UploadTransactionBoundaryError(
            "create_quarantined_upload() must be called outside an existing "
            "atomic transaction."
        )


VERIFIED_MIME_TYPES = {
    MediaAsset.Kind.IMAGE: {"image/jpeg", "image/png", "image/webp"},
    MediaAsset.Kind.VIDEO: {
        "video/mp4",
        "video/quicktime",
        "video/webm",
        "video/x-matroska",
    },
    MediaAsset.Kind.AUDIO: {
        "audio/mpeg",
        "audio/wav",
        "audio/ogg",
        "audio/flac",
        "audio/mp4",
        "audio/x-m4a",
    },
    MediaAsset.Kind.SUBTITLE: {"text/vtt", "application/x-subrip"},
    MediaAsset.Kind.DOCUMENT: {
        "text/plain",
        "application/epub+zip",
        "application/pdf",
        "application/vnd.comicbook+zip",
    },
}


def _upload_request_hash(project_id, actor, uploaded_file, kind, filename):
    digest = hashlib.sha256()
    digest.update(f"{project_id}\0{actor.pk}\0{kind}\0{filename}\0".encode())
    if hasattr(uploaded_file, "seek"):
        uploaded_file.seek(0)
    if hasattr(uploaded_file, "chunks"):
        for chunk in uploaded_file.chunks():
            digest.update(chunk)
    else:
        while True:
            chunk = uploaded_file.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    if hasattr(uploaded_file, "seek"):
        uploaded_file.seek(0)
    return digest.hexdigest()


def create_quarantined_upload(
    project_id,
    actor,
    uploaded_file,
    kind,
    *,
    idempotency_key=None,
):
    _assert_upload_transaction_boundary()
    idempotency_key = (idempotency_key or "").strip()
    if idempotency_key and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", idempotency_key) is None:
        raise ValidationError({"Idempotency-Key": "Invalid idempotency key."})
    asset = None
    storage_key = None
    storage_write_started = False
    raw_name = str(getattr(uploaded_file, "name", "")).replace("\\", "/")
    filename = raw_name.rsplit("/", 1)[-1].strip()[:255]
    request_hash = (
        _upload_request_hash(project_id, actor, uploaded_file, kind, filename)
        if idempotency_key
        else ""
    )
    try:
        try:
            with transaction.atomic(using=UPLOAD_DB_ALIAS):
                if idempotency_key:
                    existing = (
                        MediaAsset.objects.using(UPLOAD_DB_ALIAS)
                        .filter(
                            project_id=project_id,
                            uploaded_by=actor,
                            upload_idempotency_key=idempotency_key,
                        )
                        .first()
                    )
                    if existing is not None:
                        if existing.upload_request_hash != request_hash:
                            raise ValidationError(
                                {"Idempotency-Key": "Key has already been used for a different upload."}
                            )
                        existing._upload_replay = True
                        return existing

                project = (
                    VideoProject.objects.using(UPLOAD_DB_ALIAS)
                    .select_for_update()
                    .get(pk=project_id)
                )
                if project.owner_id != actor.pk:
                    raise PermissionDenied("You do not own this project.")
                now = timezone.now()
                if project.deleted_at is not None or (
                    project.retention_until is not None and project.retention_until <= now
                ):
                    raise ValidationError(
                        "Uploads are not allowed for deleted or expired projects."
                    )
                if project.status == VideoProject.Status.ARCHIVED:
                    raise ValidationError("Uploads are not allowed for archived projects.")
                if project.status not in {
                    VideoProject.Status.DRAFT,
                    VideoProject.Status.ACTIVE,
                }:
                    raise ValidationError("Uploads are not allowed for this project status.")
                if kind not in VERIFIED_MIME_TYPES:
                    raise ValidationError({"kind": "Unsupported media type."})

                size_bytes = getattr(uploaded_file, "size", 0)
                effective_limit = min(
                    UPLOAD_KIND_MAX_BYTES[kind],
                    settings.VISIONFORGE_MAX_ASSET_BYTES,
                )
                if not size_bytes or size_bytes > effective_limit:
                    raise ValidationError(
                        {"file": "Upload is empty or exceeds the size limit."}
                    )
                if not filename or any(ord(char) < 32 for char in filename):
                    raise ValidationError({"file": "Invalid uploaded filename."})
                uploaded_file.name = filename

                asset = MediaAsset(
                    project=project,
                    uploaded_by=actor,
                    file=uploaded_file,
                    original_filename=filename[:255],
                    kind=kind,
                    origin=MediaAsset.Origin.UPLOAD,
                    status=MediaAsset.Status.QUARANTINED,
                    size_bytes=size_bytes,
                    claimed_mime_type=getattr(uploaded_file, "content_type", "")[:120],
                    upload_idempotency_key=idempotency_key,
                    upload_request_hash=request_hash,
                )
                asset.full_clean()
                storage_write_started = True
                generated_name = asset.file.field.generate_filename(asset, filename)
                storage = asset.file.storage
                candidate_existed = storage.exists(generated_name)
                try:
                    asset.file.save(filename, uploaded_file, save=False)
                    storage_key = asset.file.name
                except Exception:
                    if not candidate_existed and storage.exists(generated_name):
                        storage_key = generated_name
                    raise
                asset.save(using=UPLOAD_DB_ALIAS)
            return asset
        except IntegrityError:
            if asset is not None and storage_key:
                _cleanup_failed_upload(asset, storage_key)
            if idempotency_key:
                existing = MediaAsset.objects.using(UPLOAD_DB_ALIAS).filter(
                    project_id=project_id,
                    uploaded_by=actor,
                    upload_idempotency_key=idempotency_key,
                ).first()
                if existing is not None:
                    if existing.upload_request_hash != request_hash:
                        raise ValidationError(
                            {"Idempotency-Key": "Key has already been used for a different upload."}
                        )
                    existing._upload_replay = True
                    return existing
            raise
    except Exception as error:
        if asset is not None and storage_key:
            _cleanup_failed_upload(asset, storage_key)
        elif storage_write_started:
            logger.error(
                "Could not safely clean up a failed media upload because storage "
                "did not return its key (asset_id=%s, error_type=%s).",
                asset.pk if asset is not None else "unknown",
                type(error).__name__,
            )
        raise


def persist_generated_asset(
    project_id,
    actor,
    uploaded_file,
    kind,
    *,
    correlation_key="",
):
    """Persist a local inference output through QUARANTINED -> READY -> PUBLISHED."""
    _assert_upload_transaction_boundary()
    if correlation_key:
        existing = MediaAsset.objects.filter(
            project_id=project_id,
            uploaded_by=actor,
            upload_idempotency_key=correlation_key,
        ).first()
        if existing is not None:
            if existing.status == MediaAsset.Status.QUARANTINED:
                existing = inspect_quarantined_asset(existing.pk)
            if existing.status == MediaAsset.Status.READY:
                return publish_ready_asset(existing.pk)
            if existing.status == MediaAsset.Status.PUBLISHED:
                return existing
            raise ValidationError(
                f"Correlated generated asset {existing.pk} is in non-recoverable state {existing.status}."
            )

    asset = None
    storage_key = None
    storage_write_started = False
    raw_name = str(getattr(uploaded_file, "name", "")).replace("\\", "/")
    filename = raw_name.rsplit("/", 1)[-1].strip()[:255]
    try:
        try:
            with transaction.atomic(using=UPLOAD_DB_ALIAS):
                project = (
                    VideoProject.objects.using(UPLOAD_DB_ALIAS)
                    .select_for_update()
                    .get(pk=project_id)
                )
                if project.deleted_at is not None:
                    raise ValidationError("Generated outputs cannot be saved to deleted projects.")
                if kind not in VERIFIED_MIME_TYPES:
                    raise ValidationError({"kind": "Unsupported media type."})
                size_bytes = getattr(uploaded_file, "size", 0)
                effective_limit = min(
                    UPLOAD_KIND_MAX_BYTES[kind],
                    settings.VISIONFORGE_MAX_ASSET_BYTES,
                )
                if not size_bytes or size_bytes > effective_limit:
                    raise ValidationError({"file": "Generated output is empty or exceeds size limit."})
                if not filename or any(ord(char) < 32 for char in filename):
                    raise ValidationError({"file": "Invalid generated filename."})
                uploaded_file.name = filename

                asset = MediaAsset(
                    project=project,
                    uploaded_by=actor,
                    file=uploaded_file,
                    original_filename=filename[:255],
                    kind=kind,
                    origin=MediaAsset.Origin.GENERATED,
                    status=MediaAsset.Status.QUARANTINED,
                    size_bytes=size_bytes,
                    claimed_mime_type=getattr(uploaded_file, "content_type", "")[:120],
                    upload_idempotency_key=correlation_key,
                )
                asset.full_clean()
                generated_name = asset.file.field.generate_filename(asset, filename)
                storage = asset.file.storage
                candidate_existed = storage.exists(generated_name)
                if correlation_key and candidate_existed:
                    asset.file = generated_name
                else:
                    storage_write_started = True
                    try:
                        asset.file.save(filename, uploaded_file, save=False)
                        if correlation_key:
                            if asset.file.name != generated_name:
                                raise ValidationError(
                                    "Correlated generated storage key could not be allocated safely."
                                )
                        else:
                            storage_key = asset.file.name
                    except Exception:
                        if (
                            not correlation_key
                            and not candidate_existed
                            and storage.exists(generated_name)
                        ):
                            storage_key = generated_name
                        raise
                asset.save(using=UPLOAD_DB_ALIAS)
        except IntegrityError:
            if asset is not None and storage_key:
                _cleanup_failed_upload(asset, storage_key)
            if correlation_key:
                existing = MediaAsset.objects.filter(
                    project_id=project_id,
                    uploaded_by=actor,
                    upload_idempotency_key=correlation_key,
                ).first()
                if existing is not None:
                    if existing.status == MediaAsset.Status.QUARANTINED:
                        existing = inspect_quarantined_asset(existing.pk)
                    if existing.status == MediaAsset.Status.READY:
                        return publish_ready_asset(existing.pk)
                    if existing.status == MediaAsset.Status.PUBLISHED:
                        return existing
            raise
    except Exception as error:
        if asset is not None and storage_key:
            _cleanup_failed_upload(asset, storage_key)
        elif storage_write_started:
            logger.error(
                "Could not safely clean up failed generated media (asset_id=%s, error_type=%s).",
                asset.pk if asset is not None else "unknown",
                type(error).__name__,
            )
        raise

    verified = inspect_quarantined_asset(asset.pk)
    return publish_ready_asset(verified.pk)


def _cleanup_failed_upload(asset, storage_key):
    project_prefix = f"{asset.project_id}/"
    normalized_key = str(storage_key).replace("\\", "/")
    if (
        not normalized_key.startswith(project_prefix)
        or ".." in PurePosixPath(normalized_key).parts
        or PurePosixPath(normalized_key).is_absolute()
    ):
        logger.error(
            "Skipped failed-upload cleanup because the storage key is outside "
            "the generated project namespace (asset_id=%s).",
            asset.pk,
        )
        return
    try:
        if (
            MediaAsset.objects.using(UPLOAD_DB_ALIAS)
            .filter(Q(file=storage_key) | Q(published_file=storage_key))
            .exists()
        ):
            logger.warning(
                "Skipped failed-upload cleanup because a media asset references "
                "the storage key (asset_id=%s).",
                asset.pk,
            )
            return
    except Exception as error:
        logger.error(
            "Skipped failed-upload cleanup because persistence could not be "
            "checked (asset_id=%s, error_type=%s).",
            asset.pk,
            type(error).__name__,
        )
        return

    try:
        storage = asset.file.storage
        if storage.exists(storage_key):
            storage.delete(storage_key)
            if storage.exists(storage_key):
                raise OSError("Storage backend did not remove the uploaded file.")
    except Exception as error:
        logger.error(
            "Failed to clean up an unpersisted media upload "
            "(asset_id=%s, error_type=%s).",
            asset.pk,
            type(error).__name__,
        )


@transaction.atomic
def attach_scene_asset(
    scene_id,
    asset_id,
    actor,
    *,
    role,
    position=0,
    trim_start_ms=0,
    trim_end_ms=None,
    offset_ms=0,
    gain_db=0,
):
    scene = Scene.objects.select_related("storyboard__project").get(pk=scene_id)
    if scene.storyboard.project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this project's scene.")
    asset = MediaAsset.objects.select_for_update().get(pk=asset_id)
    if asset.project_id != scene.storyboard.project_id:
        raise ValidationError(
            {"asset": "The asset and scene must belong to the same project."}
        )
    validate_verified_asset(asset, "asset")
    return SceneAsset.objects.create(
        scene=scene,
        asset=asset,
        role=role,
        position=position,
        trim_start_ms=trim_start_ms,
        trim_end_ms=trim_end_ms,
        offset_ms=offset_ms,
        gain_db=gain_db,
    )


@transaction.atomic
def attach_subtitle_sidecar(track_id, asset_id, actor):
    track = SubtitleTrack.objects.select_for_update().select_related("project").get(
        pk=track_id
    )
    if track.project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this project's subtitle track.")
    asset = MediaAsset.objects.select_for_update().get(pk=asset_id)
    if asset.project_id != track.project_id:
        raise ValidationError(
            {"sidecar_asset": "The subtitle file must belong to this project."}
        )
    validate_verified_asset(asset, "sidecar_asset")
    track.sidecar_asset = asset
    track.save()
    return track


def inspect_quarantined_asset(asset_id):
    asset = MediaAsset.objects.get(pk=asset_id)
    if asset.status != MediaAsset.Status.QUARANTINED:
        raise ValidationError("Only quarantined assets can be verified.")
    if not asset.file or not asset.file.storage.exists(asset.file.name):
        raise ValidationError("Stored media is missing; verification cannot complete.")
    if asset.kind == MediaAsset.Kind.SUBTITLE:
        detected_mime_type, sha256, metadata = _inspect_subtitle(asset)
    elif asset.kind == MediaAsset.Kind.DOCUMENT:
        detected_mime_type, sha256, metadata = _inspect_document(asset)
    else:
        detected_mime_type, sha256, metadata = _inspect_with_ffprobe(asset)
    return _mark_asset_verified(
        asset.pk,
        detected_mime_type=detected_mime_type,
        sha256=sha256,
        metadata=metadata,
    )


def _inspect_document(asset):
    if asset.size_bytes > 10 * 1024 * 1024:
        raise ValidationError("Story documents may not exceed 10 MiB.")
    with asset.file.open("rb") as source:
        content = source.read(asset.size_bytes + 1)
    if len(content) != asset.size_bytes:
        raise ValidationError("Stored document size does not match its metadata.")
    try:
        extracted = extract_story(
            asset.original_filename,
            content,
            include_page_bytes=False,
        )
    except StoryImportError as exc:
        raise ValidationError(
            "The stored document failed format validation."
        ) from exc
    mime_types = {
        "text": "text/plain",
        "epub": "application/epub+zip",
        "pdf": "application/pdf",
        "cbz": "application/vnd.comicbook+zip",
    }
    return (
        mime_types[extracted.source_type],
        hashlib.sha256(content).hexdigest(),
        {
            "source_format": extracted.source_type,
            "provenance_entry_count": len(extracted.provenance),
            "page_count": len(extracted.pages) or None,
            "ocr_required": extracted.requires_ocr,
        },
    )


def _inspect_subtitle(asset):
    if asset.size_bytes > 5 * 1024 * 1024:
        raise ValidationError("Subtitle files may not exceed 5 MiB.")
    with asset.file.open("rb") as media_file:
        content = media_file.read(asset.size_bytes + 1)
    if len(content) != asset.size_bytes:
        raise ValidationError("Stored subtitle size does not match its metadata.")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError("Subtitle files must be valid UTF-8.") from exc

    extension = PurePosixPath(asset.file.name).suffix.lower()
    if extension == ".vtt" and text.lstrip().startswith("WEBVTT"):
        mime_type = "text/vtt"
    elif extension == ".srt" and re.search(
        r"(?m)^\s*\d+\s*\r?\n\d{2}:\d{2}:\d{2}[,.]\d{3}\s+-->",
        text,
    ):
        mime_type = "application/x-subrip"
    else:
        raise ValidationError("Subtitle content does not match its file type.")
    return mime_type, hashlib.sha256(content).hexdigest(), {
        "cue_count": len(re.findall(r"(?m)^\s*\d+\s*$", text)),
    }


def _inspect_with_ffprobe(asset):
    executable = shutil.which(getattr(settings, "FFPROBE_BINARY", "ffprobe"))
    if executable is None:
        raise ValidationError("FFprobe is required to verify this media asset.")

    digest = hashlib.sha256()
    total_bytes = 0
    with tempfile.TemporaryDirectory(prefix="visionforge-verify-") as temp_dir:
        suffix = PurePosixPath(asset.file.name).suffix.lower()
        temp_path = Path(temp_dir) / f"source{suffix}"
        with asset.file.open("rb") as source, temp_path.open("wb") as target:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > settings.VISIONFORGE_MAX_ASSET_BYTES:
                    raise ValidationError("Stored media exceeds the upload limit.")
                digest.update(chunk)
                target.write(chunk)
        if total_bytes != asset.size_bytes:
            raise ValidationError("Stored media size does not match its metadata.")

        command = [
            executable,
            "-v",
            "error",
            "-protocol_whitelist",
            "file,pipe",
            "-show_entries",
            "format=format_name,duration:stream=codec_type,codec_name,width,height,sample_rate,channels",
            "-of",
            "json",
            str(temp_path),
        ]
        try:
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=20,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValidationError("Media inspection exceeded its time limit.") from exc
        if result.returncode != 0:
            raise ValidationError("FFprobe could not verify the media file.")
        try:
            probe = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise ValidationError("FFprobe returned invalid inspection data.") from exc

    mime_type = _verified_mime_type(asset, probe)
    streams = [
        {
            key: stream[key]
            for key in ("codec_type", "codec_name", "width", "height", "sample_rate", "channels")
            if key in stream
        }
        for stream in probe.get("streams", [])
    ]
    duration = probe.get("format", {}).get("duration")
    metadata = {"streams": streams}
    if duration is not None:
        try:
            duration_ms = round(float(duration) * 1000)
        except (TypeError, ValueError) as exc:
            raise ValidationError("FFprobe returned an invalid duration.") from exc
        if duration_ms < 0:
            raise ValidationError("Media duration cannot be negative.")
        metadata["duration_ms"] = duration_ms
    return mime_type, digest.hexdigest(), metadata


def _verified_mime_type(asset, probe):
    extension = PurePosixPath(asset.file.name).suffix.lower()
    format_names = set(
        probe.get("format", {}).get("format_name", "").lower().split(",")
    )
    stream_types = {
        stream.get("codec_type") for stream in probe.get("streams", [])
    }
    if asset.kind in {MediaAsset.Kind.IMAGE, MediaAsset.Kind.VIDEO}:
        if "video" not in stream_types:
            raise ValidationError("The file contains no video/image stream.")
    elif asset.kind == MediaAsset.Kind.AUDIO and "audio" not in stream_types:
        raise ValidationError("The file contains no audio stream.")

    image_formats = {
        ".jpg": ("jpeg", "image2"),
        ".jpeg": ("jpeg", "image2"),
        ".png": ("png",),
        ".webp": ("webp",),
    }
    if asset.kind == MediaAsset.Kind.IMAGE:
        supported = image_formats.get(extension, ())
        if not supported or not any(
            name.startswith(supported) for name in format_names
        ):
            raise ValidationError("Image content does not match its file extension.")
        return {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
        }[extension]

    if asset.kind == MediaAsset.Kind.VIDEO:
        if extension in {".mp4", ".mov"} and format_names.intersection(
            {"mov", "mp4", "m4a", "3gp", "3g2", "mj2"}
        ):
            return "video/mp4" if extension == ".mp4" else "video/quicktime"
        if extension == ".webm" and "webm" in format_names:
            return "video/webm"
        if extension == ".mkv" and "matroska" in format_names:
            return "video/x-matroska"
        raise ValidationError("Video content does not match its file extension.")

    audio_formats = {
        ".mp3": ("mp3", "mp3float"),
        ".wav": ("wav",),
        ".ogg": ("ogg",),
        ".flac": ("flac",),
        ".m4a": ("mov", "mp4", "m4a"),
    }
    supported = audio_formats.get(extension, ())
    if not supported or not format_names.intersection(supported):
        raise ValidationError("Audio content does not match its file extension.")
    return {
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".ogg": "audio/ogg",
        ".flac": "audio/flac",
        ".m4a": "audio/mp4",
    }[extension]


@transaction.atomic
def _mark_asset_verified(
    asset_id,
    *,
    detected_mime_type,
    sha256,
    metadata,
):
    asset = MediaAsset.objects.select_for_update().get(pk=asset_id)
    if asset.status != MediaAsset.Status.QUARANTINED:
        raise ValidationError("Only quarantined assets can be verified.")
    if detected_mime_type not in VERIFIED_MIME_TYPES[asset.kind]:
        raise ValidationError(
            {"detected_mime_type": "Detected content type does not match the asset kind."}
        )
    if not re.fullmatch(r"[a-fA-F0-9]{64}", sha256):
        raise ValidationError({"sha256": "A verified SHA-256 digest is required."})
    if not isinstance(metadata, dict):
        raise ValidationError({"metadata": "Verified metadata must be an object."})

    asset.verified_mime_type = detected_mime_type
    asset.sha256 = sha256.lower()
    asset.metadata = metadata
    asset.status = MediaAsset.Status.READY
    asset.verified_at = timezone.now()
    token = _ASSET_VERIFICATION_WRITE.set(True)
    try:
        asset.save(
            update_fields=[
                "verified_mime_type",
                "sha256",
                "metadata",
                "status",
                "verified_at",
                "updated_at",
            ]
        )
    finally:
        _ASSET_VERIFICATION_WRITE.reset(token)
    return asset


@transaction.atomic
def publish_ready_asset(asset_id):
    asset = MediaAsset.objects.select_for_update().get(pk=asset_id)
    if asset.status != MediaAsset.Status.READY:
        raise ValidationError("Only ready assets can be published.")
    if not asset.file or not asset.file.storage.exists(asset.file.name):
        raise ValidationError("Source media is missing; publication cannot complete.")

    storage = asset.file.storage
    if not asset.sha256:
        raise ValidationError(
            "A verified SHA-256 digest is required before publication."
        )
    digest = hashlib.sha256()
    with asset.file.open("rb") as source:
        while True:
            chunk = source.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    if digest.hexdigest() != asset.sha256:
        raise ValidationError(
            "Source media integrity check failed; publication cannot complete."
        )

    suffix = PurePosixPath(asset.file.name).suffix.lower()
    published_key = f"published/{asset.project_id}/{asset.pk.hex}{suffix}"
    if storage.exists(published_key):
        published_digest = hashlib.sha256()
        with storage.open(published_key, "rb") as existing_published:
            while True:
                chunk = existing_published.read(1024 * 1024)
                if not chunk:
                    break
                published_digest.update(chunk)
        if published_digest.hexdigest() != asset.sha256:
            raise ValidationError(
                "An existing publication conflicts with the verified source."
            )
    else:
        with asset.file.open("rb") as source:
            saved_key = storage.save(published_key, File(source))
        if saved_key != published_key:
            raise ValidationError(
                "Published storage key could not be allocated safely."
            )

    asset.published_file.name = published_key
    asset.status = MediaAsset.Status.PUBLISHED
    asset.published_at = timezone.now()
    token = _ASSET_PUBLICATION_WRITE.set(True)
    try:
        asset.save(
            update_fields=[
                "published_file",
                "status",
                "published_at",
                "updated_at",
            ]
        )
    finally:
        _ASSET_PUBLICATION_WRITE.reset(token)
    return asset


@transaction.atomic
def request_asset_deletion(asset_id, actor, *, available_after=None):
    asset = MediaAsset.objects.select_for_update().get(pk=asset_id)
    if asset.project.owner_id != actor.pk:
        raise PermissionDenied("You do not own this project's asset.")
    if asset.status in {
        MediaAsset.Status.DELETED,
        MediaAsset.Status.DELETION_PENDING,
    }:
        raise ValidationError("Asset deletion has already been requested.")
    if hasattr(asset, "generated_clip") or hasattr(asset, "exported_video"):
        raise ValidationError(
            "Generated outputs must be removed through project retention cleanup."
        )
    if asset.scene_links.exists() or hasattr(asset, "audio_details") or hasattr(
        asset, "subtitle_track"
    ):
        raise ValidationError(
            "Detach this asset from scenes, audio, or subtitles before deleting it."
        )

    if not asset.file and not asset.published_file:
        asset.status = MediaAsset.Status.DELETED
        asset.deleted_at = timezone.now()
        asset.save(update_fields=["status", "deleted_at", "updated_at"])
        return None

    due_at = available_after or timezone.now()
    request = None
    for storage_key in [
        key for key in (asset.file.name, asset.published_file.name) if key
    ]:
        request, _ = AssetDeletionRequest.objects.get_or_create(
            storage_alias="default",
            storage_key=storage_key,
            status=AssetDeletionRequest.Status.PENDING,
            defaults={
                "asset": asset,
                "requested_by": actor,
                "available_after": due_at,
            },
        )
    asset.status = MediaAsset.Status.DELETION_PENDING
    asset.save(update_fields=["status", "updated_at"])
    return request


def process_asset_deletion(request_id):
    now = timezone.now()
    with transaction.atomic():
        request = AssetDeletionRequest.objects.select_for_update().get(pk=request_id)
        if request.status == AssetDeletionRequest.Status.COMPLETED:
            return request
        if request.available_after > now:
            raise ValidationError("Asset is still within its retention period.")
        if request.storage_alias != "default":
            raise ValidationError("Unsupported storage backend for deletion.")
        if (
            request.status == AssetDeletionRequest.Status.PROCESSING
            and request.updated_at > now - timedelta(minutes=5)
        ):
            raise ValidationError("Asset deletion is already being processed.")

        request.status = AssetDeletionRequest.Status.PROCESSING
        request.attempts += 1
        request.save(update_fields=["status", "attempts", "updated_at"])
    storage = storages[request.storage_alias]
    try:
        storage.delete(request.storage_key)
        if storage.exists(request.storage_key):
            raise OSError("Storage file still exists after deletion.")
    except Exception:
        with transaction.atomic():
            request = AssetDeletionRequest.objects.select_for_update().get(
                pk=request_id
            )
            request.status = AssetDeletionRequest.Status.FAILED
            request.last_error_code = "storage_delete_failed"
            request.save(
                update_fields=["status", "last_error_code", "updated_at"]
            )
        raise

    with transaction.atomic():
        request = AssetDeletionRequest.objects.select_for_update().get(pk=request_id)
        request.status = AssetDeletionRequest.Status.COMPLETED
        request.completed_at = timezone.now()
        request.last_error_code = ""
        request.save(
            update_fields=[
                "status",
                "completed_at",
                "last_error_code",
                "updated_at",
            ]
        )
        if request.asset_id:
            asset = MediaAsset.objects.select_for_update().get(pk=request.asset_id)
            update_fields = ["updated_at"]
            if asset.file and asset.file.name == request.storage_key:
                asset.file = ""
                update_fields.append("file")
            if asset.published_file and asset.published_file.name == request.storage_key:
                asset.published_file = ""
                update_fields.append("published_file")
            if not asset.file and not asset.published_file:
                asset.status = MediaAsset.Status.DELETED
                asset.deleted_at = request.completed_at
                update_fields.extend(["status", "deleted_at"])
            asset.save(update_fields=update_fields)
    return request


@transaction.atomic
def purge_expired_project(project_id, *, now=None):
    now = now or timezone.now()
    project = VideoProject.objects.select_for_update().get(pk=project_id)
    if project.deleted_at is None or project.retention_until is None:
        raise ValidationError("Project has not been scheduled for deletion.")
    if project.retention_until > now:
        raise ValidationError("Project is still within its retention period.")

    for asset in project.media_assets.select_for_update():
        for storage_key in [
            key for key in (asset.file.name, asset.published_file.name) if key
        ]:
            AssetDeletionRequest.objects.get_or_create(
                storage_alias="default",
                storage_key=storage_key,
                status=AssetDeletionRequest.Status.PENDING,
                defaults={
                    "asset": asset,
                    "available_after": now,
                },
            )
    project.delete(allow_purge=True)
    return project_id


def process_due_asset_deletions(limit=100):
    if type(limit) is not int or limit < 1:
        raise ValidationError({"limit": "Limit must be a positive integer."})
    now = timezone.now()
    request_ids = list(
        AssetDeletionRequest.objects.filter(
            Q(
                status__in=[
                    AssetDeletionRequest.Status.PENDING,
                    AssetDeletionRequest.Status.FAILED,
                ]
            )
            | Q(
                status=AssetDeletionRequest.Status.PROCESSING,
                updated_at__lt=now - timedelta(minutes=5),
            ),
            available_after__lte=now,
        )
        .order_by("created_at")
        .values_list("pk", flat=True)[:limit]
    )
    completed = 0
    for request_id in request_ids:
        try:
            process_asset_deletion(request_id)
            completed += 1
        except Exception:
            continue
    return completed
