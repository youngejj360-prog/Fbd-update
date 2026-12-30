from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from enum import IntEnum
from io import BytesIO
from typing import TYPE_CHECKING, Iterable, Tuple, Type

import discord
from discord.utils import format_dt
from tortoise import exceptions, fields, manager, models, signals, timezone, validators
from tortoise.contrib.postgres.indexes import PostgreSQLIndex
from tortoise.expressions import Q

from ballsdex.core.image_generator.image_gen import draw_card
from ballsdex.settings import settings

if TYPE_CHECKING:
    from tortoise.backends.base.client import BaseDBAsyncClient
    from tortoise.queryset import QuerySet

    from ballsdex.core.bot import BallsDexBot


balls: dict[int, Ball] = {}
regimes: dict[int, Regime] = {}
economies: dict[int, Economy] = {}
specials: dict[int, Special] = {}


async def lower_catch_names(
    model: Type[Ball],
    instance: Ball,
    created: bool,
    using_db: "BaseDBAsyncClient | None" = None,
    update_fields: Iterable[str] | None = None,
):
    if instance.catch_names:
        instance.catch_names = ";".join(
            [x.strip() for x in instance.catch_names.split(";")]
        ).lower()


async def lower_translations(
    model: Type[Ball],
    instance: Ball,
    created: bool,
    using_db: "BaseDBAsyncClient | None" = None,
    update_fields: Iterable[str] | None = None,
):
    if instance.translations:
        instance.translations = ";".join(
            [x.strip() for x in instance.translations.split(";")]
        ).lower()


class DiscordSnowflakeValidator(validators.Validator):
    def __call__(self, value: int):
        if not 17 <= len(str(value)) <= 19:
            raise exceptions.ValidationError("Discord IDs are between 17 and 19 characters long")


class GuildConfig(models.Model):
    guild_id = fields.BigIntField(
        description="Discord guild ID", unique=True, validators=[DiscordSnowflakeValidator()]
    )
    spawn_channel = fields.BigIntField(
        description="Discord channel ID where balls will spawn", null=True
    )
    enabled = fields.BooleanField(
        description="Whether the bot will spawn countryballs in this guild", default=True
    )
    # this option is currently disabled
    silent = fields.BooleanField(
        description="Whether the responses of guesses get sent as ephemeral or not",
        default=False,
    )


class Regime(models.Model):
    name = fields.CharField(max_length=64)
    background = fields.CharField(max_length=200, description="1428x2000 PNG image")
    match_card = fields.CharField(
        max_length=200,
        null=True,
        default=None,
        description="Card frame image used on the Starting XI match pitch",
    )


class Economy(models.Model):
    name = fields.CharField(max_length=64)
    icon = fields.CharField(max_length=200, description="512x512 PNG image")

    def __str__(self):
        return self.name


class Special(models.Model):
    name = fields.CharField(max_length=64)
    catch_phrase = fields.CharField(
        max_length=128,
        description="Sentence sent in bonus when someone catches a special card",
        null=True,
        default=None,
    )
    start_date = fields.DatetimeField(null=True, default=None)
    end_date = fields.DatetimeField(null=True, default=None)
    rarity = fields.FloatField(
        description="Value between 0 and 1, chances of using this special background."
    )
    background = fields.CharField(max_length=200, description="1428x2000 PNG image", null=True)
    emoji = fields.CharField(
        max_length=20,
        description="Either a unicode character or a discord emoji ID",
        null=True,
    )
    tradeable = fields.BooleanField(default=True)
    hidden = fields.BooleanField(default=False, description="Hides the event from user commands")
    credits = fields.CharField(
        max_length=64, description="Author of the special event artwork", null=True
    )

    def __str__(self) -> str:
        return self.name


