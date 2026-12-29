import django.conf
from django.db import migrations, models
from django.db.models import F
import django.db.models.deletion


def preserve_selected_clips_as_approved(apps, schema_editor):
    GeneratedClip = apps.get_model("assets", "GeneratedClip")
    GeneratedClip.objects.filter(is_selected=True).update(
        review_status="approved",
        reviewed_at=F("created_at"),
    )


class Migration(migrations.Migration):

    dependencies = [
        ("assets", "0003_alter_mediaasset_kind"),
        migrations.swappable_dependency(django.conf.settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="generatedclip",
            name="review_status",
            field=models.CharField(
                choices=[
                    ("pending", "Pending review"),
                    ("approved", "Approved"),
                    ("rejected", "Rejected"),
                ],
                default="pending",
                max_length=12,
            ),
        ),
        migrations.AddField(
            model_name="generatedclip",
            name="reviewed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="generatedclip",
            name="reviewed_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="reviewed_generated_clips",
                to=django.conf.settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunPython(
            preserve_selected_clips_as_approved,
            migrations.RunPython.noop,
        ),
        migrations.AddConstraint(
            model_name="generatedclip",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(
                        review_status="pending",
                        reviewed_at__isnull=True,
                        is_selected=False,
                    )
                    | models.Q(
                        review_status="approved",
                        reviewed_at__isnull=False,
                    )
                    | models.Q(
                        review_status="rejected",
                        reviewed_at__isnull=False,
                        is_selected=False,
                    )
                ),
                name="generated_clip_review_state_ck",
            ),
        ),
    ]
