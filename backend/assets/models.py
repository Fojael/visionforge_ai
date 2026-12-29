from contextvars import ContextVar
import hashlib
import re
import uuid
from pathlib import PurePosixPath, PureWindowsPath

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q

from common.models import (
    ProtectedWriteQuerySet,
    UUIDTimestampedModel,
    validate_json_object,
)

_ASSET_VERIFICATION_WRITE = ContextVar(
    "_asset_verification_write",
    default=False,
)
_ASSET_PUBLICATION_WRITE = ContextVar(
    "_asset_publication_write",
    default=False,
)
_ASSET_VERIFICATION_FIELDS = frozenset(
    {
        "file",
        "original_filename",
        "kind",
        "size_bytes",
        "claimed_mime_type",
        "verified_mime_type",
        "sha256",
        "metadata",
        "metadata_schema_version",
        "verified_at",
    }
)


def validate_verified_asset(asset, field_name="asset"):
    if asset.status not in {MediaAsset.Status.READY, MediaAsset.Status.PUBLISHED}:
        raise ValidationError({field_name: "Only verified assets can be attached."})


class MediaAssetQuerySet(ProtectedWriteQuerySet):
    protected_update_fields = (
        frozenset(
            {
                "project",
                "project_id",
                "uploaded_by",
                "uploaded_by_id",
                "status",
                "published_file",
                "published_at",
                "upload_idempotency_key",
                "upload_request_hash",
            }
        )
        | _ASSET_VERIFICATION_FIELDS
    )
    protected_update_message = (
        "Asset ownership, lifecycle, content, and verification fields cannot be "
        "modified via bulk update."
    )

    def bulk_create(self, objs, *args, **kwargs):
        update_conflicts = kwargs.get(
            "update_conflicts",
            args[2] if len(args) > 2 else False,
        )
        update_fields = kwargs.get(
            "update_fields",
            args[3] if len(args) > 3 else None,
        )
        if update_conflicts and update_fields:
            if self.protected_update_fields.intersection(update_fields):
                raise ValidationError(self.protected_update_message)
        return super().bulk_create(objs, *args, **kwargs)


class SceneAssetQuerySet(ProtectedWriteQuerySet):
    protected_update_fields = frozenset(
        {"scene", "scene_id", "asset", "asset_id"}
    )
    protected_update_message = (
        "Scene asset links cannot be modified via bulk update."
    )


class GeneratedClipQuerySet(ProtectedWriteQuerySet):
    protected_update_fields = frozenset(
        {
            "generation_job",
            "generation_job_id",
            "scene",
            "scene_id",
            "asset",
            "asset_id",
            "is_selected",
            "review_status",
            "reviewed_at",
            "reviewed_by",
            "reviewed_by_id",
        }
    )
    protected_update_message = (
        "Generated clip relationships cannot be modified via bulk update."
    )


class AudioAssetQuerySet(ProtectedWriteQuerySet):
    protected_update_fields = frozenset(
        {"asset", "asset_id", "generation_job", "generation_job_id"}
    )
    protected_update_message = (
        "Audio asset relationships cannot be modified via bulk update."
    )


class SubtitleTrackQuerySet(ProtectedWriteQuerySet):
    protected_update_fields = frozenset(
        {
            "project",
            "project_id",
            "scene",
            "scene_id",
            "sidecar_asset",
            "sidecar_asset_id",
        }
    )
    protected_update_message = (
        "Subtitle track relationships cannot be modified via bulk update."
    )


class ExportedVideoQuerySet(ProtectedWriteQuerySet):
    protected_update_fields = frozenset(
        {"render_job", "render_job_id", "asset", "asset_id"}
    )
    protected_update_message = (
        "Exported video relationships cannot be modified via bulk update."
    )


ALLOWED_EXTENSIONS = {
    "image": {".jpg", ".jpeg", ".png", ".webp"},
    "video": {".mp4", ".mov", ".webm", ".mkv"},
    "audio": {".mp3", ".wav", ".ogg", ".flac", ".m4a"},
    "subtitle": {".srt", ".vtt"},
    "document": {".txt", ".epub", ".pdf", ".cbz"},
}