class Ball(models.Model):
    regime_id: int
    economy_id: int

    country = fields.CharField(max_length=48, unique=True, description="Name of this countryball")
    short_name = fields.CharField(
        max_length=24,
        null=True,
        default=None,
        description="Alternative shorter name to be used in card design, "
        "12 characters max, optional",
    )
    catch_names = fields.TextField(
        null=True,
        default=None,
        description="Additional possible names for catching this ball, separated by semicolons",
    )
    translations = fields.TextField(
        null=True,
        default=None,
        description="Translations for the country name, separated by semicolons",
    )
    regime: fields.ForeignKeyRelation[Regime] = fields.ForeignKeyField(
        "models.Regime", description="Political regime of this country", on_delete=fields.CASCADE
    )
    economy: fields.ForeignKeyRelation[Economy] | None = fields.ForeignKeyField(
        "models.Economy",
        description="Economical regime of this country",
        on_delete=fields.SET_NULL,
        null=True,
    )
    health = fields.IntField(description="Ball health stat")
    attack = fields.IntField(description="Ball attack stat")
    rarity = fields.FloatField(
        description="Rarity of this ball. "
        "Higher number means more likely to spawn, 0 is unspawnable."
    )
    position = fields.CharField(
        max_length=4,
        default="N/A",
        description="Footballer's position, used for the Starting XI match system",
    )
    enabled = fields.BooleanField(
        default=True, description="Disabled balls will never spawn or show up in completion."
    )
    tradeable = fields.BooleanField(
        default=True, description="Controls whether this ball can be traded or donated."
    )
    hidden_from_packs = fields.BooleanField(
        default=False,
        description="If enabled, this footballer is excluded from shop pack draws.",
    )
    hidden_from_spawn = fields.BooleanField(
        default=False,
        description="If enabled, this footballer is excluded from /spawn, /spawnrare, and "
        "/spawnregime (including automatic wild spawns).",
    )
    emoji_id = fields.BigIntField(
        description="Emoji ID for this ball", validators=[DiscordSnowflakeValidator()]
    )
    wild_card = fields.CharField(
        max_length=200, description="Image used when a new ball spawns in the wild"
    )
    collection_card = fields.CharField(
        max_length=200, description="Image used when displaying balls"
    )
    credits = fields.CharField(max_length=64, description="Author of the collection artwork")
    capacity_name = fields.CharField(
        max_length=64, description="Name of the countryball's ability"
    )
    capacity_description = fields.CharField(
        max_length=256, description="Description of the countryball's ability"
    )
    capacity_logic = fields.JSONField(description="Effect of this capacity", default={})
    created_at = fields.DatetimeField(auto_now_add=True, null=True)

    instances: fields.BackwardFKRelation[BallInstance]

    def __str__(self) -> str:
        return self.country

    @property
    def cached_regime(self) -> Regime:
        return regimes.get(self.regime_id, self.regime)

    @property
    def cached_economy(self) -> Economy | None:
        return economies.get(self.economy_id, self.economy)


Ball.register_listener(signals.Signals.pre_save, lower_catch_names)
Ball.register_listener(signals.Signals.pre_save, lower_translations)


class BallInstanceManager(manager.Manager):
    def get_queryset(self) -> "QuerySet":
        return super().get_queryset().filter(deleted=False)


