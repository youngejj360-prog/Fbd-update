from __future__ import annotations

from datetime import timedelta
from typing import Iterable, cast

from django.contrib import admin
from django.core.cache import cache
from django.db import models
from django.utils.safestring import SafeText, mark_safe
from django.utils.timezone import now

from ballsdex.settings import settings


def transform_media(path: str) -> str:
    return path.replace("/static/uploads/", "").replace(
        "/ballsdex/core/image_generator/src/", "default/"
    )


def image_display(image_link: str) -> SafeText:
    return mark_safe(f'<img src="/media/{transform_media(image_link)}" width="80%" />')


class GuildConfig(models.Model):
    guild_id = models.BigIntegerField(unique=True, help_text="Discord guild ID")
    spawn_channel = models.BigIntegerField(
        blank=True, null=True, help_text="Discord channel ID where balls will spawn"
    )
    enabled = models.BooleanField(
        help_text="Whether the bot will spawn countryballs in this guild"
    )
    silent = models.BooleanField()

    def __str__(self) -> str:
        return str(self.guild_id)

    class Meta:
        managed = True
        db_table = "guildconfig"


class DonationPolicy(models.IntegerChoices):
    ALWAYS_ACCEPT = 1
    REQUEST_APPROVAL = 2
    ALWAYS_DENY = 3
    FRIENDS_ONLY = 4


class PrivacyPolicy(models.IntegerChoices):
    ALLOW = 1
    DENY = 2
    SAME_SERVER = 3
    FRIENDS = 4


class MentionPolicy(models.IntegerChoices):
    ALLOW = 1
    DENY = 2


class FriendPolicy(models.IntegerChoices):
    ALLOW = 1
    DENY = 2


class TradeCooldownPolicy(models.IntegerChoices):
    COOLDOWN = 1
    BYPASS = 2


class Player(models.Model):
    discord_id = models.BigIntegerField(unique=True, help_text="Discord user ID")
    donation_policy = models.SmallIntegerField(
        choices=DonationPolicy.choices, help_text="How you want to handle donations"
    )
    privacy_policy = models.SmallIntegerField(
        choices=PrivacyPolicy.choices, help_text="How you want to handle inventory privacy"
    )
    mention_policy = models.SmallIntegerField(
        choices=MentionPolicy.choices, help_text="Control the bot's mentions"
    )
    friend_policy = models.SmallIntegerField(
        choices=FriendPolicy.choices, help_text="Open or close your friend requests"
    )
    trade_cooldown_policy = models.SmallIntegerField(
        choices=TradeCooldownPolicy.choices, help_text="To bypass or not the trade cooldown"
    )
    pack_balance = models.IntegerField(
        default=0,
        help_text="Persistent economy currency balance, spent on packs and transfer market. "
        "Survives bot restarts.",
    )
    market_dm_enabled = models.BooleanField(
        default=True,
        help_text="DM the player when one of their transfer market listings sells",
    )
    daily_window_start = models.DateTimeField(
        blank=True,
        null=True,
        help_text="Start of the current 24h /packs daily window. Null means no window is open.",
    )
    daily_claims_used = models.SmallIntegerField(
        default=0, help_text="Daily pack uses spent in the current daily window"
    )
    last_weekly_claim = models.DateTimeField(
        blank=True, null=True, help_text="When the last successful /packs weekly claim happened"
    )
    extra_data = models.JSONField(blank=True, default=dict)

    def is_blacklisted(self) -> bool:
        blacklist = cast(
            list[int],
            cache.get_or_set(
                "blacklist",
                BlacklistedID.objects.all().values_list("discord_id", flat=True),
                timeout=300,
            ),
        )
        return self.discord_id in blacklist

    def __str__(self) -> str:
        prefix = "🚫 " if self.is_blacklisted() else ""
        return f"{prefix}#{self.pk} ({self.discord_id})"


    class Meta:
        managed = True
        db_table = "player"


