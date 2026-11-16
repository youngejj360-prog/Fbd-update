"""
Place at: admin_panel/preview/management/commands/archive_legacy_season.py

Archives the current season's Ball catalog and every player's BallInstance
rows into the Legacy tables, then empties the live Ball / BallInstance
tables so the next season starts clean. Players and their currency are
left untouched.

Usage:
docker compose run --rm migration python3 manage.py archive_legacy_season --dry-run
docker compose run --rm migration python3 manage.py archive_legacy_season          # asks for confirmation
docker compose run --rm migration python3 manage.py archive_legacy_season --yes    # no prompt

Before a real run: STOP THE BOT, take a pg_dump, run detached (tmux).

Safety:
    - One DB transaction: any failure rolls back everything (nothing copied,
      nothing wiped). After commit it is permanent -> back up first.
    - Before wiping, the command checks the legacy row counts match the live
      counts. Mismatch -> error -> full rollback.
    - Refuses to run if the Legacy tables already contain data, unless --force.
    - LOCK TABLE has a timeout, so it fails fast instead of hanging if
      something else holds the tables.
    - --dry-run writes nothing and prints every table whose rows will be
      DELETED BY CASCADE when cards are wiped (trade objects, market
      listings, ...). Read that list before confirming.

Scale: the instance copy is a single INSERT ... SELECT inside Postgres and the
wipe runs in keyset-paginated id chunks (constant cost per chunk), so memory
and per-chunk time stay flat regardless of card count.

Soft-deleted cards (BallInstance.deleted = true) are NOT copied into legacy
(they are cards players already deleted); they are still removed from the
live table with everything else.
"""

import time

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Max

from bd_models.models import Ball, BallInstance, LegacyBall, LegacyBallInstance

WIPE_CHUNK = 20000
LOCK_TIMEOUT = "30s"


