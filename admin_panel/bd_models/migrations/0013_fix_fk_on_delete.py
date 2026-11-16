from django.db import migrations, models

# Django creates every foreign key in the database as ON DELETE NO ACTION and only
# emulates CASCADE / SET NULL in Python. The bot deletes through Tortoise (plain SQL,
# e.g. `player.delete()`), so the database itself must carry the rules the models declare.
#
# Instead of a hand-written list of columns, this reads on_delete from every ForeignKey /
# OneToOneField in the bd_models migration state, so no table can be forgotten. Each
# constraint is looked up by (table, column), and only recreated when its current rule
# differs. Deferrability is preserved. Safe to re-run.
ACTIONS = {models.CASCADE: ("CASCADE", "c"), models.SET_NULL: ("SET NULL", "n")}


def fix_on_delete(apps, schema_editor):
    conn = schema_editor.connection
    if conn.vendor != "postgresql":
        return
    q = conn.ops.quote_name
    with conn.cursor() as cur:
        for model in apps.get_app_config("bd_models").get_models(include_auto_created=True):
            table = model._meta.db_table
            for field in model._meta.local_fields:
                remote = getattr(field, "remote_field", None)
                if remote is None or not field.db_constraint or remote.on_delete not in ACTIONS:
                    continue
                action, wanted = ACTIONS[remote.on_delete]
                cur.execute(
                    """
                    SELECT con.conname, con.confrelid::regclass::text,
                           con.condeferrable, con.condeferred, con.confdeltype
                    FROM pg_constraint con
                    JOIN pg_attribute att
                      ON att.attrelid = con.conrelid AND att.attnum = ANY(con.conkey)
                    WHERE con.contype = 'f'
                      AND con.conrelid = to_regclass(%s)
                      AND att.attname = %s
                    LIMIT 1
                    """,
                    [q(table), field.column],
                )
                row = cur.fetchone()
                if row is None:
                    continue
                name, referenced, deferrable, deferred, current = row
                if current == wanted:
                    continue
                timing = ""
                if deferrable:
                    timing = " DEFERRABLE INITIALLY " + ("DEFERRED" if deferred else "IMMEDIATE")
                cur.execute(f"ALTER TABLE {q(table)} DROP CONSTRAINT {q(name)}")
                cur.execute(
                    f"ALTER TABLE {q(table)} ADD CONSTRAINT {q(name)} "
                    f"FOREIGN KEY ({q(field.column)}) REFERENCES {referenced} "
                    f"ON DELETE {action}{timing}"
                )


class Migration(migrations.Migration):
    dependencies = [
        ("bd_models", "0012_ball_position_player_pack_balance_and_more"),
    ]

    operations = [
        migrations.RunPython(fix_on_delete, migrations.RunPython.noop),
    ]