class Economy(models.Model):
    name = models.CharField(max_length=64)
    icon = models.ImageField(max_length=200, help_text="512x512 PNG image")

    def __str__(self) -> str:
        return self.name

    class Meta:
        managed = True
        db_table = "economy"
        verbose_name_plural = "economies"


class Regime(models.Model):
    name = models.CharField(max_length=64)
    background = models.ImageField(max_length=200, help_text="1428x2000 PNG image")
    match_card = models.ImageField(
        max_length=200,
        blank=True,
        null=True,
        help_text="Card frame image used on the Starting XI match pitch (transparent PNG)",
    )
    def __str__(self) -> str:
        return self.name

    class Meta:
        managed = True
        db_table = "regime"


class Special(models.Model):
    name = models.CharField(max_length=64)
    catch_phrase = models.CharField(
        max_length=128,
        blank=True,
        null=True,
        help_text="Sentence sent in bonus when someone catches a special card",
    )
    start_date = models.DateTimeField(
        blank=True, null=True, help_text="Start time of the event. If blank, starts immediately"
    )
    end_date = models.DateTimeField(
        blank=True, null=True, help_text="End time of the event. If blank, the event is permanent"
    )
    rarity = models.FloatField(
        help_text="Value between 0 and 1, chances of using this special background."
    )
    emoji = models.CharField(
        max_length=20,
        blank=True,
        null=True,
        help_text="Either a unicode character or a discord emoji ID",
    )
    background = models.ImageField(
        max_length=200, blank=True, null=True, help_text="1428x2000 PNG image"
    )
    tradeable = models.BooleanField(
        help_text="Whether balls of this event can be traded", default=True
    )
    hidden = models.BooleanField(help_text="Hides the event from user commands", default=False)
    credits = models.CharField(
        max_length=64, help_text="Author of the special event artwork", null=True
    )

    def __str__(self) -> str:
        return self.name

    class Meta:
        managed = True
        db_table = "special"


class Position(models.TextChoices):
    NA = "N/A", "Not Assigned"
    GK = "GK", "Goalkeeper"
    CB = "CB", "Centre-Back"
    LB = "LB", "Left-Back"
    RB = "RB", "Right-Back"
    LWB = "LWB", "Left Wing-Back"
    RWB = "RWB", "Right Wing-Back"
    CDM = "CDM", "Defensive Midfielder"
    CM = "CM", "Central Midfielder"
    CAM = "CAM", "Attacking Midfielder"
    LM = "LM", "Left Midfielder"
    RM = "RM", "Right Midfielder"
    LW = "LW", "Left Winger"
    RW = "RW", "Right Winger"
    ST = "ST", "Striker"
    CF = "CF", "Centre-Forward"


