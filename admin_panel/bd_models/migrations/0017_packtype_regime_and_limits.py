from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('bd_models', '0016_player_claim_cooldowns'),
    ]

    operations = [
        migrations.AddField(
            model_name='packtype',
            name='regime',
            field=models.ForeignKey(blank=True, help_text='If set, this pack only draws footballers from this regime', null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='bd_models.regime'),
        ),
        migrations.AddField(
            model_name='packtype',
            name='purchase_limit',
            field=models.IntegerField(default=0, help_text='Max packs of this type that can ever be bought across all users (0 = unlimited)'),
        ),
        migrations.AddField(
            model_name='packtype',
            name='total_purchased',
            field=models.IntegerField(default=0, help_text='Total packs of this type purchased so far'),
        ),
    ]