class BallInstance(models.Model):
    ball_id: int
    special_id: int
    trade_player_id: int

    ball: fields.ForeignKeyRelation[Ball] = fields.ForeignKeyField("models.Ball")
    player: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="balls"
    )  # type: ignore
    catch_date = fields.DatetimeField(auto_now_add=True)
    spawned_time = fields.DatetimeField(null=True)
    server_id = fields.BigIntField(
        description="Discord server ID where this ball was caught", null=True
    )
    special: fields.ForeignKeyRelation[Special] | None = fields.ForeignKeyField(
        "models.Special", null=True, default=None, on_delete=fields.SET_NULL
    )
    health_bonus = fields.IntField(default=0)
    attack_bonus = fields.IntField(default=0)
    trade_player: fields.ForeignKeyRelation[Player] | None = fields.ForeignKeyField(
        "models.Player", null=True, default=None, on_delete=fields.SET_NULL
    )
    
    # -------- THE FIX IS HERE --------
    favorite = fields.BooleanField(default=False, index=True)
    # ---------------------------------
    
    tradeable = fields.BooleanField(default=True)
    locked: fields.Field[datetime] = fields.DatetimeField(
        description="If the instance was locked for a trade and when",
        null=True,
        default=None,
    )
    extra_data = fields.JSONField(default={})
    deleted = fields.BooleanField(
        default=False, description="Whether this instance was deleted or not."
    )

    all_objects = manager.Manager()

    class Meta:
        unique_together = ("player", "id")
        indexes = [
            PostgreSQLIndex(fields=("ball_id",)),
            PostgreSQLIndex(fields=("player_id",)),
            PostgreSQLIndex(fields=("special_id",)),
        ]
        manager = BallInstanceManager()

    @property
    def is_tradeable(self) -> bool:
        return (
            self.tradeable
            and self.countryball.tradeable
            and getattr(self.specialcard, "tradeable", True)
        )

    @property
    def attack(self) -> int:
        bonus = int(self.countryball.attack * self.attack_bonus * 0.01)
        return self.countryball.attack + bonus

    @property
    def health(self) -> int:
        bonus = int(self.countryball.health * self.health_bonus * 0.01)
        return self.countryball.health + bonus

    @property
    def special_card(self) -> str | None:
        if self.specialcard:
            return self.specialcard.background or self.countryball.collection_card

    @property
    def countryball(self) -> Ball:
        return balls.get(self.ball_id, self.ball)

    @property
    def specialcard(self) -> Special | None:
        return specials.get(self.special_id, self.special)

    def __str__(self) -> str:
        return self.to_string()

    def to_string(self, bot: discord.Client | None = None, is_trade: bool = False) -> str:
        emotes = ""
        if bot and self.pk in bot.locked_balls and not is_trade:  # type: ignore
            emotes += "🔒"
        if self.favorite and not is_trade:
            emotes += settings.favorited_collectible_emoji
        if emotes:
            emotes += " "
        if self.specialcard:
            emotes += self.special_emoji(bot)
        country = (
            self.countryball.country
            if isinstance(self.countryball, Ball)
            else f"<Ball {self.ball_id}>"
        )
        return f"{emotes}#{self.pk:0X} {country}"

    def special_emoji(self, bot: discord.Client | None, use_custom_emoji: bool = True) -> str:
        if self.specialcard:
            if not use_custom_emoji:
                return "⚡ "
            special_emoji = ""
            try:
                emoji_id = int(self.specialcard.emoji)
                special_emoji = bot.get_emoji(emoji_id) if bot else "⚡ "
            except ValueError:
                special_emoji = self.specialcard.emoji
            except TypeError:
                return ""
            if special_emoji:
                return f"{special_emoji} "
        return ""

    def description(
        self,
        *,
        short: bool = False,
        include_emoji: bool = False,
        bot: discord.Client | None = None,
        is_trade: bool = False,
    ) -> str:
        text = self.to_string(bot, is_trade=is_trade)
        if not short:
            text += f" ATK:{self.attack_bonus:+d}% HP:{self.health_bonus:+d}%"
        if include_emoji:
            if not bot:
                raise TypeError(
                    "You need to provide the bot argument when using with include_emoji=True"
                )
            if isinstance(self.countryball, Ball):
                emoji = bot.get_emoji(self.countryball.emoji_id)
                if emoji:
                    text = f"{emoji} {text}"
        return text

    def draw_card(self) -> BytesIO:
        image, kwargs = draw_card(self)
        buffer = BytesIO()
        image.save(buffer, **kwargs)
        buffer.seek(0)
        image.close()
        return buffer

    async def prepare_for_message(
        self, interaction: discord.Interaction["BallsDexBot"]
    ) -> Tuple[str, discord.File, discord.ui.View]:
        # message content
        trade_content = ""
        await self.fetch_related("trade_player", "special")
        if self.trade_player:
            original_player = None
            # we want to avoid calling fetch_user if possible (heavily rate-limited call)
            if interaction.guild:
                try:
                    original_player = await interaction.guild.fetch_member(
                        int(self.trade_player.discord_id)
                    )
                except discord.NotFound:
                    pass
            elif original_player is None:  # try again if not found in guild
                try:
                    original_player = await interaction.client.fetch_user(
                        int(self.trade_player.discord_id)
                    )
                except discord.NotFound:
                    pass

            original_player_name = (
                original_player.name
                if original_player
                else f"user with ID {self.trade_player.discord_id}"
            )
            trade_content = f"Obtained by trade with {original_player_name}.\n"
        content = (
            f"**{self.countryball.country} - Info**\n"
            f"ID: `#{self.pk:0X}`\n"
            f"Caught on {format_dt(self.catch_date)} ({format_dt(self.catch_date, style='R')}).\n"
            f"{trade_content}\n"
            f"ATK: {self.attack} ({self.attack_bonus:+d}%)\n"
            f"HP: {self.health} ({self.health_bonus:+d}%)"
        )

        # draw image
        with ThreadPoolExecutor() as pool:
            buffer = await interaction.client.loop.run_in_executor(pool, self.draw_card)

        view = discord.ui.View()
        return content, discord.File(buffer, "card.webp"), view

    async def lock_for_trade(self):
        self.locked = timezone.now()
        await self.save(update_fields=("locked",))

    async def unlock(self):
        self.locked = None  # type: ignore
        await self.save(update_fields=("locked",))

    async def is_locked(self):
        await self.refresh_from_db(fields=("locked",))
        self.locked
        return self.locked is not None and (self.locked + timedelta(minutes=30)) > timezone.now()


class DonationPolicy(IntEnum):
    ALWAYS_ACCEPT = 1
    REQUEST_APPROVAL = 2
    ALWAYS_DENY = 3
    FRIENDS_ONLY = 4


class PrivacyPolicy(IntEnum):
    ALLOW = 1
    DENY = 2
    SAME_SERVER = 3
    FRIENDS = 4


class MentionPolicy(IntEnum):
    ALLOW = 1
    DENY = 2