def asset_upload_to(instance, filename):
    extension = PurePosixPath(filename.replace("\\", "/")).suffix.lower()
    if (
        instance.origin == "generated"
        and instance.upload_idempotency_key
    ):
        identity = (
            f"{instance.project_id}:{instance.uploaded_by_id}:"
            f"{instance.upload_idempotency_key}"
        )
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return f"{instance.project_id}/generated/{digest}{extension}"
    return f"{instance.project_id}/{uuid.uuid4().hex}{extension}"


class MediaAsset(UUIDTimestampedModel):
    objects = MediaAssetQuerySet.as_manager()

    class Kind(models.TextChoices):
        IMAGE = "image", "Image"
        VIDEO = "video", "Video"
        AUDIO = "audio", "Audio"
        SUBTITLE = "subtitle", "Subtitle"
        DOCUMENT = "document", "Document"

    class Origin(models.TextChoices):
        UPLOAD = "upload", "User upload"
        GENERATED = "generated", "AI generated"
        RENDER = "render", "Render output"

    class Status(models.TextChoices):
        QUARANTINED = "quarantined", "Quarantined"
        READY = "ready", "Ready"
        PUBLISHED = "published", "Published"
        REJECTED = "rejected", "Rejected"
        DELETION_PENDING = "deletion_pending", "Deletion pending"
        DELETED = "deleted", "Deleted"

    project = models.ForeignKey(
        "projects.VideoProject",
        on_delete=models.CASCADE,
        related_name="media_assets",
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="media_assets",
    )
    file = models.FileField(
        upload_to=asset_upload_to,
        max_length=512,
        blank=True,
    )
    published_file = models.FileField(
        upload_to="published/",
        max_length=512,
        blank=True,
    )
    original_filename = models.CharField(max_length=255)
    kind = models.CharField(max_length=12, choices=Kind.choices)
    origin = models.CharField(max_length=12, choices=Origin.choices)
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.QUARANTINED,
    )
    size_bytes = models.PositiveBigIntegerField()
    claimed_mime_type = models.CharField(max_length=120, blank=True)
    verified_mime_type = models.CharField(max_length=120, blank=True)
    sha256 = models.CharField(max_length=64, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    metadata_schema_version = models.PositiveSmallIntegerField(default=1)
    verified_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    upload_idempotency_key = models.CharField(max_length=128, blank=True, default="")
    upload_request_hash = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(size_bytes__gt=0),
                name="asset_size_positive_ck",
            ),
            models.UniqueConstraint(
                fields=["project", "uploaded_by", "upload_idempotency_key"],
                condition=~Q(upload_idempotency_key=""),
                name="asset_upload_idempotency_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["project", "kind", "status"],
                name="asset_project_kind_state_idx",
            ),
            models.Index(
                fields=["project", "created_at"],
                name="asset_project_created_idx",
            ),
            models.Index(fields=["sha256"], name="asset_sha256_idx"),
        ]

    def clean(self):
        if not _ASSET_VERIFICATION_WRITE.get() and not _ASSET_PUBLICATION_WRITE.get():
            current = None
            if self.pk and not self._state.adding:
                current = type(self).objects.filter(pk=self.pk).values(
                    "status",
                    *_ASSET_VERIFICATION_FIELDS,
                ).first()

            if self.status == self.Status.READY and (
                self._state.adding
                or current is None
                or current["status"] != self.Status.QUARANTINED
            ):
                raise ValidationError(
                    {"status": "Only the asset verification service can mark assets ready."}
                )
            if self.status == self.Status.PUBLISHED:
                raise ValidationError(
                    {"status": "Only the asset publication service can mark assets published."}
                )

            if current is not None and current["status"] == self.Status.READY:
                changed_fields = [
                    field
                    for field in _ASSET_VERIFICATION_FIELDS
                    if (
                        self.file.name
                        if field == "file"
                        else getattr(self, field)
                    )
                    != current[field]
                ]
                if changed_fields:
                    raise ValidationError(
                        "Verified asset content and metadata cannot be changed directly."
                    )
            if current is not None and current["status"] == self.Status.PUBLISHED:
                changed_fields = [
                    field
                    for field in _ASSET_VERIFICATION_FIELDS
                    if (
                        self.file.name
                        if field == "file"
                        else getattr(self, field)
                    )
                    != current[field]
                ]
                if changed_fields:
                    raise ValidationError(
                        "Published asset content and metadata cannot be changed directly."
                    )

        if self.project_id and self.uploaded_by_id:
            if self.uploaded_by_id != self.project.owner_id:
                raise ValidationError(
                    {"uploaded_by": "The uploader must own this project."}
                )
        suffix = PurePosixPath(self.original_filename.replace("\\", "/")).suffix.lower()
        if suffix not in ALLOWED_EXTENSIONS.get(self.kind, set()):
            raise ValidationError(
                {"original_filename": "File extension is not allowed for this media type."}
            )
        max_size = getattr(settings, "VISIONFORGE_MAX_ASSET_BYTES", 268435456)
        if self.size_bytes > max_size:
            raise ValidationError({"size_bytes": "File exceeds the configured upload limit."})
        if self.status in {self.Status.READY, self.Status.PUBLISHED}:
            if not self.verified_mime_type or not self.sha256:
                raise ValidationError(
                    "Verified assets require verified MIME type and SHA-256 metadata."
                )
        if self.status == self.Status.PUBLISHED:
            if not self.published_file or not self.published_at:
                raise ValidationError(
                    "Published assets require a published file and publication timestamp."
                )
        if self.sha256 and not re.fullmatch(r"[a-fA-F0-9]{64}", self.sha256):
            raise ValidationError({"sha256": "Must be a 64-character SHA-256 digest."})
        if self.file and not self._is_safe_storage_key(self.file.name):
            raise ValidationError({"file": "Storage key must be relative and normalized."})
        if self.published_file and not self._is_safe_storage_key(self.published_file.name):
            raise ValidationError(
                {"published_file": "Published storage key must be relative and normalized."}
            )
        if self.status == self.Status.DELETED and (self.file or self.published_file):
            raise ValidationError({"file": "Deleted assets cannot retain a storage key."})
        validate_json_object(self.metadata, "metadata")
        if self.metadata_schema_version != 1:
            raise ValidationError(
                {"metadata_schema_version": "Unsupported media metadata schema."}
            )

    @staticmethod
    def _is_safe_storage_key(key):
        normalized = key.replace("\\", "/")
        path = PurePosixPath(normalized)
        windows_path = PureWindowsPath(key)
        return (
            bool(normalized)
            and not normalized.startswith("/")
            and not path.is_absolute()
            and not windows_path.is_absolute()
            and ":" not in normalized
            and path.as_posix() == normalized
            and ".." not in path.parts
        )

    def delete(self, *args, **kwargs):
        if self.status != self.Status.DELETED:
            raise ValidationError(
                "Request storage deletion before deleting a media asset."
            )
        return super().delete(*args, **kwargs)


