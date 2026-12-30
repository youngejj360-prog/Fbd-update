from django.db import migrations, models


def enable_existing_purchase_limits(apps, schema_editor):
    """Packs that already had a purchase_limit > 0 keep enforcing it."""
    PackType = apps.get_model("bd_models", "PackType")
    PackType.objects.filter(purchase_limit__gt=0).update(purchase_limit_enabled=True)


class Migration(migrations.Migration):

    dependencies = [
        ('bd_models', '0017_packtype_regime_and_limits'),
    ]

    operations = [
        migrations.AddField(
            model_name='packtype',
            name='purchase_limit_enabled',
            field=models.BooleanField(
                default=False,
                help_text='When checked, purchase_limit caps total packs bought across all users',
            ),
        ),
        migrations.AddField(
            model_name='packtype',
            name='per_user_limit_enabled',
            field=models.BooleanField(
                default=False,
                help_text="When checked, per_user_limit caps how many packs each "
                "user can ever buy",
            ),
        ),
        migrations.AddField(
            model_name='packtype',
            name='per_user_limit',
            field=models.IntegerField(
                default=0,
                help_text="Max packs of this type a single user can ever buy "
                "(only enforced when 'Limit per user' is checked)",
            ),
        ),
        migrations.AddField(
            model_name='userpack',
            name='lifetime_purchased',
            field=models.IntegerField(
                default=0,
                help_text='Total packs of this type this player has ever bought '
                '(used for per-user permanent purchase limits)',
            ),
        ),
        migrations.RunPython(enable_existing_purchase_limits, migrations.RunPython.noop),
    ]