class FriendPolicy(IntEnum):
    ALLOW = 1
    DENY = 2


class TradeCooldownPolicy(IntEnum):
    COOLDOWN = 1
    BYPASS = 2


class Player(models.Model):
    discord_id = fields.BigIntField(
        description="Discord user ID", unique=True, validators=[DiscordSnowflakeValidator()]
    )
    donation_policy = fields.IntEnumField(
        DonationPolicy,
        description="How you want to handle donations",
        default=DonationPolicy.ALWAYS_ACCEPT,
    )
    privacy_policy = fields.IntEnumField(
        PrivacyPolicy,
        description="How you want to handle privacy",
        default=PrivacyPolicy.DENY,
    )
    mention_policy = fields.IntEnumField(
        MentionPolicy,
        description="How you want to handle mentions",
        default=MentionPolicy.ALLOW,
    )
    friend_policy = fields.IntEnumField(
        FriendPolicy,
        description="How you want to handle friend requests",
        default=FriendPolicy.ALLOW,
    )
    trade_cooldown_policy = fields.IntEnumField(
        TradeCooldownPolicy,
        description="How you want to handle trade accept cooldown",
        default=TradeCooldownPolicy.COOLDOWN,
    )
    pack_balance = fields.IntField(
        default=0,
        description="Persistent economy currency balance, spent on packs and transfer market. "
        "Survives bot restarts.",
    )
    market_dm_enabled = fields.BooleanField(default=True)
    daily_window_start = fields.DatetimeField(
        null=True,
        default=None,
        description="Start of the current 24h /packs daily window. Null means no window is open.",
    )
    daily_claims_used = fields.SmallIntField(
        default=0, description="Daily pack uses spent in the current daily window"
    )
    last_weekly_claim = fields.DatetimeField(
        null=True, default=None, description="When the last successful /packs weekly claim happened"
    )
    extra_data = fields.JSONField(default=dict)
    balls: fields.BackwardFKRelation[BallInstance]

    def __str__(self) -> str:
        return str(self.discord_id)

    async def is_friend(self, other_player: "Player") -> bool:
        return await Friendship.filter(
            (Q(player1=self) & Q(player2=other_player))
            | (Q(player1=other_player) & Q(player2=self))
        ).exists()

    async def is_blocked(self, other_player: "Player") -> bool:
        return await Block.filter((Q(player1=self) & Q(player2=other_player))).exists()

    @property
    def can_be_mentioned(self) -> bool:
        return self.mention_policy == MentionPolicy.ALLOW


class BlacklistedID(models.Model):
    discord_id = fields.BigIntField(
        description="Discord user ID", unique=True, validators=[DiscordSnowflakeValidator()]
    )
    moderator_id = fields.BigIntField(
        description="Discord Moderator ID", validators=[DiscordSnowflakeValidator()], null=True
    )
    reason = fields.TextField(null=True, default=None)
    date = fields.DatetimeField(null=True, default=None, auto_now_add=True)

    def __str__(self) -> str:
        return str(self.discord_id)


class BlacklistedGuild(models.Model):
    discord_id = fields.BigIntField(
        description="Discord Guild ID", unique=True, validators=[DiscordSnowflakeValidator()]
    )
    moderator_id = fields.BigIntField(
        description="Discord Moderator ID", validators=[DiscordSnowflakeValidator()], null=True
    )
    reason = fields.TextField(null=True, default=None)
    date = fields.DatetimeField(null=True, default=None, auto_now_add=True)

    def __str__(self) -> str:
        return str(self.discord_id)


class BlacklistHistory(models.Model):
    id = fields.IntField(pk=True)
    discord_id = fields.BigIntField(
        description="Discord ID", validators=[DiscordSnowflakeValidator()]
    )
    moderator_id = fields.BigIntField(
        description="Discord Moderator ID", validators=[DiscordSnowflakeValidator()]
    )
    reason = fields.TextField(null=True, default=None)
    date = fields.DatetimeField(auto_now_add=True)
    id_type = fields.CharField(max_length=64, default="user")
    action_type = fields.CharField(max_length=64, default="blacklist")


class Trade(models.Model):
    id: int
    player1: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="trades"
    )
    player2: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="trades2"
    )
    date = fields.DatetimeField(auto_now_add=True)
    tradeobjects: fields.ReverseRelation[TradeObject]

    def __str__(self) -> str:
        return str(self.pk)

    class Meta:
        indexes = [
            PostgreSQLIndex(fields=("player1_id",)),
            PostgreSQLIndex(fields=("player2_id",)),
        ]