class SceneAsset(UUIDTimestampedModel):
    objects = SceneAssetQuerySet.as_manager()

    class Role(models.TextChoices):
        REFERENCE_IMAGE = "reference_image", "Reference image"
        SOURCE_VIDEO = "source_video", "Source video"
        VOICEOVER = "voiceover", "Voice-over"
        MUSIC = "music", "Music"
        SOUND_EFFECT = "sound_effect", "Sound effect"
        OVERLAY = "overlay", "Overlay"

    scene = models.ForeignKey(
        "projects.Scene",
        on_delete=models.CASCADE,
        related_name="asset_links",
    )
    asset = models.ForeignKey(
        MediaAsset,
        on_delete=models.CASCADE,
        related_name="scene_links",
    )
    role = models.CharField(max_length=24, choices=Role.choices)
    position = models.PositiveIntegerField(default=0)
    trim_start_ms = models.PositiveIntegerField(default=0)
    trim_end_ms = models.PositiveIntegerField(null=True, blank=True)
    offset_ms = models.PositiveIntegerField(default=0)
    gain_db = models.DecimalField(max_digits=6, decimal_places=2, default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["scene", "asset", "role"],
                name="scene_asset_role_uniq",
            ),
            models.CheckConstraint(
                condition=Q(trim_end_ms__isnull=True)
                | Q(trim_end_ms__gt=models.F("trim_start_ms")),
                name="scene_asset_trim_range_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["scene", "role", "position"],
                name="scene_asset_order_idx",
            ),
        ]

    def clean(self):
        if (
            self.scene_id
            and self.asset_id
            and self.scene.storyboard.project_id != self.asset.project_id
        ):
            raise ValidationError(
                {"asset": "The asset and scene must belong to the same project."}
            )
        if self.asset_id:
            validate_verified_asset(self.asset, "asset")

    @transaction.atomic
    def save(self, *args, **kwargs):
        if self.asset_id:
            self.asset = MediaAsset.objects.select_for_update().get(pk=self.asset_id)
        return super().save(*args, **kwargs)


