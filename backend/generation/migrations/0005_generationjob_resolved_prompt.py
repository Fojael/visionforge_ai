from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("generation", "0004_alter_generationhistory_action"),
    ]

    operations = [
        migrations.AddField(
            model_name="generationjob",
            name="resolved_prompt",
            field=models.TextField(blank=True, default=""),
        ),
    ]
