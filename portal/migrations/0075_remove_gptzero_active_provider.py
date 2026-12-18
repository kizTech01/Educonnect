from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0074_add_turnitin_manual_screening_results"),
    ]

    operations = [
        migrations.AlterField(
            model_name="projectproviderresult",
            name="provider",
            field=models.CharField(
                choices=[
                    ("copyleaks_plagiarism", "Copyleaks plagiarism"),
                    ("copyleaks_ai", "Copyleaks AI detector"),
                ],
                max_length=32,
            ),
        ),
    ]