class TradeObject(models.Model):
    trade_id: int

    trade: fields.ForeignKeyRelation[Trade] = fields.ForeignKeyField(
        "models.Trade", related_name="tradeobjects"
    )
    ballinstance: fields.ForeignKeyRelation[BallInstance] = fields.ForeignKeyField(
        "models.BallInstance", related_name="tradeobjects"
    )
    player: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="tradeobjects"
    )

    def __str__(self) -> str:
        return str(self.pk)

    class Meta:
        indexes = [
            PostgreSQLIndex(fields=("ballinstance_id",)),
            PostgreSQLIndex(fields=("player_id",)),
            PostgreSQLIndex(fields=("trade_id",)),
        ]


class Friendship(models.Model):
    id: int
    player1: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="friend1"
    )
    player2: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="friend2"
    )
    since = fields.DatetimeField(auto_now_add=True)

    def __str__(self) -> str:
        return str(self.pk)


class Block(models.Model):
    id: int
    player1: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="block1"
    )
    player2: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="block2"
    )
    date = fields.DatetimeField(auto_now_add=True)

    def __str__(self) -> str:
        return str(self.pk)


class XiTeam(models.Model):
    """A saved Starting XI team, built via the /xi command group."""

    id: int
    player_id: int

    player: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="xi_teams"
    )
    name = fields.CharField(max_length=32, description="Name given to this saved team")
    formation = fields.CharField(max_length=16, default="4-3-3")
    tactic = fields.CharField(max_length=16, default="Balanced")
    slots = fields.JSONField(
        default=dict,
        description=(
            "Maps slot index (0-10, 0 is always GK) to the BallInstance id placed in that slot."
        ),
    )
    is_active = fields.BooleanField(
        default=False, description="Whether this is the player's active match team"
    )
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "xiteam"
        unique_together = ("player", "name")

    def __str__(self) -> str:
        return f"{self.name} ({self.player_id})"


class MatchGame(models.Model):
    """A single simulated Starting XI match between two players."""

    id: int
    player1_id: int
    player2_id: int
    team1_id: int | None
    team2_id: int | None

    guild_id = fields.BigIntField(description="Discord guild ID the match was played in")
    channel_id = fields.BigIntField(null=True)
    player1: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="matches_as_p1"
    )
    player2: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="matches_as_p2"
    )
    team1: fields.ForeignKeyRelation[XiTeam] | None = fields.ForeignKeyField(
        "models.XiTeam", null=True, on_delete=fields.SET_NULL, related_name="matches_as_team1"
    )
    team2: fields.ForeignKeyRelation[XiTeam] | None = fields.ForeignKeyField(
        "models.XiTeam", null=True, on_delete=fields.SET_NULL, related_name="matches_as_team2"
    )
    score1 = fields.SmallIntField(default=0)
    score2 = fields.SmallIntField(default=0)
    status = fields.CharField(max_length=16, default="pending")
    created_at = fields.DatetimeField(auto_now_add=True)
    completed_at = fields.DatetimeField(null=True)

    events: fields.ReverseRelation["MatchEvent"]

    class Meta:
        table = "matchgame"

    def __str__(self) -> str:
        return f"Match #{self.pk}: {self.player1_id} vs {self.player2_id}"


class MatchEvent(models.Model):
    """A single narrated event (goal, miss, save, card...) inside a MatchGame."""

    id: int
    match_id: int
    team_id: int | None
    ball_instance_id: int | None
    related_ball_instance_id: int | None

    match: fields.ForeignKeyRelation[MatchGame] = fields.ForeignKeyField(
        "models.MatchGame", related_name="events"
    )
    minute = fields.SmallIntField()
    event_type = fields.CharField(max_length=8)
    team: fields.ForeignKeyRelation[XiTeam] | None = fields.ForeignKeyField(
        "models.XiTeam", null=True, on_delete=fields.SET_NULL, related_name="match_events"
    )
    ball_instance: fields.ForeignKeyRelation[BallInstance] | None = fields.ForeignKeyField(
        "models.BallInstance", null=True, on_delete=fields.SET_NULL,
        related_name="match_events_as_scorer"
    )
    related_ball_instance: fields.ForeignKeyRelation[BallInstance] | None = fields.ForeignKeyField(
        "models.BallInstance", null=True, on_delete=fields.SET_NULL,
        related_name="match_events_as_related"
    )
    description = fields.TextField()
    order = fields.SmallIntField(default=0, description="Tie-break ordering within a minute")

    class Meta:
        table = "matchevent"
        ordering = ["minute", "order"]