class GeneratedClip(UUIDTimestampedModel):
    objects = GeneratedClipQuerySet.as_manager()

    class ReviewStatus(models.TextChoices):
        PENDING = "pending", "Pending review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    generation_job = models.ForeignKey(
        "generation.GenerationJob",
        on_delete=models.CASCADE,
        related_name="clips",
    )
    scene = models.ForeignKey(
        "projects.Scene",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="generated_clips",
    )
    asset = models.OneToOneField(
        MediaAsset,
        on_delete=models.CASCADE,
        related_name="generated_clip",
    )
    take_number = models.PositiveSmallIntegerField(default=1)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    is_selected = models.BooleanField(default=False)
    review_status = models.CharField(
        max_length=12,
        choices=ReviewStatus.choices,
        default=ReviewStatus.PENDING,
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_generated_clips",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["generation_job", "take_number"],
                name="generated_clip_job_take_uniq",
            ),
            models.UniqueConstraint(
                fields=["scene"],
                condition=Q(scene__isnull=False, is_selected=True),
                name="generated_clip_selected_scene_uniq",
            ),
            models.CheckConstraint(
                condition=Q(take_number__gt=0),
                name="generated_clip_take_positive_ck",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        review_status="pending",
                        reviewed_at__isnull=True,
                        is_selected=False,
                    )
                    | Q(
                        review_status="approved",
                        reviewed_at__isnull=False,
                    )
                    | Q(
                        review_status="rejected",
                        reviewed_at__isnull=False,
                        is_selected=False,
                    )
                ),
                name="generated_clip_review_state_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["scene", "created_at"],
                name="genclip_scene_created_idx",
            ),
        ]

    def clean(self):
        if self.is_selected and self.review_status != self.ReviewStatus.APPROVED:
            raise ValidationError(
                {"is_selected": "Only approved image revisions can be selected."}
            )
        if (
            self.review_status
            in {self.ReviewStatus.APPROVED, self.ReviewStatus.REJECTED}
            and self.reviewed_at is None
        ):
            raise ValidationError(
                {"reviewed_at": "Reviewed images require a review timestamp."}
            )
        if self.asset_id:
            validate_verified_asset(self.asset, "asset")
            expected_kind = (
                MediaAsset.Kind.IMAGE
                if (
                    self.generation_job_id
                    and self.generation_job.mode
                    == self.generation_job.Mode.IMAGE_GENERATION
                )
                else MediaAsset.Kind.VIDEO
            )
            if self.asset.kind != expected_kind:
                raise ValidationError(
                    {"asset": "Generated media kind must match the generation mode."}
                )
            if self.asset.origin != MediaAsset.Origin.GENERATED:
                raise ValidationError(
                    {"asset": "Generated outputs must use generated media assets."}
                )
        if self.scene_id and self.generation_job_id:
            if (
                self.scene.storyboard.project_id
                != self.generation_job.pipeline_job.project_id
            ):
                raise ValidationError(
                    {"scene": "The scene must belong to the generation job's project."}
                )
        if self.asset_id and self.generation_job_id:
            if (
                self.asset.project_id
                != self.generation_job.pipeline_job.project_id
            ):
                raise ValidationError(
                    {"asset": "The clip asset must belong to the job's project."}
                )

    @transaction.atomic
    def save(self, *args, **kwargs):
        if self.asset_id:
            self.asset = MediaAsset.objects.select_for_update().get(pk=self.asset_id)
        return super().save(*args, **kwargs)


