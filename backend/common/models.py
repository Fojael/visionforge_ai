import json
import re
import uuid
from pathlib import PurePosixPath, PureWindowsPath

from django.core.exceptions import ValidationError
from django.db import models


class UUIDTimestampedModel(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class BigIntEventModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class ProtectedWriteQuerySet(models.QuerySet):
    """QuerySet that blocks unsafe bulk updates/deletes on protected fields."""

    protected_update_fields = frozenset()
    protected_update_message = (
        "Protected fields cannot be modified via bulk update."
    )
    allow_bulk_delete = True
    protected_delete_message = "Bulk deletion is not permitted for this model."

    def update(self, **kwargs):
        if self.protected_update_fields:
            blocked = self.protected_update_fields.intersection(kwargs.keys())
            if blocked:
                raise ValidationError(self.protected_update_message)
        return super().update(**kwargs)

    def bulk_update(self, objs, fields, batch_size=None):
        if self.protected_update_fields:
            blocked = self.protected_update_fields.intersection(fields)
            if blocked:
                raise ValidationError(self.protected_update_message)
        for obj in objs:
            obj.full_clean()
        return super().bulk_update(objs, fields, batch_size=batch_size)

    def bulk_create(self, objs, *args, **kwargs):
        obj_list = list(objs)
        for obj in obj_list:
            obj.full_clean()
        return super().bulk_create(obj_list, *args, **kwargs)

    def delete(self):
        if not self.allow_bulk_delete:
            raise ValidationError(self.protected_delete_message)
        return super().delete()


def validate_json_object(value, field_name, *, max_bytes=65536):
    if not isinstance(value, dict):
        raise ValidationError({field_name: "Must be a JSON object."})
    if not all(isinstance(key, str) for key in value):
        raise ValidationError({field_name: "Configuration keys must be strings."})

    try:
        encoded = json.dumps(value, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValidationError({field_name: "Must contain valid JSON values."}) from exc

    if len(encoded.encode("utf-8")) > max_bytes:
        raise ValidationError({field_name: "Configuration is too large."})
    validate_safe_config_value(value, field_name)


_SECRET_KEY_PARTS = (
    "api_key",
    "authorization",
    "credential",
    "password",
    "secret",
    "token",
)
_PATH_KEY_PARTS = ("absolute_path", "local_path", "file_path", "storage_path")


def validate_safe_config_value(value, field_name):
    def visit(item):
        if isinstance(item, dict):
            for key, child in item.items():
                normalized_key = str(key).lower().replace("-", "_")
                if any(part in normalized_key for part in _SECRET_KEY_PARTS):
                    raise ValidationError(
                        {field_name: "Secrets and credential fields are not allowed."}
                    )
                if any(part in normalized_key for part in _PATH_KEY_PARTS):
                    raise ValidationError(
                        {field_name: "Absolute filesystem paths are not allowed."}
                    )
                visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)
        elif isinstance(item, str):
            normalized = item.replace("\\", "/")
            windows_path = PureWindowsPath(item)
            posix_path = PurePosixPath(normalized)
            if (
                windows_path.is_absolute()
                or posix_path.is_absolute()
                or item.lower().startswith("file://")
            ):
                raise ValidationError(
                    {field_name: "Absolute filesystem paths are not allowed."}
                )

    visit(value)


def validate_versioned_config(value, version, field_name, schemas):
    if type(version) is not int or version not in schemas:
        raise ValidationError(
            {field_name: f"Unsupported configuration schema version: {version}."}
        )

    validate_json_object(value, field_name)
    schema = schemas[version]
    unknown_keys = set(value) - set(schema)
    if unknown_keys:
        raise ValidationError(
            {field_name: f"Unsupported keys: {', '.join(sorted(unknown_keys))}."}
        )

    errors = {}
    for key, validator in schema.items():
        if key in value and not validator(value[key]):
            errors[key] = "Invalid value."
    if errors:
        raise ValidationError({field_name: errors})


_SECRET_VALUE_PATTERN = re.compile(
    r"(?:api[_-]?key|secret|password|token|authorization)\s*[:=]\s*\S+",
    re.IGNORECASE,
)
def validate_safe_log_message(value, field_name="message"):
    if _SECRET_VALUE_PATTERN.search(value):
        raise ValidationError(
            {field_name: "Log messages must not contain credential-like values."}
        )


def validate_safe_log_details(value, field_name="details"):
    validate_json_object(value, field_name)