class Ball(models.Model):
    country = models.CharField(unique=True, max_length=48, verbose_name="Name")
    health = models.IntegerField(help_text="Ball health stat")
    attack = models.IntegerField(help_text="Ball attack stat")
    rarity = models.FloatField(help_text="Rarity of this ball")
    position = models.CharField(
        max_length=4,
        choices=Position.choices,
        default=Position.NA,
        help_text="Footballer's position, used for the Starting XI match system",
    )
    emoji_id = models.BigIntegerField(help_text="Emoji ID for this ball")
    wild_card = models.ImageField(
        max_length=200,
        help_text="Image used when a new ball spawns in the wild",
    )
    collection_card = models.ImageField(
        max_length=200, help_text="Image used when displaying balls"
    )
    credits = models.CharField(max_length=64, help_text="Author of the collection artwork")
    capacity_name = models.CharField(max_length=64, help_text="Name of the countryball's capacity")
    capacity_description = models.CharField(
        max_length=256, help_text="Description of the countryball's capacity"
    )
    capacity_logic = models.JSONField(
        help_text="Effect of this capacity", blank=True, default=dict
    )
    enabled = models.BooleanField(
        help_text="Enables spawning and show in completion", default=True
    )
    short_name = models.CharField(
        max_length=24,
        blank=True,
        null=True,
        help_text="An alternative shorter name used only when generating the card, "
        "if the base name is too long.",
    )
    catch_names = models.TextField(
        blank=True,
        null=True,
        help_text="Additional possible names for catching this ball, separated by semicolons",
    )
    tradeable = models.BooleanField(
        help_text="Whether this ball can be traded with others", default=True
    )
    hidden_from_packs = models.BooleanField(
        default=False,
        help_text="If enabled, this footballer is excluded from shop pack draws.",
    )
    hidden_from_spawn = models.BooleanField(
        default=False,
        help_text="If enabled, this footballer is excluded from /spawn, /spawnrare, and "
        "/spawnregime (including automatic wild spawns).",
    )
    economy = models.ForeignKey(
        Economy,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        help_text="Economical regime of this country",
    )
    economy_id: int | None
    regime = models.ForeignKey(
        Regime, on_delete=models.CASCADE, help_text="Political regime of this country"
    )
    regime_id: int
    created_at = models.DateTimeField(blank=True, null=True, auto_now_add=True, editable=False)
    translations = models.TextField(blank=True, null=True)

    def __str__(self) -> str:
        return self.country

    @admin.display(description="Current collection card")
    def collection_image(self) -> SafeText:
        return image_display(str(self.collection_card))

    @admin.display(description="Current spawn asset")
    def spawn_image(self) -> SafeText:
        return image_display(str(self.wild_card))

    def save(
        self,
        force_insert: bool = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:

        def lower_catch_names(names: str | None) -> str | None:
            if names:
                return ";".join([x.strip() for x in names.split(";")]).lower()

        self.catch_names = lower_catch_names(self.catch_names)
        self.translations = lower_catch_names(self.translations)

        return super().save(force_insert, force_update, using, update_fields)

    class Meta:
        managed = True
        db_table = "ball"
        verbose_name = settings.collectible_name
        verbose_name_plural = settings.plural_collectible_name


class BallInstance(models.Model):
    catch_date = models.DateTimeField()
    health_bonus = models.IntegerField()
    attack_bonus = models.IntegerField()
    ball = models.ForeignKey(Ball, on_delete=models.CASCADE)
    ball_id: int
    player = models.ForeignKey(Player, on_delete=models.CASCADE)
    player_id: int
    trade_player = models.ForeignKey(
        Player,
        on_delete=models.SET_NULL,
        related_name="ballinstance_trade_player_set",
        blank=True,
        null=True,
    )
    trade_player_id: int | None
    favorite = models.BooleanField()
    special = models.ForeignKey(Special, on_delete=models.SET_NULL, blank=True, null=True)
    special_id: int | None
    server_id = models.BigIntegerField(
        blank=True, null=True, help_text="Discord server ID where this ball was caught"
    )
    tradeable = models.BooleanField()
    extra_data = models.JSONField(blank=True, default=dict)
    locked = models.DateTimeField(
        blank=True, null=True, help_text="If the instance was locked for a trade and when"
    )
    spawned_time = models.DateTimeField(blank=True, null=True)
    deleted = models.BooleanField(
        default=False,
        help_text="Whether this instance was deleted or not.",
    )

    def __str__(self) -> str:
        text = ""
        if self.deleted:
            text += "\N{NO ENTRY SIGN}"
        if self.locked and self.locked > now() - timedelta(minutes=30):
            text += "🔒"
        if self.favorite:
            text += settings.favorited_collectible_emoji
        if text:
            text += " "
        if self.special:
            text += self.special.emoji or ""
        return f"{text}#{self.pk:0X} {self.ball.country}"

    @admin.display(description="Countryball")
    def description(self) -> SafeText:
        text = str(self)
        emoji = f'<img src="https://cdn.discordapp.com/emojis/{self.ball.emoji_id}.png?size=20" />'
        return mark_safe(f"{emoji} {text} ATK:{self.attack_bonus:+d}% HP:{self.health_bonus:+d}%")

    @admin.display(description="Time to catch")
    def catch_time(self):
        if self.spawned_time:
            return str(self.catch_date - self.spawned_time)
        return "-"

    class Meta:
        managed = True
        db_table = "ballinstance"
        unique_together = (("player", "id"),)
        verbose_name = f"{settings.collectible_name} instance"
        indexes = [models.Index(fields=("deleted",))]


class BlacklistedID(models.Model):
    discord_id = models.BigIntegerField(unique=True, help_text="Discord user ID")
    reason = models.TextField(blank=True, null=True)
    date = models.DateTimeField(blank=True, null=True, auto_now_add=True)
    moderator_id = models.BigIntegerField(blank=True, null=True)

    class Meta:
        managed = True
        db_table = "blacklistedid"


class BlacklistedGuild(models.Model):
    discord_id = models.BigIntegerField(unique=True, help_text="Discord Guild ID")
    reason = models.TextField(blank=True, null=True)
    date = models.DateTimeField(blank=True, null=True, auto_now_add=True)
    moderator_id = models.BigIntegerField(blank=True, null=True)

    class Meta:
        managed = True
        db_table = "blacklistedguild"


class BlacklistHistory(models.Model):
    discord_id = models.BigIntegerField(help_text="Discord ID")
    moderator_id = models.BigIntegerField(help_text="Discord Moderator ID")
    reason = models.TextField(blank=True, null=True)
    date = models.DateTimeField(auto_now_add=True, editable=False)
    id_type = models.CharField(max_length=64, default="user")
    action_type = models.CharField(max_length=64, default="blacklist")

    class Meta:
        managed = True
        db_table = "blacklisthistory"
        verbose_name_plural = "blacklisthistories"


class Trade(models.Model):
    date = models.DateTimeField(auto_now_add=True, editable=False)
    player1 = models.ForeignKey(Player, on_delete=models.CASCADE)
    player1_id: int
    player2 = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="trade_player2_set")
    player2_id: int
    tradeobject_set: models.QuerySet[TradeObject]

    def __str__(self) -> str:
        return f"Trade #{self.pk:0X}"

    class Meta:
        managed = True
        db_table = "trade"