class PackType(models.Model):
    """
    Defines a pack available in the shop or created by administrators.
    """

    id: int
    name = fields.CharField(max_length=64, unique=True, description="Name of the pack")
    description = fields.CharField(
        max_length=256, default="", description="Description displayed in shop"
    )
    cost = fields.IntField(default=1000, description="Currency cost per pack")
    rarity = fields.CharField(max_length=32, default="Common", description="Rarity tier")
    card_count = fields.IntField(default=1, description="Number of cards granted per pack opened")
    daily_limit = fields.IntField(
        default=10, description="Daily limit per user for buying/opening this pack"
    )
    is_permanent = fields.BooleanField(
        default=False, description="Whether this is a permanent default shop pack"
    )
    active = fields.BooleanField(
        default=True, description="Controls whether pack is available in shop"
    )
    special_event: fields.ForeignKeyRelation[Special] | None = fields.ForeignKeyField(
        "models.Special", null=True, default=None, on_delete=fields.SET_NULL
    )
    min_rarity = fields.FloatField(default=0.0, description="Min rarity filter for drop pool")
    max_rarity = fields.FloatField(default=100.0, description="Max rarity filter for drop pool")
    emoji = fields.CharField(
        max_length=20,
        null=True,
        default=None,
        description="Either a unicode character or a Discord emoji ID, shown next to this pack",
    )
    special_chance_modifier = fields.FloatField(
        default=1.0,
        description=(
            "Multiplier applied to each active special's roll chance when opening this pack "
            "(1.0 = normal odds, 0 = never, 2.0 = double odds). Ignored if special_event is set."
        ),
    )
    expires_at = fields.DatetimeField(
        null=True,
        default=None,
        description="If set, this pack stops being purchasable after this time (already-owned packs can still be opened)",
    )
    rarity_weight_min = fields.FloatField(
        default=1.0,
        description=(
            "Draw weight given to the ball at this pack's min_rarity edge (the rarest ball "
            "in its pool). Weight scales smoothly up to rarity_weight_max at max_rarity."
        ),
    )
    rarity_weight_max = fields.FloatField(
        default=100.0,
        description=(
            "Draw weight given to the ball at this pack's max_rarity edge (the most common "
            "ball in its pool). Higher relative to rarity_weight_min = rarer balls pulled less."
        ),
    )
    regime: fields.ForeignKeyRelation[Regime] | None = fields.ForeignKeyField(
        "models.Regime",
        null=True,
        default=None,
        on_delete=fields.SET_NULL,
        description="If set, this pack only draws footballers from this regime",
    )
    purchase_limit_enabled = fields.BooleanField(
        default=False,
        description="When enabled, purchase_limit caps total packs bought across all users",
    )
    purchase_limit = fields.IntField(
        default=0,
        description="Max packs of this type that can ever be bought across all users "
        "(only enforced when purchase_limit_enabled is set)",
    )
    total_purchased = fields.IntField(
        default=0, description="Total packs of this type purchased so far"
    )
    per_user_limit_enabled = fields.BooleanField(
        default=False,
        description="When enabled, per_user_limit caps how many packs each user can ever buy",
    )
    per_user_limit = fields.IntField(
        default=0,
        description="Max packs of this type a single user can ever buy "
        "(only enforced when per_user_limit_enabled is set; 0 = none)",
    )
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "packtype"

    def __str__(self) -> str:
        return f"{self.name} ({self.rarity})"


class UserPack(models.Model):
    """
    Represents untradable packs owned by a player.
    """

    id: int
    player: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="user_packs", on_delete=fields.CASCADE
    )
    pack_type: fields.ForeignKeyRelation[PackType] = fields.ForeignKeyField(
        "models.PackType", related_name="user_inventories", on_delete=fields.CASCADE
    )
    quantity = fields.IntField(default=0)
    lifetime_purchased = fields.IntField(
        default=0,
        description="Total packs of this type this player has ever bought "
        "(used for per-user permanent purchase limits; reset via admin panel)",
    )

    class Meta:
        table = "userpack"
        unique_together = ("player", "pack_type")

    def __str__(self) -> str:
        return f"{self.player_id} - {self.pack_type_id}: {self.quantity}"


class UserPackDailyUsage(models.Model):
    """
    Tracks daily purchase/opening usage per pack type per player.
    """

    id: int
    player: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="pack_daily_usages", on_delete=fields.CASCADE
    )
    pack_type: fields.ForeignKeyRelation[PackType] = fields.ForeignKeyField(
        "models.PackType", related_name="daily_usages", on_delete=fields.CASCADE
    )
    bought_count = fields.IntField(default=0)
    last_reset_date = fields.DateField(auto_now=True)

    class Meta:
        table = "userpackdailyusage"
        unique_together = ("player", "pack_type")