class AudioAsset(UUIDTimestampedModel):
    objects = AudioAssetQuerySet.as_manager()
    class AudioKind(models.TextChoices):
        NARRATION = "narration", "AI narration"
        VOICEOVER = "voiceover", "Voice-over"
        MUSIC = "music", "Background music"
        SOUND_EFFECT = "sound_effect", "Sound effect"

    asset = models.OneToOneField(
        MediaAsset,
        on_delete=models.CASCADE,
        related_name="audio_details",
    )
    generation_job = models.ForeignKey(
        "generation.GenerationJob",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audio_assets",
    )
    audio_kind = models.CharField(max_length=16, choices=AudioKind.choices)
    language = models.CharField(max_length=35, blank=True)
    transcript = models.TextField(blank=True)
    license_name = models.CharField(max_length=120, blank=True)
    attribution = models.TextField(blank=True)
    voice_provider = models.CharField(max_length=100, blank=True)
    voice_id = models.CharField(max_length=120, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["audio_kind", "created_at"],
                name="audio_kind_created_idx",
            ),
        ]

    def clean(self):
        if self.asset_id:
            validate_verified_asset(self.asset, "asset")
            if self.asset.kind != MediaAsset.Kind.AUDIO:
                raise ValidationError({"asset": "Audio metadata requires an audio asset."})
        if self.generation_job_id:
            if (
                self.generation_job.pipeline_job.job_type
                != "generation"
                or self.generation_job.mode != "text_to_audio"
            ):
                raise ValidationError(
                    {
                        "generation_job": (
                            "Generated narration requires a text-to-audio job."
                        )
                    }
                )
            if self.asset_id and (
                self.asset.project_id
                != self.generation_job.pipeline_job.project_id
            ):
                raise ValidationError(
                    {"asset": "Generated audio and its job must share a project."}
                )
            if self.asset_id and self.asset.origin != MediaAsset.Origin.GENERATED:
                raise ValidationError(
                    {"asset": "Generated audio must use generated media assets."}
                )

    @transaction.atomic
    def save(self, *args, **kwargs):
        if self.asset_id:
            self.asset = MediaAsset.objects.select_for_update().get(pk=self.asset_id)
        return super().save(*args, **kwargs)


class SubtitleTrack(UUIDTimestampedModel):
    objects = SubtitleTrackQuerySet.as_manager()
    class Source(models.TextChoices):
        GENERATED = "generated", "Generated"
        UPLOADED = "uploaded", "Uploaded"
        EDITED = "edited", "Edited"

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        READY = "ready", "Ready"

    project = models.ForeignKey(
        "projects.VideoProject",
        on_delete=models.CASCADE,
        related_name="subtitle_tracks",
    )
    scene = models.ForeignKey(
        "projects.Scene",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="subtitle_tracks",
    )
    sidecar_asset = models.OneToOneField(
        MediaAsset,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="subtitle_track",
    )
    language = models.CharField(max_length=35)
    revision = models.PositiveIntegerField(default=1)
    source = models.CharField(max_length=12, choices=Source.choices)
    status = models.CharField(
        max_length=8,
        choices=Status.choices,
        default=Status.DRAFT,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "scene", "language", "revision"],
                nulls_distinct=False,
                name="subtitle_scope_language_revision_uniq",
            ),
            models.CheckConstraint(
                condition=Q(revision__gt=0),
                name="subtitle_revision_positive_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["project", "language", "status"],
                name="subtitle_project_language_idx",
            ),
        ]

    def clean(self):
        if self.scene_id and self.scene.storyboard.project_id != self.project_id:
            raise ValidationError(
                {"scene": "The scene must belong to this subtitle track's project."}
            )
        if self.sidecar_asset_id:
            validate_verified_asset(self.sidecar_asset, "sidecar_asset")
            if self.sidecar_asset.project_id != self.project_id:
                raise ValidationError(
                    {"sidecar_asset": "The subtitle file must belong to this project."}
                )
            if self.sidecar_asset.kind != MediaAsset.Kind.SUBTITLE:
                raise ValidationError(
                    {"sidecar_asset": "The sidecar file must be a subtitle asset."}
                )

    @transaction.atomic
    def save(self, *args, **kwargs):
        if self.sidecar_asset_id:
            self.sidecar_asset = MediaAsset.objects.select_for_update().get(
                pk=self.sidecar_asset_id
            )
        return super().save(*args, **kwargs)