class Command(BaseCommand):
    help = "Archive the current season's Balls/BallInstances into the Legacy tables, then wipe the live tables."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report counts only, write nothing.")
        parser.add_argument("--yes", action="store_true", help="Skip the confirmation prompt.")
        parser.add_argument("--force", action="store_true", help="Proceed even if Legacy tables already contain data.")

    # ------------------------------------------------------------------ report
    def _cascade_report(self) -> list[tuple[str, str, int]]:
        """Rows in OTHER tables that deleting cards/balls will remove or modify."""
        rows = []
        for parent in (BallInstance, Ball):
            for rel in parent._meta.related_objects:
                model = rel.related_model
                if model in (LegacyBall, LegacyBallInstance, BallInstance):
                    continue
                count = model.objects.filter(**{f"{rel.field.name}__isnull": False}).count()
                on_delete = getattr(rel, "on_delete", None)
                action = getattr(on_delete, "__name__", "m2m/unknown")
                rows.append((f"{model._meta.label} (via {parent.__name__})", action, count))
        return rows

    def handle(self, *args, **options):
        ball_count = Ball.objects.count()
        instance_count = BallInstance.objects.count()
        copy_count = BallInstance.objects.filter(deleted=False).count()

        self.stdout.write(f"Live Ball rows:                   {ball_count}")
        self.stdout.write(f"Live BallInstance rows:           {instance_count}")
        self.stdout.write(f"  of which will be copied (not soft-deleted): {copy_count}")
        self.stdout.write("Rows in other tables affected by wiping cards:")
        for name, action, count in self._cascade_report():
            self.stdout.write(f"  {name}: {count} rows, on_delete={action}")

        if options["dry_run"]:
            self.stdout.write(self.style.WARNING("Dry run — nothing written."))
            return

        if not options["force"] and (LegacyBall.objects.exists() or LegacyBallInstance.objects.exists()):
            raise CommandError(
                "Legacy tables already contain data. Pass --force to proceed anyway. "
                "(Re-running without --force is blocked to avoid double-archiving.)"
            )

        if not options["yes"]:
            confirm = input(
                f"This will archive {ball_count} Ball and {copy_count} BallInstance rows, "
                "then EMPTY the live tables (and CASCADE-delete the rows listed above). "
                "Type 'yes' to continue: "
            )
            if confirm.strip().lower() != "yes":
                self.stdout.write("Aborted.")
                return

        started = time.monotonic()
        with transaction.atomic():
            # Block writers (the live bot catching/trading cards) for the whole
            # transaction, so no card can be created between the copy and the wipe
            # and get deleted without being archived. Stop the bot anyway.
            # lock_timeout makes this fail fast (and roll back) instead of waiting
            # forever behind another open transaction.
            with connection.cursor() as cur:
                cur.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
                cur.execute(
                    f"LOCK TABLE {BallInstance._meta.db_table}, {Ball._meta.db_table} IN EXCLUSIVE MODE"
                )
                # the wipe may legitimately take long once we hold the lock
                cur.execute("SET LOCAL lock_timeout = 0")

            # recount under the lock: these are the numbers the copy is verified against
            ball_count = Ball.objects.count()
            copy_count = BallInstance.objects.filter(deleted=False).count()
            legacy_before = (LegacyBall.objects.count(), LegacyBallInstance.objects.count())
            # only legacy balls created by THIS run have an id above this
            max_legacy_ball_id = LegacyBall.objects.aggregate(m=Max("id"))["m"] or 0

            self._archive_balls()
            self.stdout.write("Balls archived.")
            self._archive_instances(max_legacy_ball_id)
            self.stdout.write("Instances archived.")
            self._verify(ball_count, copy_count, legacy_before)
            self.stdout.write("Verification passed. Wiping live tables...")
            self._wipe_live_tables()

        elapsed = time.monotonic() - started
        self.stdout.write(self.style.SUCCESS(
            f"Archived {ball_count} balls and {copy_count} instances. Live tables cleared. ({elapsed:.0f}s)"
        ))
        self.stdout.write("Next: restart the bot, then run VACUUM ANALYZE on the live and legacy tables.")

    # ------------------------------------------------------------------- steps
    def _archive_balls(self) -> None:
        legacy_balls = [
            LegacyBall(
                original_id=b.id, country=b.country, health=b.health, attack=b.attack,
                rarity=b.rarity, position=b.position, regime_id=b.regime_id,
                economy_id=b.economy_id, emoji_id=b.emoji_id, wild_card=b.wild_card,
                collection_card=b.collection_card, credits=b.credits,
                capacity_name=b.capacity_name, capacity_description=b.capacity_description,
                capacity_logic=b.capacity_logic, short_name=b.short_name, created_at=b.created_at,
            )
            for b in Ball.objects.all().iterator(chunk_size=2000)
        ]
        LegacyBall.objects.bulk_create(legacy_balls, batch_size=2000)

    def _archive_instances(self, max_legacy_ball_id: int) -> None:
        bi, lbi, lb = (m._meta.db_table for m in (BallInstance, LegacyBallInstance, LegacyBall))
        with connection.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO {lbi}
                    (original_id, catch_date, health_bonus, attack_bonus, legacy_ball_id,
                     player_id, favorite, special_id, server_id, extra_data, archived_at)
                SELECT i.id, i.catch_date, i.health_bonus, i.attack_bonus, l.id,
                       i.player_id, i.favorite, i.special_id, i.server_id, i.extra_data, now()
                FROM {bi} i JOIN {lb} l ON l.original_id = i.ball_id
                WHERE NOT i.deleted AND l.id > %s
                """,
                [max_legacy_ball_id],
            )

    def _verify(self, ball_count: int, copy_count: int, legacy_before: tuple[int, int]) -> None:
        # compare what this run added (not totals) so a later season's archive,
        # appended next to an earlier one, verifies correctly
        got_balls = LegacyBall.objects.count() - legacy_before[0]
        got_instances = LegacyBallInstance.objects.count() - legacy_before[1]
        if got_balls != ball_count or got_instances != copy_count:
            raise CommandError(
                f"Verification failed (balls {got_balls}/{ball_count}, "
                f"instances {got_instances}/{copy_count}). Rolled back, nothing changed."
            )

    def _wipe_live_tables(self) -> None:
        # Chunked so Django's cascade collector never holds millions of rows in memory.
        # Keyset pagination (id > last_id): each chunk is an index range scan that
        # skips everything already deleted, so cost per chunk stays constant.
        last_id = 0
        deleted_so_far = 0
        while True:
            ids = list(
                BallInstance.objects.filter(id__gt=last_id)
                .order_by("id")
                .values_list("id", flat=True)[:WIPE_CHUNK]
            )
            if not ids:
                break
            BallInstance.objects.filter(id__in=ids).delete()
            last_id = ids[-1]
            deleted_so_far += len(ids)
            self.stdout.write(f"  wiped {deleted_so_far} instances...")
            self.stdout.flush()
        Ball.objects.all().delete()