class MarketListing(models.Model):
    """
    Represents a footballer card listed on the virtual transfer market.
    """

    id: int
    seller_id: int
    ball_instance_id: int
    buyer_id: int | None

    seller: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="market_listings", on_delete=fields.CASCADE
    )
    # ForeignKey (not OneToOne): a card can be relisted after an earlier listing ended.
    # "At most one ACTIVE listing per card" is enforced by a partial unique index in the DB
    # (see Django migration 0022), which Tortoise can't express.
    ball_instance: fields.ForeignKeyRelation[BallInstance] = fields.ForeignKeyField(
        "models.BallInstance", related_name="market_listings", on_delete=fields.CASCADE
    )
    buyer: fields.ForeignKeyRelation[Player] | None = fields.ForeignKeyField(
        "models.Player",
        related_name="market_purchases",
        null=True,
        default=None,
        on_delete=fields.SET_NULL,
    )
    price = fields.IntField(description="Price in currency")
    fee = fields.IntField(default=0, description="Fee taken from the seller when it sold")
    status = fields.CharField(
        max_length=32,
        default="ACTIVE",
        description="ACTIVE, SOLD, REMOVED, EXPIRED or CANCELLED (set CANCELLED to force-cancel)",
    )
    created_at = fields.DatetimeField(auto_now_add=True)
    expires_at = fields.DatetimeField(null=True, default=None)
    removed_at = fields.DatetimeField(null=True, default=None)
    sold_at = fields.DatetimeField(null=True, default=None)
    card_unlocked = fields.BooleanField(
        default=False,
        description="Whether the card's tradeable lock was released after this listing ended",
    )

    class Meta:
        table = "marketlisting"
        indexes = [
            PostgreSQLIndex(fields=("status",)),
            PostgreSQLIndex(fields=("seller_id",)),
        ]

    def __str__(self) -> str:
        return f"Listing #{self.pk}: Card #{self.ball_instance_id} for {self.price} currency"
        # ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Replaces the earlier LegacyBall/LegacyBallInstance block. If you already
# pasted the previous version into ballsdex/core/models.py, delete that
# block and paste this one in its place.
# ---------------------------------------------------------------------------
#
# Read-only mirror of legacyball / legacyballinstance (created by Django
# migrations 0016 + 0019). LegacyBallInstance intentionally exposes the
# same attack/health/countryball/specialcard/draw_card/prepare_for_message
# surface as BallInstance so it can be dropped into the same paginator UI
# without that UI needing to know it's looking at archived data.
#
# What's deliberately NOT here, because Season 1 never tracked it or it's
# not meaningful for read-only archived data: trade_player / lock /
# tradeable / is_tradeable. If a card shows up in legacy, it's just
# something to look at.


class LegacyBall(models.Model):
    id: int
    regime_id: int
    economy_id: int | None

    original_id = fields.IntField(unique=True, description="Ball.id in Season 1")
    country = fields.CharField(max_length=48)
    health = fields.IntField()
    attack = fields.IntField()
    rarity = fields.FloatField()
    position = fields.CharField(max_length=4, default="N/A")
    regime: fields.ForeignKeyRelation[Regime] = fields.ForeignKeyField(
        "models.Regime", related_name="+"
    )
    economy: fields.ForeignKeyRelation[Economy] | None = fields.ForeignKeyField(
        "models.Economy", null=True, default=None, on_delete=fields.SET_NULL, related_name="+"
    )
    emoji_id = fields.BigIntField()
    wild_card = fields.CharField(max_length=200, null=True)
    collection_card = fields.CharField(max_length=200, null=True)
    credits = fields.CharField(max_length=64)
    capacity_name = fields.CharField(max_length=64)
    capacity_description = fields.CharField(max_length=256)
    capacity_logic = fields.JSONField(default=dict)
    short_name = fields.CharField(max_length=24, null=True)
    created_at = fields.DatetimeField(null=True, description="Original Ball.created_at")
    archived_at = fields.DatetimeField(auto_now_add=True)

    instances: fields.BackwardFKRelation["LegacyBallInstance"]

    class Meta:
        table = "legacyball"

    def __str__(self) -> str:
        return f"[S1] {self.country}"

    @property
    def cached_regime(self) -> Regime:
        # unlike live Ball, no global cache dict — archived data is read
        # rarely enough that this doesn't need the same optimization
        return self.regime

    @property
    def cached_economy(self) -> Economy | None:
        return self.economy


