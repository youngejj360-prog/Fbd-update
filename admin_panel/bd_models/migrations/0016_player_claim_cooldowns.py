from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('bd_models', '0015_regime_match_card'),
    ]

    operations = [
        migrations.AddField(
            model_name='player',
            name='daily_claims_used',
            field=models.SmallIntegerField(default=0, help_text='Daily pack uses spent in the current daily window'),
        ),
        migrations.AddField(
            model_name='player',
            name='daily_window_start',
            field=models.DateTimeField(blank=True, help_text='Start of the current 24h /packs daily window. Null means no window is open.', null=True),
        ),
        migrations.AddField(
            model_name='player',
            name='last_weekly_claim',
            field=models.DateTimeField(blank=True, help_text='When the last successful /packs weekly claim happened', null=True),
        ),
    ]