class TradeObject(models.Model):
    ballinstance = models.ForeignKey(BallInstance, on_delete=models.CASCADE)
    ballinstance_id: int
    player = models.ForeignKey(Player, on_delete=models.CASCADE)
    player_id: int
    trade = models.ForeignKey(Trade, on_delete=models.CASCADE)
    trade_id: int

    class Meta:
        managed = True
        db_table = "tradeobject"


class Friendship(models.Model):
    since = models.DateTimeField(auto_now_add=True, editable=False)
    player1 = models.ForeignKey(Player, on_delete=models.CASCADE)
    player1_id: int
    player2 = models.ForeignKey(
        Player, on_delete=models.CASCADE, related_name="friendship_player2_set"
    )
    player2_id: int

    class Meta:
        managed = True
        db_table = "friendship"


class Block(models.Model):
    date = models.DateTimeField(auto_now_add=True, editable=False)
    player1 = models.ForeignKey(Player, on_delete=models.CASCADE)
    player1_id: int
    player2 = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="block_player2_set")
    player2_id: int

    class Meta:
        managed = True
        db_table = "block"


class XiTeam(models.Model):
    """A saved Starting XI team, built via the /xi command group."""

    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="xi_teams")
    player_id: int
    name = models.CharField(max_length=32, help_text="Name given to this saved team")
    formation = models.CharField(max_length=16, default="4-3-3")
    tactic = models.CharField(max_length=16, default="Balanced")
    slots = models.JSONField(
        default=dict,
        help_text=(
            "Maps slot index (0-10, 0 is always GK) to the BallInstance id "
            "placed in that slot."
        ),
    )
    is_active = models.BooleanField(
        default=False, help_text="Whether this is the player's active match team"
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)

    def __str__(self) -> str:
        return f"{self.name} ({self.player_id})"

    class Meta:
        managed = True
        db_table = "xiteam"
        unique_together = ("player", "name")


