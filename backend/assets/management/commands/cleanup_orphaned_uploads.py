import os
import re
import stat
import uuid
from datetime import timedelta
from pathlib import Path, PurePosixPath

from django.core.files.storage import FileSystemStorage, storages
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import Q
from django.utils import timezone

from assets.models import ALLOWED_EXTENSIONS, MediaAsset
from projects.models import VideoProject


_ASSET_EXTENSIONS = {
    extension
    for extensions in ALLOWED_EXTENSIONS.values()
    for extension in extensions
}
_ASSET_STEM_PATTERN = re.compile(r"[0-9a-f]{32}(?:_[A-Za-z0-9]{7})?")


def _is_project_directory(name):
    try:
        return str(uuid.UUID(name)) == name
    except ValueError:
        return False


def _is_managed_filename(name):
    suffix = PurePosixPath(name).suffix.lower()
    if suffix not in _ASSET_EXTENSIONS:
        return False
    stem = name[: -len(suffix)]
    return bool(_ASSET_STEM_PATTERN.fullmatch(stem))


def _is_link_or_junction(path):
    path = Path(path)
    return path.is_symlink() or path.is_junction()


class Command(BaseCommand):
    help = "Find or delete old, unreferenced project-scoped media uploads."

    def add_arguments(self, parser):
        parser.add_argument(
            "--grace-hours",
            type=int,
            default=24,
            help="Ignore unreferenced files newer than this many hours (default: 24).",
        )
        parser.add_argument(
            "--delete",
            action="store_true",
            help="Delete eligible orphan files; without this option the command is a dry run.",
        )

    def handle(self, *_args, **options):
        grace_hours = options["grace_hours"]
        if grace_hours < 1:
            raise CommandError("--grace-hours must be a positive integer.")

        storage = storages["default"]
        if type(storage) is not FileSystemStorage:
            raise CommandError(
                "Orphan cleanup supports only the built-in FileSystemStorage backend."
            )

        root = Path(storage.location)
        if _is_link_or_junction(root):
            raise CommandError("The configured media root must not be a symlink.")
        try:
            root = root.resolve(strict=False)
        except (OSError, RuntimeError) as error:
            raise CommandError("Could not resolve the configured media root.") from error

        counts = {
            "scanned": 0,
            "referenced": 0,
            "recent": 0,
            "orphaned": 0,
            "deleted": 0,
            "failed": 0,
        }
        if not root.exists():
            self._report(counts, options["delete"])
            return
        if not root.is_dir():
            raise CommandError("The configured media root is not a directory.")

        cutoff = (timezone.now() - timedelta(hours=grace_hours)).timestamp()
        self._scan_namespace(root, "", storage, cutoff, options["delete"], counts)

        published_root = root / "published"
        if (
            published_root.exists()
            and not _is_link_or_junction(published_root)
            and published_root.is_dir()
            and self._is_direct_child(root, published_root)
        ):
            self._scan_namespace(
                published_root,
                "published/",
                storage,
                cutoff,
                options["delete"],
                counts,
            )

        self._report(counts, options["delete"])

    def _scan_namespace(self, namespace_root, key_prefix, storage, cutoff, delete, counts):
        try:
            with os.scandir(namespace_root) as project_entries:
                for project_entry in project_entries:
                    if not _is_project_directory(project_entry.name):
                        continue
                    try:
                        if (
                            project_entry.is_symlink()
                            or _is_link_or_junction(project_entry.path)
                            or not project_entry.is_dir(follow_symlinks=False)
                        ):
                            continue
                        project_path = Path(project_entry.path)
                        if not self._is_direct_child(namespace_root, project_path):
                            continue
                        self._scan_project_directory(
                            storage,
                            namespace_root,
                            project_path,
                            project_entry.name,
                            cutoff,
                            delete,
                            counts,
                            key_prefix=key_prefix,
                        )
                    except OSError:
                        counts["failed"] += 1
        except OSError as error:
            raise CommandError("Could not scan the configured media root.") from error

    def _scan_project_directory(
        self,
        storage,
        root,
        project_path,
        project_name,
        cutoff,
        delete,
        counts,
        *,
        key_prefix="",
    ):
        try:
            with os.scandir(project_path) as entries:
                for entry in entries:
                    if not _is_managed_filename(entry.name):
                        continue
                    counts["scanned"] += 1
                    storage_key = f"{key_prefix}{project_name}/{entry.name}"
                    if entry.is_symlink() or _is_link_or_junction(entry.path):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        file_stat = entry.stat(follow_symlinks=False)
                        if not stat.S_ISREG(file_stat.st_mode):
                            continue
                    except OSError:
                        counts["failed"] += 1
                        continue

                    if self._is_referenced(storage_key):
                        counts["referenced"] += 1
                        continue
                    if file_stat.st_mtime >= cutoff:
                        counts["recent"] += 1
                        continue
                    if not delete:
                        counts["orphaned"] += 1
                        continue

                    file_path = Path(storage.path(storage_key))
                    if (
                        _is_link_or_junction(project_path)
                        or not self._is_same_directory(project_path, file_path.parent)
                    ):
                        counts["failed"] += 1
                        continue
                    try:
                        current_stat = file_path.lstat()
                    except FileNotFoundError:
                        continue
                    except OSError:
                        counts["failed"] += 1
                        continue
                    if (
                        _is_link_or_junction(file_path)
                        or stat.S_ISLNK(current_stat.st_mode)
                        or not stat.S_ISREG(current_stat.st_mode)
                    ):
                        continue
                    if current_stat.st_mtime >= cutoff:
                        counts["recent"] += 1
                        continue

                    with transaction.atomic(using=DEFAULT_DB_ALIAS):
                        (
                            VideoProject.objects.using(DEFAULT_DB_ALIAS)
                            .select_for_update()
                            .filter(pk=uuid.UUID(project_name))
                            .first()
                        )
                        if self._is_referenced(storage_key):
                            counts["referenced"] += 1
                            continue
                        counts["orphaned"] += 1
                        try:
                            storage.delete(storage_key)
                            if storage.exists(storage_key):
                                raise OSError("Storage file remains after deletion.")
                        except OSError:
                            counts["failed"] += 1
                            continue
                    counts["deleted"] += 1
        except OSError:
            counts["failed"] += 1

    @staticmethod
    def _is_direct_child(parent, child):
        try:
            parent_resolved = Path(parent).resolve(strict=True)
            child_resolved = Path(child).resolve(strict=True)
        except (OSError, RuntimeError):
            return False
        return child_resolved.parent == parent_resolved

    @staticmethod
    def _is_same_directory(left, right):
        try:
            return Path(left).resolve(strict=True) == Path(right).resolve(strict=True)
        except (OSError, RuntimeError):
            return False

    @staticmethod
    def _is_referenced(storage_key):
        return MediaAsset.objects.using(DEFAULT_DB_ALIAS).filter(
            Q(file=storage_key) | Q(published_file=storage_key)
        ).exists()

    def _report(self, counts, delete):
        mode = "delete" if delete else "dry-run"
        self.stdout.write(
            f"mode={mode} "
            f"scanned={counts['scanned']} "
            f"referenced={counts['referenced']} "
            f"recent={counts['recent']} "
            f"orphaned={counts['orphaned']} "
            f"deleted={counts['deleted']} "
            f"failed={counts['failed']}"
        )
