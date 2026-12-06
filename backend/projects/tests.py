import uuid
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.utils import DatabaseError
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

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


class VideoProjectAPITests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(
            "api-owner@example.com",
            "Violet!River-Quartz-4837",
        )
        self.other_user = User.objects.create_user(
            "api-other@example.com",
            "Violet!River-Quartz-4837",
        )
        self.client = APIClient()
        self.other_client = APIClient()
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(self.owner)}"
        )
        self.other_client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(self.other_user)}"
        )

    def test_anonymous_requests_are_rejected_for_all_project_endpoints(self):
        project = VideoProject.objects.create(
            owner=self.owner,
            title="Private project",
            slug="private-project",
        )
        anon = APIClient()

        self.assertEqual(anon.get("/api/v1/projects/").status_code, 401)
        self.assertEqual(
            anon.post(
                "/api/v1/projects/",
                {"title": "Nope", "slug": "nope"},
                format="json",
            ).status_code,
            401,
        )
        self.assertEqual(
            anon.get(f"/api/v1/projects/{project.pk}/").status_code, 401
        )
        self.assertEqual(
            anon.patch(
                f"/api/v1/projects/{project.pk}/",
                {"title": "Nope"},
                format="json",
            ).status_code,
            401,
        )
        self.assertEqual(
            anon.delete(f"/api/v1/projects/{project.pk}/").status_code, 401
        )

    def test_create_project_assigns_owner_returns_uuid_and_rejects_protected_fields(self):
        response = self.client.post(
            "/api/v1/projects/",
            {
                "title": "Launch Trailer",
                "slug": "launch-trailer",
                "description": "Initial concept",
                "settings": {"aspect_ratio": "16:9", "width": 1920, "height": 1080},
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        created_id = uuid.UUID(response.data["id"])
        project = VideoProject.objects.get(pk=created_id)
        self.assertEqual(project.owner_id, self.owner.pk)
        self.assertEqual(response.data["slug"], "launch-trailer")
        self.assertNotIn("owner", response.data)
        self.assertNotIn("deleted_at", response.data)
        self.assertNotIn("retention_until", response.data)
        self.assertNotIn("settings_schema_version", response.data)

        # Duplicate slug for same owner is rejected; same slug for another user succeeds
        duplicate_resp = self.client.post(
            "/api/v1/projects/",
            {"title": "Dup", "slug": "launch-trailer"},
            format="json",
        )
        self.assertEqual(duplicate_resp.status_code, 400)
        other_resp = self.other_client.post(
            "/api/v1/projects/",
            {"title": "Other Trailer", "slug": "launch-trailer"},
            format="json",
        )
        self.assertEqual(other_resp.status_code, 201)

        # Protected and invalid fields are rejected
        for bad_payload in (
            {"title": "X", "slug": "x-owner", "owner": str(self.other_user.pk)},
            {"title": "X", "slug": "x-user", "user": str(self.other_user.pk)},
            {"title": "X", "slug": "x-del", "deleted_at": timezone.now().isoformat()},
            {"title": "X", "slug": "x-ret", "retention_until": timezone.now().isoformat()},
            {"title": "X", "slug": "x-id", "id": str(uuid.uuid4())},
            {"title": "X", "slug": "x-schema", "settings_schema_version": 2},
            {"title": "X", "slug": "x-bad-settings", "settings": {"unknown": True}},
        ):
            bad_resp = self.client.post("/api/v1/projects/", bad_payload, format="json")
            self.assertEqual(bad_resp.status_code, 400)

    def test_list_projects_is_owner_scoped_deterministic_and_paginated(self):
        empty_resp = self.client.get("/api/v1/projects/")
        self.assertEqual(empty_resp.status_code, 200)
        self.assertEqual(empty_resp.data["count"], 0)
        self.assertEqual(empty_resp.data["results"], [])

        VideoProject.objects.create(
            owner=self.other_user,
            title="Foreign project",
            slug="foreign-project",
        )
        created_projects = [
            VideoProject.objects.create(
                owner=self.owner,
                title=f"Project {idx}",
                slug=f"project-{idx}",
            )
            for idx in range(3)
        ]
        deleted_project = VideoProject.objects.create(
            owner=self.owner,
            title="Deleted project",
            slug="deleted-project",
        )
        soft_delete_project(deleted_project.pk, self.owner)

        page1 = self.client.get("/api/v1/projects/?page=1&page_size=2")
        page2 = self.client.get("/api/v1/projects/?page=2&page_size=2")

        self.assertEqual(page1.status_code, 200)
        self.assertEqual(page2.status_code, 200)
        self.assertEqual(page1.data["count"], 3)
        self.assertEqual(len(page1.data["results"]), 2)
        self.assertEqual(len(page2.data["results"]), 1)
        returned_ids = [
            item["id"] for item in page1.data["results"] + page2.data["results"]
        ]
        self.assertEqual(len(set(returned_ids)), 3)
        self.assertNotIn(str(deleted_project.pk), returned_ids)
        self.assertEqual(
            set(returned_ids),
            {str(p.pk) for p in created_projects},
        )

    def test_retrieve_project_enforces_ownership_and_hides_foreign_projects(self):
        project = VideoProject.objects.create(
            owner=self.owner,
            title="Owned project",
            slug="owned-project",
        )

        own_resp = self.client.get(f"/api/v1/projects/{project.pk}/")
        foreign_resp = self.other_client.get(f"/api/v1/projects/{project.pk}/")
        missing_resp = self.client.get(f"/api/v1/projects/{uuid.uuid4()}/")

        self.assertEqual(own_resp.status_code, 200)
        self.assertEqual(own_resp.data["id"], str(project.pk))
        self.assertEqual(foreign_resp.status_code, 404)
        self.assertEqual(missing_resp.status_code, 404)

    def test_update_project_enforces_ownership_writable_fields_and_lifecycle(self):
        project = VideoProject.objects.create(
            owner=self.owner,
            title="Original title",
            slug="original-title",
        )
        untouched = VideoProject.objects.create(
            owner=self.owner,
            title="Untouched",
            slug="untouched",
        )

        update_resp = self.client.patch(
            f"/api/v1/projects/{project.pk}/",
            {
                "title": "Updated title",
                "status": VideoProject.Status.ACTIVE,
                "settings": {"frame_rate": 30},
            },
            format="json",
        )
        self.assertEqual(update_resp.status_code, 200)
        self.assertEqual(update_resp.data["title"], "Updated title")
        self.assertEqual(update_resp.data["status"], VideoProject.Status.ACTIVE)
        untouched.refresh_from_db()
        self.assertEqual(untouched.title, "Untouched")

        # PUT is not allowed
        put_resp = self.client.put(
            f"/api/v1/projects/{project.pk}/",
            {"title": "Put", "slug": "put"},
            format="json",
        )
        self.assertEqual(put_resp.status_code, 405)

        # Foreign user gets 404
        foreign_patch = self.other_client.patch(
            f"/api/v1/projects/{project.pk}/",
            {"title": "Hijacked"},
            format="json",
        )
        self.assertEqual(foreign_patch.status_code, 404)

        # Protected fields and invalid data return 400
        for bad_patch in (
            {"owner": str(self.other_user.pk)},
            {"deleted_at": timezone.now().isoformat()},
            {"retention_until": timezone.now().isoformat()},
            {"id": str(uuid.uuid4())},
            {"settings": {"width": 10}},
        ):
            bad_resp = self.client.patch(
                f"/api/v1/projects/{project.pk}/", bad_patch, format="json"
            )
            self.assertEqual(bad_resp.status_code, 400)

        # Soft-deleted project cannot be modified
        soft_delete_project(project.pk, self.owner)
        deleted_patch = self.client.patch(
            f"/api/v1/projects/{project.pk}/",
            {"title": "After delete"},
            format="json",
        )
        self.assertEqual(deleted_patch.status_code, 404)

    def test_delete_project_uses_soft_delete_retention_and_blocks_foreign_users(self):
        project = VideoProject.objects.create(
            owner=self.owner,
            title="To soft delete",
            slug="to-soft-delete",
        )

        # Foreign user gets 404 and cannot soft-delete
        self.assertEqual(
            self.other_client.delete(f"/api/v1/projects/{project.pk}/").status_code,
            404,
        )
        project.refresh_from_db()
        self.assertIsNone(project.deleted_at)

        # Nonexistent project returns 404
        self.assertEqual(
            self.client.delete(f"/api/v1/projects/{uuid.uuid4()}/").status_code,
            404,
        )

        # Owner soft-deletes via retention service (row remains with retention_until set)
        delete_resp = self.client.delete(f"/api/v1/projects/{project.pk}/")
        self.assertEqual(delete_resp.status_code, 204)
        project.refresh_from_db()
        self.assertIsNotNone(project.deleted_at)
        self.assertGreater(project.retention_until, project.deleted_at)

        # Subsequent retrieve/delete on soft-deleted project returns 404
        self.assertEqual(
            self.client.get(f"/api/v1/projects/{project.pk}/").status_code, 404
        )
        self.assertEqual(
            self.client.delete(f"/api/v1/projects/{project.pk}/").status_code, 404
        )


class StoryboardAndSceneAPITests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(
            "sb-owner@example.com",
            "Violet!River-Quartz-4837",
        )
        self.other_user = User.objects.create_user(
            "sb-other@example.com",
            "Violet!River-Quartz-4837",
        )
        self.project = VideoProject.objects.create(
            owner=self.owner,
            title="Storyboard Project",
            slug="storyboard-project",
        )
        self.client = APIClient()
        self.other_client = APIClient()
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(self.owner)}"
        )
        self.other_client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(self.other_user)}"
        )

    def test_anonymous_requests_are_rejected_for_all_storyboard_and_scene_endpoints(self):
        storyboard = Storyboard.objects.create(
            project=self.project,
            revision=1,
            title="SB 1",
            is_current=True,
            created_by=self.owner,
        )
        scene = Scene.objects.create(
            storyboard=storyboard,
            position=0,
            title="Scene 1",
        )
        anon = APIClient()

        self.assertEqual(
            anon.get(f"/api/v1/projects/{self.project.pk}/storyboards/").status_code,
            401,
        )
        self.assertEqual(
            anon.post(
                f"/api/v1/projects/{self.project.pk}/storyboards/",
                {"title": "New"},
                format="json",
            ).status_code,
            401,
        )
        self.assertEqual(
            anon.get(f"/api/v1/storyboards/{storyboard.pk}/").status_code,
            401,
        )
        self.assertEqual(
            anon.get(f"/api/v1/storyboards/{storyboard.pk}/scenes/").status_code,
            401,
        )
        self.assertEqual(
            anon.post(
                f"/api/v1/storyboards/{storyboard.pk}/scenes/",
                {"title": "New scene"},
                format="json",
            ).status_code,
            401,
        )
        self.assertEqual(anon.get(f"/api/v1/scenes/{scene.pk}/").status_code, 401)
        self.assertEqual(
            anon.patch(
                f"/api/v1/scenes/{scene.pk}/",
                {"title": "Edit"},
                format="json",
            ).status_code,
            401,
        )
        self.assertEqual(anon.delete(f"/api/v1/scenes/{scene.pk}/").status_code, 401)

    def test_storyboard_create_list_retrieve_and_revision_integrity(self):
        empty = self.client.get(f"/api/v1/projects/{self.project.pk}/storyboards/")
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.data["count"], 0)
        self.assertEqual(empty.data["results"], [])

        first = self.client.post(
            f"/api/v1/projects/{self.project.pk}/storyboards/",
            {"title": "Initial Cut"},
            format="json",
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.data["revision"], 1)
        self.assertTrue(first.data["is_current"])
        self.assertEqual(first.data["status"], Storyboard.Status.DRAFT)
        self.assertEqual(str(first.data["project"]), str(self.project.pk))

        second = self.client.post(
            f"/api/v1/projects/{self.project.pk}/storyboards/",
            {"title": "Revised Cut"},
            format="json",
        )
        self.assertEqual(second.status_code, 201)
        self.assertEqual(second.data["revision"], 2)
        self.assertTrue(second.data["is_current"])

        first_obj = Storyboard.objects.get(pk=first.data["id"])
        self.assertFalse(first_obj.is_current)
        self.assertEqual(first_obj.title, "Initial Cut")

        # Protected fields rejected
        for bad_payload in (
            {"title": "X", "revision": 99},
            {"title": "X", "is_current": False},
            {"title": "X", "status": Storyboard.Status.APPROVED},
            {"title": "X", "project": str(self.project.pk)},
            {"title": "X", "created_by": str(self.other_user.pk)},
            {"title": "X", "generation_snapshot": {"a": 1}},
        ):
            resp = self.client.post(
                f"/api/v1/projects/{self.project.pk}/storyboards/",
                bad_payload,
                format="json",
            )
            self.assertEqual(resp.status_code, 400)

        # Deterministic ordering (-revision) and ownership isolation
        listed = self.client.get(f"/api/v1/projects/{self.project.pk}/storyboards/")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual([item["revision"] for item in listed.data["results"]], [2, 1])

        self.assertEqual(
            self.other_client.get(
                f"/api/v1/projects/{self.project.pk}/storyboards/"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.other_client.post(
                f"/api/v1/projects/{self.project.pk}/storyboards/",
                {"title": "Hijack"},
                format="json",
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/v1/storyboards/{first_obj.pk}/").status_code,
            200,
        )
        self.assertEqual(
            self.other_client.get(f"/api/v1/storyboards/{first_obj.pk}/").status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/v1/storyboards/{uuid.uuid4()}/").status_code,
            404,
        )

    def test_scene_crud_ordering_and_storyboard_revision_protections(self):
        sb = Storyboard.objects.create(
            project=self.project,
            revision=1,
            title="Draft SB",
            is_current=True,
            created_by=self.owner,
        )
        other_sb = Storyboard.objects.create(
            project=self.project,
            revision=2,
            title="Other SB",
            created_by=self.owner,
        )
        Scene.objects.create(storyboard=other_sb, position=0, title="Other SB Scene")

        # Create 3 scenes -> positions 0, 1, 2
        s0 = self.client.post(
            f"/api/v1/storyboards/{sb.pk}/scenes/",
            {"title": "Opening", "planned_duration_ms": 4000},
            format="json",
        )
        s1 = self.client.post(
            f"/api/v1/storyboards/{sb.pk}/scenes/",
            {"title": "Middle"},
            format="json",
        )
        s2 = self.client.post(
            f"/api/v1/storyboards/{sb.pk}/scenes/",
            {"title": "Ending", "settings": {"transition": "fade", "transition_duration_ms": 500}},
            format="json",
        )
        self.assertEqual([s0.status_code, s1.status_code, s2.status_code], [201, 201, 201])
        self.assertEqual(
            [s0.data["position"], s1.data["position"], s2.data["position"]],
            [0, 1, 2],
        )

        # List scenes in deterministic position order, isolated to sb
        listed = self.client.get(f"/api/v1/storyboards/{sb.pk}/scenes/")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.data["count"], 3)
        self.assertEqual(
            [item["title"] for item in listed.data["results"]],
            ["Opening", "Middle", "Ending"],
        )

        # Retrieve scene + 404 for foreign/missing
        self.assertEqual(
            self.client.get(f"/api/v1/scenes/{s1.data['id']}/").status_code, 200
        )
        self.assertEqual(
            self.other_client.get(f"/api/v1/scenes/{s1.data['id']}/").status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/v1/scenes/{uuid.uuid4()}/").status_code, 404
        )

        # Update scene (PATCH) + reject PUT, protected fields, invalid settings/duration
        patched = self.client.patch(
            f"/api/v1/scenes/{s1.data['id']}/",
            {
                "title": "Middle Revised",
                "visual_description": "Wide mountain shot",
                "planned_duration_ms": 6000,
                "settings": {"transition": "dissolve"},
            },
            format="json",
        )
        self.assertEqual(patched.status_code, 200)
        self.assertEqual(patched.data["title"], "Middle Revised")
        self.assertEqual(patched.data["position"], 1)

        self.assertEqual(
            self.client.put(
                f"/api/v1/scenes/{s1.data['id']}/",
                {"title": "Put"},
                format="json",
            ).status_code,
            405,
        )
        self.assertEqual(
            self.other_client.patch(
                f"/api/v1/scenes/{s1.data['id']}/",
                {"title": "Hijack"},
                format="json",
            ).status_code,
            404,
        )
        for bad_patch in (
            {"position": 99},
            {"storyboard": str(other_sb.pk)},
            {"id": str(uuid.uuid4())},
            {"planned_duration_ms": 0},
            {"settings": {"transition": "wipe"}},
            {"settings": {"unknown": True}},
        ):
            self.assertEqual(
                self.client.patch(
                    f"/api/v1/scenes/{s1.data['id']}/",
                    bad_patch,
                    format="json",
                ).status_code,
                400,
            )

        # Delete middle scene -> remaining positions preserved (0, 2), next scene gets 3
        self.assertEqual(
            self.other_client.delete(f"/api/v1/scenes/{s1.data['id']}/").status_code,
            404,
        )
        self.assertEqual(
            self.client.delete(f"/api/v1/scenes/{s1.data['id']}/").status_code,
            204,
        )
        s3 = self.client.post(
            f"/api/v1/storyboards/{sb.pk}/scenes/",
            {"title": "Epilogue"},
            format="json",
        )
        self.assertEqual(s3.status_code, 201)
        self.assertEqual(s3.data["position"], 3)

        # Approved/archived storyboard rejects scene mutations
        sb.status = Storyboard.Status.APPROVED
        sb.save(update_fields=["status", "updated_at"])
        self.assertEqual(
            self.client.post(
                f"/api/v1/storyboards/{sb.pk}/scenes/",
                {"title": "Blocked"},
                format="json",
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/scenes/{s0.data['id']}/",
                {"title": "Blocked"},
                format="json",
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.delete(f"/api/v1/scenes/{s0.data['id']}/").status_code,
            400,
        )

        # Soft-deleted project blocks storyboard and scene access (404)
        soft_delete_project(self.project.pk, self.owner)
        self.assertEqual(
            self.client.get(f"/api/v1/projects/{self.project.pk}/storyboards/").status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/v1/storyboards/{sb.pk}/").status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/v1/scenes/{s0.data['id']}/").status_code,
            404,
        )


class PromptRevisionAPITests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(
            "prompt-owner@example.com",
            "Violet!River-Quartz-4837",
        )
        self.other_user = User.objects.create_user(
            "prompt-other@example.com",
            "Violet!River-Quartz-4837",
        )
        self.project = VideoProject.objects.create(
            owner=self.owner,
            title="Prompt Project",
            slug="prompt-project",
        )
        self.storyboard = Storyboard.objects.create(
            project=self.project,
            revision=1,
            title="Prompt Storyboard",
            status=Storyboard.Status.DRAFT,
            is_current=True,
            created_by=self.owner,
        )
        self.scene = Scene.objects.create(
            storyboard=self.storyboard,
            position=0,
            title="Prompt Scene",
        )
        self.client = APIClient()
        self.other_client = APIClient()
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(self.owner)}"
        )
        self.other_client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(self.other_user)}"
        )

    def test_anonymous_prompt_requests_are_rejected(self):
        prompt = create_prompt_revision(
            self.project.pk,
            self.owner,
            scene_id=self.scene.pk,
            positive_text="Anonymous check",
        )
        anon = APIClient()

        self.assertEqual(
            anon.get(f"/api/v1/scenes/{self.scene.pk}/prompts/").status_code,
            401,
        )
        self.assertEqual(
            anon.post(
                f"/api/v1/scenes/{self.scene.pk}/prompts/",
                {"positive_text": "Nope"},
                format="json",
            ).status_code,
            401,
        )
        self.assertEqual(
            anon.get(f"/api/v1/prompts/{prompt.pk}/").status_code,
            401,
        )

    def test_create_lists_and_retrieves_immutable_prompt_revisions(self):
        first = self.client.post(
            f"/api/v1/scenes/{self.scene.pk}/prompts/",
            {
                "positive_text": "A cinematic valley",
                "negative_text": "text, watermark",
                "parameters": {
                    "seed": 42,
                    "guidance_scale": 7.5,
                    "duration_seconds": 4,
                    "num_outputs": 2,
                    "provider_options": {"quality": "high"},
                },
            },
            format="json",
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.data["revision"], 1)
        self.assertEqual(first.data["positive_text"], "A cinematic valley")
        self.assertNotIn("project", first.data)
        self.assertNotIn("scene", first.data)
        self.assertNotIn("created_by", first.data)

        second = self.client.post(
            f"/api/v1/scenes/{self.scene.pk}/prompts/",
            {"positive_text": "  Revised valley  ", "negative_text": ""},
            format="json",
        )
        self.assertEqual(second.status_code, 201)
        self.assertEqual(second.data["revision"], 2)
        self.assertEqual(second.data["positive_text"], "  Revised valley  ")

        listed = self.client.get(
            f"/api/v1/scenes/{self.scene.pk}/prompts/?page=1&page_size=1"
        )
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.data["count"], 2)
        self.assertEqual(len(listed.data["results"]), 1)
        self.assertEqual(listed.data["results"][0]["revision"], 1)

        detail = self.client.get(f"/api/v1/prompts/{first.data['id']}/")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["positive_text"], "A cinematic valley")

        first_obj = PromptRevision.objects.get(pk=first.data["id"])
        first_obj.refresh_from_db()
        self.assertEqual(first_obj.positive_text, "A cinematic valley")

    def test_prompt_list_excludes_revision_with_mismatched_project(self):
        matching_prompt = create_prompt_revision(
            self.project.pk,
            self.owner,
            scene_id=self.scene.pk,
            positive_text="Scene project prompt",
        )
        foreign_project = VideoProject.objects.create(
            owner=self.other_user,
            title="Mismatched prompt project",
            slug="mismatched-prompt-project",
        )
        mismatched_prompt_id = uuid.uuid4()
        created_at = timezone.now()
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO projects_promptrevision (
                    id, created_at, updated_at, revision, positive_text,
                    negative_text, parameters, parameters_schema_version,
                    created_by_id, scene_id, project_id
                )
                VALUES (%s, %s, %s, %s, %s, %s, CAST(%s AS jsonb), %s, %s, %s, %s)
                """,
                [
                    str(mismatched_prompt_id),
                    created_at,
                    created_at,
                    1,
                    "Mismatched project prompt",
                    "",
                    "{}",
                    1,
                    self.other_user.pk,
                    self.scene.pk,
                    foreign_project.pk,
                ],
            )

        response = self.client.get(
            f"/api/v1/scenes/{self.scene.pk}/prompts/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(
            [item["id"] for item in response.data["results"]],
            [str(matching_prompt.pk)],
        )

    def test_creation_rejects_protected_unknown_and_invalid_fields(self):
        bad_payloads = (
            {
                "positive_text": "Bad",
                "revision": 99,
            },
            {
                "positive_text": "Bad",
                "project": str(self.project.pk),
            },
            {
                "positive_text": "Bad",
                "scene": str(self.scene.pk),
            },
            {
                "positive_text": "Bad",
                "created_by": str(self.owner.pk),
            },
            {
                "positive_text": "Bad",
                "id": str(uuid.uuid4()),
            },
            {
                "positive_text": "Bad",
                "parameters_schema_version": 2,
            },
            {
                "positive_text": "Bad",
                "parameters": {"unknown": True},
            },
            {
                "positive_text": "Bad",
                "parameters": {"seed": -1},
            },
        )
        for payload in bad_payloads:
            response = self.client.post(
                f"/api/v1/scenes/{self.scene.pk}/prompts/",
                payload,
                format="json",
            )
            self.assertEqual(response.status_code, 400)

    def test_prompt_ownership_scene_lifecycle_and_deleted_project_rules(self):
        foreign_project = VideoProject.objects.create(
            owner=self.other_user,
            title="Foreign prompt project",
            slug="foreign-prompt-project",
        )
        foreign_storyboard = Storyboard.objects.create(
            project=foreign_project,
            revision=1,
            title="Foreign",
            is_current=True,
            created_by=self.other_user,
        )
        foreign_scene = Scene.objects.create(
            storyboard=foreign_storyboard,
            position=0,
            title="Foreign scene",
        )

        self.assertEqual(
            self.other_client.post(
                f"/api/v1/scenes/{self.scene.pk}/prompts/",
                {"positive_text": "Hijack"},
                format="json",
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/v1/scenes/{foreign_scene.pk}/prompts/",
                {"positive_text": "Cross owner"},
                format="json",
            ).status_code,
            404,
        )
        foreign_prompt = create_prompt_revision(
            foreign_project.pk,
            self.other_user,
            scene_id=foreign_scene.pk,
            positive_text="Foreign prompt",
        )
        self.assertEqual(
            self.client.get(f"/api/v1/prompts/{foreign_prompt.pk}/").status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/v1/prompts/{uuid.uuid4()}/").status_code,
            404,
        )

        self.storyboard.status = Storyboard.Status.APPROVED
        self.storyboard.save(update_fields=["status", "updated_at"])
        self.assertEqual(
            self.client.post(
                f"/api/v1/scenes/{self.scene.pk}/prompts/",
                {"positive_text": "Blocked storyboard"},
                format="json",
            ).status_code,
            400,
        )

        self.storyboard.status = Storyboard.Status.DRAFT
        self.storyboard.save(update_fields=["status", "updated_at"])
        self.project.status = VideoProject.Status.ARCHIVED
        self.project.save(update_fields=["status", "updated_at"])
        self.assertEqual(
            self.client.post(
                f"/api/v1/scenes/{self.scene.pk}/prompts/",
                {"positive_text": "Blocked project"},
                format="json",
            ).status_code,
            400,
        )

    def test_deleted_project_and_mutation_methods_are_restricted(self):
        prompt = create_prompt_revision(
            self.project.pk,
            self.owner,
            scene_id=self.scene.pk,
            positive_text="Before deletion",
        )

        soft_delete_project(self.project.pk, self.owner)
        self.assertEqual(
            self.client.post(
                f"/api/v1/scenes/{self.scene.pk}/prompts/",
                {"positive_text": "Blocked deletion"},
                format="json",
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/v1/scenes/{self.scene.pk}/prompts/").status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/v1/prompts/{prompt.pk}/").status_code,
            404,
        )

        undeleted_project = VideoProject.objects.create(
            owner=self.owner,
            title="Mutation project",
            slug="mutation-project",
        )
        storyboard = Storyboard.objects.create(
            project=undeleted_project,
            revision=1,
            title="Mutation storyboard",
            is_current=True,
            created_by=self.owner,
        )
        scene = Scene.objects.create(
            storyboard=storyboard,
            position=0,
            title="Mutation scene",
        )
        prompt = create_prompt_revision(
            undeleted_project.pk,
            self.owner,
            scene_id=scene.pk,
            positive_text="No mutation",
        )

        self.assertEqual(
            self.client.patch(
                f"/api/v1/prompts/{prompt.pk}/",
                {"positive_text": "Changed"},
                format="json",
            ).status_code,
            405,
        )
        self.assertEqual(
            self.client.put(
                f"/api/v1/prompts/{prompt.pk}/",
                {"positive_text": "Changed"},
                format="json",
            ).status_code,
            405,
        )
        self.assertEqual(
            self.client.delete(f"/api/v1/prompts/{prompt.pk}/").status_code,
            405,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/scenes/{scene.pk}/prompts/",
                {"positive_text": "Changed"},
                format="json",
            ).status_code,
            405,
        )
        self.assertEqual(
            self.client.delete(
                f"/api/v1/scenes/{scene.pk}/prompts/"
            ).status_code,
            405,
        )