class MatchGame(models.Model):
    """A single simulated Starting XI match between two players."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        DECLINED = "declined", "Declined"
        EXPIRED = "expired", "Expired"
        COMPLETED = "completed", "Completed"

    guild_id = models.BigIntegerField(help_text="Discord guild ID the match was played in")
    channel_id = models.BigIntegerField(null=True, blank=True)
    player1 = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="matches_as_p1")
    player1_id: int
    player2 = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="matches_as_p2")
    player2_id: int
    team1 = models.ForeignKey(XiTeam, on_delete=models.SET_NULL, null=True, related_name="+")
    team1_id: int | None
    team2 = models.ForeignKey(XiTeam, on_delete=models.SET_NULL, null=True, related_name="+")
    team2_id: int | None
    score1 = models.SmallIntegerField(default=0)
    score2 = models.SmallIntegerField(default=0)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    completed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"Match #{self.pk}: {self.player1_id} vs {self.player2_id}"

    class Meta:
        managed = True
        db_table = "matchgame"


class MatchEvent(models.Model):
    """A single narrated event (goal, miss, save, card...) inside a MatchGame."""

    class EventType(models.TextChoices):
        GOAL = "goal", "Goal"
        MISS = "miss", "Miss"
        SAVE = "save", "Save"
        CARD = "card", "Card"
        FOUL = "foul", "Foul"

    match = models.ForeignKey(MatchGame, on_delete=models.CASCADE, related_name="events")
    match_id: int
    minute = models.SmallIntegerField()
    event_type = models.CharField(max_length=8, choices=EventType.choices)
    team = models.ForeignKey(XiTeam, on_delete=models.SET_NULL, null=True, related_name="+")
    team_id: int | None
    ball_instance = models.ForeignKey(
        BallInstance, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    ball_instance_id: int | None
    related_ball_instance = models.ForeignKey(
        BallInstance, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    related_ball_instance_id: int | None
    description = models.TextField()
    order = models.SmallIntegerField(default=0, help_text="Tie-break ordering within a minute")

    class Meta:
        managed = True
        db_table = "matchevent"
        ordering = ["minute", "order"]


class PackType(models.Model):
    name = models.CharField(max_length=64, unique=True, help_text="Name of the pack")
    description = models.CharField(max_length=256, default="", blank=True)
    cost = models.IntegerField(default=1000, help_text="Currency cost per pack")
    rarity = models.CharField(max_length=32, default="Common", help_text="Rarity tier")
    card_count = models.IntegerField(default=1, help_text="Number of cards granted per pack")
    daily_limit = models.IntegerField(default=10, help_text="Daily purchase/opening limit per user")
    is_permanent = models.BooleanField(default=False, help_text="Is permanent default shop pack")
    active = models.BooleanField(default=True, help_text="Available in shop")
    special_event = models.ForeignKey(
        "Special", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    min_rarity = models.FloatField(default=0.0)
    max_rarity = models.FloatField(default=100.0)
    emoji = models.CharField(
        max_length=20,
        blank=True,
        null=True,
        help_text="Either a unicode character or a Discord emoji ID, shown next to this pack",
    )
    special_chance_modifier = models.FloatField(
        default=1.0,
        help_text=(
            "Multiplier applied to each active special's roll chance when opening this pack "
            "(1.0 = normal odds, 0 = never, 2.0 = double odds). Ignored if special_event is set."
        ),
    )
    expires_at = models.DateTimeField(
        blank=True,
        null=True,
        help_text="If set, this pack stops being purchasable after this time (already-owned packs can still be opened)",
    )
    rarity_weight_min = models.FloatField(
        default=1.0,
        help_text=(
            "Draw weight given to the ball at this pack's min_rarity edge (the rarest ball "
            "in its pool). Weight scales smoothly up to rarity_weight_max at max_rarity."
        ),
    )
    rarity_weight_max = models.FloatField(
        default=100.0,
        help_text=(
            "Draw weight given to the ball at this pack's max_rarity edge (the most common "
            "ball in its pool). Higher relative to rarity_weight_min = rarer balls pulled less."
        ),
    )
    regime = models.ForeignKey(
        "Regime",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="If set, this pack only draws footballers from this regime",
    )
    purchase_limit_enabled = models.BooleanField(
        default=False,
        help_text="When checked, purchase_limit caps total packs bought across all users",
    )
    purchase_limit = models.IntegerField(
        default=0,
        help_text="Max packs of this type that can ever be bought across all users "
        "(only enforced when 'Limit total purchases' is checked)",
    )
    total_purchased = models.IntegerField(
        default=0, help_text="Total packs of this type purchased so far"
    )
    per_user_limit_enabled = models.BooleanField(
        default=False,
        help_text="When checked, per_user_limit caps how many packs each user can ever buy",
    )
    per_user_limit = models.IntegerField(
        default=0,
        help_text="Max packs of this type a single user can ever buy "
        "(only enforced when 'Limit per user' is checked)",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        managed = True
        db_table = "packtype"

    def __str__(self) -> str:
        return f"{self.name} ({self.rarity})"


class UserPack(models.Model):
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="user_packs")
    pack_type = models.ForeignKey(PackType, on_delete=models.CASCADE, related_name="user_inventories")
    quantity = models.IntegerField(default=0)
    lifetime_purchased = models.IntegerField(
        default=0,
        help_text="Total packs of this type this player has ever bought "
        "(used for per-user permanent purchase limits)",
    )

    class Meta:
        managed = True
        db_table = "userpack"
        unique_together = ("player", "pack_type")

    def __str__(self) -> str:
        return f"{self.player_id} - {self.pack_type_id}: {self.quantity}"


class UserPackDailyUsage(models.Model):
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="+")
    pack_type = models.ForeignKey(PackType, on_delete=models.CASCADE, related_name="+")
    bought_count = models.IntegerField(default=0)
    last_reset_date = models.DateField(auto_now=True)

    class Meta:
        managed = True
        db_table = "userpackdailyusage"
        unique_together = ("player", "pack_type")


class MarketListing(models.Model):
    """One row per time a card is put on the transfer market.

    ball_instance is a ForeignKey (not OneToOne) so a card can be listed again after a
    previous listing was sold, removed or expired. The partial unique constraint below
    still guarantees at most one ACTIVE listing per card.
    """

    seller = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="market_listings")
    ball_instance = models.ForeignKey(
        BallInstance, on_delete=models.CASCADE, related_name="market_listings"
    )
    buyer = models.ForeignKey(
        Player,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="market_purchases",
    )
    price = models.IntegerField(help_text="Price in currency")
    fee = models.IntegerField(default=0, help_text="Fee taken from the seller when it sold")
    status = models.CharField(
        max_length=32,
        default="ACTIVE",
        help_text="ACTIVE, SOLD, REMOVED, EXPIRED or CANCELLED (set CANCELLED to force-cancel)",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    removed_at = models.DateTimeField(null=True, blank=True)
    sold_at = models.DateTimeField(null=True, blank=True)
    card_unlocked = models.BooleanField(
        default=False,
        help_text="Whether the card's tradeable lock was released after this listing ended",
    )

    class Meta:
        managed = True
        db_table = "marketlisting"
        constraints = [
            models.UniqueConstraint(
                fields=["ball_instance"],
                condition=models.Q(status="ACTIVE"),
                name="marketlisting_one_active_per_card",
            )
        ]

    def __str__(self) -> str:
        return f"Listing #{self.pk}: Card #{self.ball_instance_id} for {self.price} currency"


# ---------------------------------------------------------------------------
# Append this whole block to the end of admin_panel/bd_models/models.py
# ---------------------------------------------------------------------------
#
# Legacy (Season 1 archive) models — physically separate tables.
# Populated once by `python manage.py archive_legacy_season`.
# Read-only by convention: nothing in the live bot/panel code writes to
# these after the archive command runs. They exist purely so players can
# still look up what they owned in Season 1, and so Season 1 data can never
# collide with, or be picked up by, Season 2's spawn/pack/market/trade logic
# — those all query the live Ball/BallInstance tables exclusively.


class LegacyBall(models.Model):
    """Frozen snapshot of a Season 1 Ball row, keyed by its original id.

    Fields are copied by value at archive time (not FK'd to the live Ball
    table), because the live Ball table gets wiped and repopulated with
    Season 2's roster — a live FK would break or silently repoint once that
    happens.
    """

    original_id = models.IntegerField(unique=True, help_text="Ball.id in Season 1")
    country = models.CharField(max_length=48)
    health = models.IntegerField()
    attack = models.IntegerField()
    rarity = models.FloatField()
    position = models.CharField(max_length=4, default=Position.NA)
    regime = models.ForeignKey(
        "bd_models.Regime", on_delete=models.CASCADE, related_name="+", null=True,
    )
    economy = models.ForeignKey(
        "bd_models.Economy", on_delete=models.SET_NULL, related_name="+", blank=True, null=True,
    )
    emoji_id = models.BigIntegerField()
    wild_card = models.ImageField(max_length=200, blank=True, null=True)
    collection_card = models.ImageField(max_length=200, blank=True, null=True)
    credits = models.CharField(max_length=64)
    capacity_name = models.CharField(max_length=64)
    capacity_description = models.CharField(max_length=256)
    capacity_logic = models.JSONField(blank=True, default=dict)
    short_name = models.CharField(max_length=24, blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True, help_text="Original Ball.created_at")
    archived_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        managed = True
        db_table = "legacyball"
        verbose_name = "Legacy Ball (Season 1)"
        verbose_name_plural = "Legacy Balls (Season 1)"

    def __str__(self) -> str:
        return f"[S1] {self.country}"

    @admin.display(description="Current collection card")
    def collection_image(self) -> SafeText:
        return image_display(str(self.collection_card))


class LegacyBallInstance(models.Model):
    """Frozen snapshot of a Season 1 BallInstance row.

    `player` stays a live FK — players/accounts persist across seasons, only
    their card ownership gets archived. `legacy_ball` points at the frozen
    LegacyBall snapshot, never the live Ball table.
    """

    original_id = models.IntegerField(unique=True, help_text="BallInstance.id in Season 1")
    catch_date = models.DateTimeField()
    health_bonus = models.IntegerField()
    attack_bonus = models.IntegerField()
    legacy_ball = models.ForeignKey(
        LegacyBall, on_delete=models.CASCADE, related_name="instances"
    )
    legacy_ball_id: int
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="legacy_instances")
    player_id: int
    favorite = models.BooleanField(default=False)
    special = models.ForeignKey(
        Special, on_delete=models.SET_NULL, blank=True, null=True, related_name="+"
    )
    special_id: int | None
    server_id = models.BigIntegerField(blank=True, null=True)
    extra_data = models.JSONField(blank=True, default=dict)
    archived_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        managed = True
        db_table = "legacyballinstance"
        verbose_name = "Legacy Card Instance (Season 1)"
        verbose_name_plural = "Legacy Card Instances (Season 1)"
        indexes = [models.Index(fields=("player",))]

    def __str__(self) -> str:
        return f"[S1] #{self.original_id:0X} {self.legacy_ball.country}"