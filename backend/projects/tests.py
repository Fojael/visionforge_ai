from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.utils import DatabaseError
from django.utils import timezone

from accounts.models import User
from common.testing import DatabaseTestCase
from .models import PromptRevision, Scene, Storyboard, VideoProject
from .services import create_prompt_revision, soft_delete_project


class ProjectModelTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user("owner@example.com", "Password-123!")
        self.other_user = User.objects.create_user(
            "other@example.com",
            "Password-123!",
        )
        self.project = VideoProject.objects.create(
            owner=self.owner,
            title="First project",
            slug="first-project",
        )
        self.storyboard = Storyboard.objects.create(
            project=self.project,
            revision=1,
            title="First storyboard",
            is_current=True,
        )

    def test_owner_can_have_multiple_projects_and_storyboards_have_ordered_scenes(self):
        second_project = VideoProject.objects.create(
            owner=self.owner,
            title="Second project",
            slug="second-project",
        )
        Scene.objects.create(
            storyboard=self.storyboard,
            position=0,
            title="Opening",
        )
        Scene.objects.create(
            storyboard=self.storyboard,
            position=1,
            title="Closing",
        )

        self.assertEqual(self.owner.video_projects.count(), 2)
        self.assertEqual(self.storyboard.scenes.count(), 2)
        self.assertEqual(second_project.storyboards.count(), 0)

    def test_scene_position_is_a_database_constraint(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Scene.objects.bulk_create(
                    [
                        Scene(storyboard=self.storyboard, position=5, title="One"),
                        Scene(storyboard=self.storyboard, position=5, title="Two"),
                    ]
                )

    def test_prompt_cannot_reference_a_scene_in_another_project(self):
        foreign_project = VideoProject.objects.create(
            owner=self.other_user,
            title="Other project",
            slug="other-project",
        )
        foreign_storyboard = Storyboard.objects.create(
            project=foreign_project,
            revision=1,
            title="Other storyboard",
        )
        foreign_scene = Scene.objects.create(
            storyboard=foreign_storyboard,
            position=0,
            title="Foreign scene",
        )

        with self.assertRaises(ValidationError):
            PromptRevision.objects.create(
                project=self.project,
                scene=foreign_scene,
                revision=1,
                positive_text="A landscape",
            )

    def test_prompt_revisions_are_immutable(self):
        prompt = PromptRevision.objects.create(
            project=self.project,
            revision=1,
            positive_text="Original prompt",
        )
        prompt.positive_text = "Changed prompt"

        with self.assertRaises(ValidationError):
            prompt.save()

        self.assertEqual(
            PromptRevision.objects.get(pk=prompt.pk).positive_text,
            "Original prompt",
        )

    def test_project_configuration_is_versioned_and_validated(self):
        project = VideoProject(
            owner=self.owner,
            title="Invalid config",
            slug="invalid-config",
            settings={"unknown": True},
        )

        with self.assertRaises(ValidationError):
            project.save()

    def test_only_the_owner_can_soft_delete_and_retention_is_recorded(self):
        with self.assertRaises(PermissionDenied):
            soft_delete_project(self.project.pk, self.other_user)

        deleted = soft_delete_project(self.project.pk, self.owner)

        self.assertIsNotNone(deleted.deleted_at)
        self.assertGreater(deleted.retention_until, deleted.deleted_at)

    def test_invalid_retention_dates_and_queryset_delete_are_blocked(self):
        now = timezone.now()
        with self.assertRaises(ValidationError):
            VideoProject.objects.create(
                owner=self.owner,
                title="Bad retention",
                slug="bad-retention",
                deleted_at=now,
                retention_until=now - timedelta(days=1),
            )

        with self.assertRaises(ValidationError):
            VideoProject.objects.filter(pk=self.project.pk).delete()

        with self.assertRaises(ValidationError):
            VideoProject.objects.filter(pk=self.project.pk).update(
                deleted_at=now,
                retention_until=now - timedelta(hours=1),
            )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE projects_videoproject SET deleted_at = %s, retention_until = %s WHERE id = %s",
                        [now, now - timedelta(hours=1), str(self.project.pk)],
                    )

        soft_delete_project(self.project.pk, self.owner)
        with self.assertRaises(ValidationError):
            VideoProject.objects.filter(pk=self.project.pk).delete(allow_purge=True)

    def test_prompt_revision_immutability_bulk_delete_and_db_trigger(self):
        prompt = create_prompt_revision(
            self.project.pk,
            self.owner,
            positive_text="First revision",
        )
        revised = create_prompt_revision(
            self.project.pk,
            self.owner,
            positive_text="Second revision",
        )
        self.assertEqual(prompt.revision, 1)
        self.assertEqual(revised.revision, 2)

        with self.assertRaises(ValidationError):
            PromptRevision.objects.filter(pk=prompt.pk).update(positive_text="Tampered")

        with self.assertRaises(ValidationError):
            PromptRevision.objects.bulk_update([prompt], ["positive_text"])

        with self.assertRaises(ValidationError):
            prompt.delete()

        with self.assertRaises(ValidationError):
            PromptRevision.objects.filter(pk=prompt.pk).delete()

        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE projects_promptrevision SET positive_text = %s WHERE id = %s",
                        ["SQL tamper", str(prompt.pk)],
                    )

        with self.assertRaises(DatabaseError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "DELETE FROM projects_promptrevision WHERE id = %s",
                        [str(prompt.pk)],
                    )

    def test_storyboard_and_prompt_reject_mismatched_creator(self):
        with self.assertRaises(ValidationError):
            Storyboard.objects.create(
                project=self.project,
                revision=2,
                title="Foreign creator",
                created_by=self.other_user,
            )

        with self.assertRaises(ValidationError):
            PromptRevision.objects.create(
                project=self.project,
                revision=1,
                positive_text="Foreign creator",
                created_by=self.other_user,
            )

        with self.assertRaises(ValidationError):
            Storyboard.objects.filter(pk=self.storyboard.pk).update(
                created_by=self.other_user
            )
