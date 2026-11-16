

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bd_models', '0013_fix_fk_on_delete'),
    ]

    operations = [
        migrations.AddField(
            model_name='player',
            name='market_dm_enabled',
            field=models.BooleanField(default=True, help_text='DM the player when one of their transfer market listings sells'),
        ),
    ]