class SubtitleCue(UUIDTimestampedModel):
    track = models.ForeignKey(
        SubtitleTrack,
        on_delete=models.CASCADE,
        related_name="cues",
    )
    sequence = models.PositiveIntegerField()
    start_ms = models.PositiveIntegerField()
    end_ms = models.PositiveIntegerField()
    text = models.TextField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["track", "sequence"],
                name="subtitle_cue_sequence_uniq",
            ),
            models.CheckConstraint(
                condition=Q(end_ms__gt=models.F("start_ms")),
                name="subtitle_cue_time_range_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["track", "start_ms"],
                name="subtitle_cue_track_start_idx",
            ),
        ]


class ExportedVideo(UUIDTimestampedModel):
    objects = ExportedVideoQuerySet.as_manager()

    render_job = models.ForeignKey(
        "generation.RenderJob",
        on_delete=models.CASCADE,
        related_name="exports",
    )
    asset = models.OneToOneField(
        MediaAsset,
        on_delete=models.CASCADE,
        related_name="exported_video",
    )
    variant_key = models.SlugField(max_length=80)
    container = models.CharField(max_length=12)
    video_codec = models.CharField(max_length=40)
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()
    frame_rate = models.DecimalField(max_digits=5, decimal_places=2)
    duration_ms = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["render_job", "variant_key"],
                name="export_render_variant_uniq",
            ),
            models.CheckConstraint(
                condition=Q(width__gt=0, height__gt=0, duration_ms__gt=0),
                name="export_dimensions_duration_ck",
            ),
            models.CheckConstraint(
                condition=Q(frame_rate__gt=0),
                name="export_frame_rate_positive_ck",
            ),
        ]
        indexes = [
            models.Index(
                fields=["render_job", "created_at"],
                name="export_render_created_idx",
            ),
        ]

    def clean(self):
        if self.asset_id:
            validate_verified_asset(self.asset, "asset")
            if (
                self.asset.kind != MediaAsset.Kind.VIDEO
                or self.asset.origin != MediaAsset.Origin.RENDER
            ):
                raise ValidationError(
                    {"asset": "Exports must reference rendered video assets."}
                )
        if self.asset_id and self.render_job_id:
            if (
                self.asset.project_id
                != self.render_job.pipeline_job.project_id
            ):
                raise ValidationError(
                    {"asset": "The export asset must belong to the render job's project."}
                )

    @transaction.atomic
    def save(self, *args, **kwargs):
        if self.asset_id:
            self.asset = MediaAsset.objects.select_for_update().get(pk=self.asset_id)
        return super().save(*args, **kwargs)


class AssetDeletionRequest(UUIDTimestampedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PROCESSING = "processing", "Processing"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    asset = models.ForeignKey(
        MediaAsset,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="deletion_requests",
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="asset_deletion_requests",
    )
    storage_alias = models.CharField(max_length=40, default="default")
    storage_key = models.CharField(max_length=512)
    available_after = models.DateTimeField()
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.PENDING,
    )
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error_code = models.CharField(max_length=80, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(status="completed", completed_at__isnull=False)
                    | (
                        ~Q(status="completed")
                        & Q(completed_at__isnull=True)
                    )
                ),
                name="asset_delete_completion_ck",
            ),
            models.UniqueConstraint(
                fields=["storage_alias", "storage_key"],
                condition=Q(status="pending"),
                name="asset_delete_pending_key_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "available_after"],
                name="asset_delete_due_idx",
            ),
        ]

    def clean(self):
        if not MediaAsset._is_safe_storage_key(self.storage_key):
            raise ValidationError({"storage_key": "Storage key must be relative."})
        if self.storage_alias != "default":
            raise ValidationError(
                {"storage_alias": "Only the configured default storage is permitted."}
            )
