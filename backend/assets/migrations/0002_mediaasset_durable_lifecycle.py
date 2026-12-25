from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("assets", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="mediaasset",
            name="published_file",
            field=models.FileField(blank=True, max_length=512, upload_to="published/",),
        ),
        migrations.AddField(
            model_name="mediaasset",
            name="published_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="mediaasset",
            name="upload_idempotency_key",
            field=models.CharField(blank=True, default="", max_length=128),
        ),
        migrations.AddField(
            model_name="mediaasset",
            name="upload_request_hash",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AlterField(
            model_name="mediaasset",
            name="status",
            field=models.CharField(
                choices=[
                    ("quarantined", "Quarantined"),
                    ("ready", "Ready"),
                    ("published", "Published"),
                    ("rejected", "Rejected"),
                    ("deletion_pending", "Deletion pending"),
                    ("deleted", "Deleted"),
                ],
                default="quarantined",
                max_length=20,
            ),
        ),
        migrations.AddConstraint(
            model_name="mediaasset",
            constraint=models.UniqueConstraint(
                condition=models.Q(("upload_idempotency_key", ""), _negated=True),
                fields=("project", "uploaded_by", "upload_idempotency_key"),
                name="asset_upload_idempotency_uniq",
            ),
        ),
    ]