class LegacyBallInstance(models.Model):
    id: int
    legacy_ball_id: int
    player_id: int
    special_id: int | None

    original_id = fields.IntField(unique=True, description="BallInstance.id in Season 1")
    catch_date = fields.DatetimeField()
    health_bonus = fields.IntField(default=0)
    attack_bonus = fields.IntField(default=0)
    legacy_ball: fields.ForeignKeyRelation[LegacyBall] = fields.ForeignKeyField(
        "models.LegacyBall", related_name="instances"
    )
    player: fields.ForeignKeyRelation[Player] = fields.ForeignKeyField(
        "models.Player", related_name="legacy_balls"
    )
    favorite = fields.BooleanField(default=False)
    special: fields.ForeignKeyRelation[Special] | None = fields.ForeignKeyField(
        "models.Special", null=True, default=None, on_delete=fields.SET_NULL
    )
    server_id = fields.BigIntField(null=True)
    extra_data = fields.JSONField(default=dict)
    archived_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "legacyballinstance"

    # ---- everything below mirrors BallInstance's read-facing surface ----

    @property
    def countryball(self) -> LegacyBall:
        return self.legacy_ball

    @property
    def specialcard(self) -> Special | None:
        return specials.get(self.special_id, self.special)

    @property
    def attack(self) -> int:
        bonus = int(self.countryball.attack * self.attack_bonus * 0.01)
        return self.countryball.attack + bonus

    @property
    def health(self) -> int:
        bonus = int(self.countryball.health * self.health_bonus * 0.01)
        return self.countryball.health + bonus

    @property
    def special_card(self) -> str | None:
        if self.specialcard:
            return self.specialcard.background or self.countryball.collection_card

    def __str__(self) -> str:
        return self.to_string()

    def to_string(self, bot: discord.Client | None = None) -> str:
        emotes = ""
        if self.favorite:
            emotes += settings.favorited_collectible_emoji
        if emotes:
            emotes += " "
        if self.specialcard:
            emotes += self.special_emoji(bot)
        country = (
            self.countryball.country
            if isinstance(self.countryball, LegacyBall)
            else f"<LegacyBall {self.legacy_ball_id}>"
        )
        return f"[S1] {emotes}#{self.original_id:0X} {country}"

    def special_emoji(self, bot: discord.Client | None, use_custom_emoji: bool = True) -> str:
        if self.specialcard:
            if not use_custom_emoji:
                return "⚡ "
            special_emoji = ""
            try:
                emoji_id = int(self.specialcard.emoji)
                special_emoji = bot.get_emoji(emoji_id) if bot else "⚡ "
            except ValueError:
                special_emoji = self.specialcard.emoji
            except TypeError:
                return ""
            if special_emoji:
                return f"{special_emoji} "
        return ""

    def description(
        self, *, short: bool = False, include_emoji: bool = False,
        bot: discord.Client | None = None,
    ) -> str:
        text = self.to_string(bot)
        if not short:
            text += f" ATK:{self.attack_bonus:+d}% HP:{self.health_bonus:+d}%"
        if include_emoji:
            if not bot:
                raise TypeError(
                    "You need to provide the bot argument when using with include_emoji=True"
                )
            if isinstance(self.countryball, LegacyBall):
                emoji = bot.get_emoji(self.countryball.emoji_id)
                if emoji:
                    text = f"{emoji} {text}"
        return text

    def draw_card(self) -> BytesIO:
        # Confirmed against the real image_gen.py: draw_card() only ever
        # touches attributes that exist identically here (country,
        # collection_card, cached_regime.background, cached_economy.icon,
        # attack, health, rarity, credits, capacity_name/description,
        # special_card, specialcard) — this reuse is verified, not a guess.
        image, kwargs = draw_card(self)
        buffer = BytesIO()
        image.save(buffer, **kwargs)
        buffer.seek(0)
        image.close()
        return buffer

    async def prepare_for_message(
        self, interaction: discord.Interaction["BallsDexBot"]
    ) -> Tuple[str, discord.File, discord.ui.View]:
        # Safety net, mirroring the live BallInstance.prepare_for_message:
        # fetch the relations explicitly here too, even though callers are
        # now expected to have already prefetched them — a defensive
        # belt-and-suspenders against a future call site that forgets to.
        await self.fetch_related("legacy_ball", "special")
        await self.legacy_ball.fetch_related("regime", "economy")

        content = (
            f"**[Season 1] {self.countryball.country} - Info**\n"
            f"ID: `#{self.original_id:0X}`\n"
            f"Caught on {format_dt(self.catch_date)} ({format_dt(self.catch_date, style='R')}).\n"
            f"ATK: {self.attack} ({self.attack_bonus:+d}%)\n"
            f"HP: {self.health} ({self.health_bonus:+d}%)"
        )

        with ThreadPoolExecutor() as pool:
            buffer = await interaction.client.loop.run_in_executor(pool, self.draw_card)

        view = discord.ui.View()
        return content, discord.File(buffer, "card.webp"), view