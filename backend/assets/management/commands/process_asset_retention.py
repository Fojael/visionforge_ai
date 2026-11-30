from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from assets.models import AssetDeletionRequest
from assets.services import (
    process_due_asset_deletions,
    purge_expired_project,
)
from projects.models import VideoProject


class Command(BaseCommand):
    help = "Purge expired projects and process due media-storage deletions."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=100)

    def handle(self, *_args, **options):
        limit = options["limit"]
        if limit < 1:
            raise CommandError("--limit must be a positive integer.")

        now = timezone.now()
        expired_project_ids = list(
            VideoProject.objects.filter(
                deleted_at__isnull=False,
                retention_until__lte=now,
            )
            .order_by("retention_until")
            .values_list("pk", flat=True)[:limit]
        )
        for project_id in expired_project_ids:
            purge_expired_project(project_id, now=now)

        processed = process_due_asset_deletions(limit=limit)
        remaining = AssetDeletionRequest.objects.filter(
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
        ).count()
        self.stdout.write(
            self.style.SUCCESS(
                f"Purged {len(expired_project_ids)} project(s); "
                f"processed {processed} deletion request(s); "
                f"{remaining} due request(s) remain."
            )
        )
