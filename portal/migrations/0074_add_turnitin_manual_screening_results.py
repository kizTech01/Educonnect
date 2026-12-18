from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0073_label_programme_duration_years"),
    ]

    operations = [
        migrations.AddField(
            model_name="projectpolicy",
            name="turnitin_ai_required",
            field=models.BooleanField(default=True),
        ),
        migrations.AddField(
            model_name="projectpolicy",
            name="turnitin_plagiarism_required",
            field=models.BooleanField(default=True),
        ),
        migrations.AlterField(
            model_name="projectproviderresult",
            name="provider",
            field=models.CharField(
                choices=[
                    ("copyleaks_plagiarism", "Copyleaks plagiarism"),
                    ("copyleaks_ai", "Copyleaks AI detector"),
                    ("turnitin_plagiarism", "Turnitin Similarity"),
                    ("turnitin_ai", "Turnitin AI Writing"),
                    ("gptzero_ai", "GPTZero AI detector"),
                ],
                max_length=32,
            ),
        ),
    ]
