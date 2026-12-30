from typing import Optional, List, Dict, Set, TYPE_CHECKING
import re
import discord
from discord.ext import commands
from discord import app_commands
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import io
from tortoise.expressions import RawSQL, Q, F
from tortoise.transactions import in_transaction
import random
from discord import Embed, Color, File
from tortoise import models, fields
from PIL import Image, ImageFilter, ImageEnhance, ImageDraw, ImageFont
from discord.ui import View
import asyncio
from tortoise.exceptions import DoesNotExist
import logging

logger = logging.getLogger(__name__)

from ballsdex.core.utils.transformers import (
    BallTransform,
    SpecialTransform,
    BallEnabledTransform,
    BallInstanceTransform,
    SpecialEnabledTransform,
    TradeCommandType,
)
from ballsdex.core.models import (
    Ball,
    balls,
    BallInstance,
    BlacklistedGuild,
    BlacklistedID,
    GuildConfig,
    Player,
    Trade,
    TradeObject,
    Special,
    PackType,
    UserPack,
    UserPackDailyUsage,
    regimes,
)
from ballsdex.core.utils.buttons import ConfirmChoiceView
from ballsdex.settings import settings
from ballsdex.core.bot import BallsDexBot
import ballsdex.packages.config.components as Components
from ballsdex.core.image_generator.image_gen import draw_card
from io import BytesIO


_EMOJI_TAG_RE = re.compile(r"^<a?:[a-zA-Z0-9_]+:(\d+)>$")

# Upper bound for any single currency amount typed into a command. Keeps values well inside
# the DB column range and stops absurd inputs. Raise it if your economy needs bigger numbers.
MAX_CURRENCY_AMOUNT = 1_000_000_000

# Discord hard limits
MAX_CHOICE_NAME_LEN = 100
MAX_EMBED_FIELDS = 25

# Discord channels for audit embeds. Point any of these at a dedicated channel if you want
# them separated.
PACK_LOG_CHANNEL_ID = 1341228457417248940      # daily / weekly claims
PACK_BUY_LOG_CHANNEL_ID = 1341228457417248940  # /packs buy purchases
OWNER_LOG_CHANNEL_ID = 1341228457417248940     # owner commands
COINS_LOG_CHANNEL_ID = 1341228457417248940  # /coins give

# /packs open: up to this many cards are listed one per line in the embed. Above it, the
# embed switches to a compact summary and the full list is attached as a .txt file.
PACK_OPEN_FULL_LIST_THRESHOLD = 10


def truncate(text: str, limit: int) -> str:
    """Trims text to `limit` characters, adding an ellipsis if it was cut."""
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


async def _resolve_log_channel(bot: "BallsDexBot", channel_id: int):
    """Looks the channel up in the cache first, then falls back to the API.
    Returns None (and logs the exact reason) if it can't be reached."""
    channel = bot.get_channel(channel_id)
    if channel:
        return channel
    try:
        return await bot.fetch_channel(channel_id)
    except discord.NotFound:
        logger.warning(
            "[LOG CHANNEL] Channel %s does not exist, or the bot is not in that server", channel_id
        )
    except discord.Forbidden:
        logger.warning("[LOG CHANNEL] Bot has no access to channel %s", channel_id)
    except Exception:
        logger.exception("[LOG CHANNEL] Failed to fetch channel %s", channel_id)
    return None


async def send_log_embed(bot: "BallsDexBot", channel_id: int, embed: Embed) -> None:
    """Posts an audit embed to a log channel. Never raises, so a logging failure can't break
    the command that triggered it."""
    channel = await _resolve_log_channel(bot, channel_id)
    if not channel:
        return
    try:
        await channel.send(embed=embed)
    except discord.Forbidden:
        logger.warning(
            "[LOG CHANNEL] Missing Send Messages / Embed Links permission in channel %s", channel_id
        )
    except Exception:
        logger.exception("[LOG CHANNEL] Failed to send embed to channel %s", channel_id)


async def send_log_embed_text(bot: "BallsDexBot", channel_id: int, content: str) -> None:
    """Plain-text counterpart of send_log_embed (used for the daily/weekly claim logs).
    Never raises."""
    channel = await _resolve_log_channel(bot, channel_id)
    if not channel:
        return
    try:
        await channel.send(content)
    except discord.Forbidden:
        logger.warning(
            "[LOG CHANNEL] Missing Send Messages permission in channel %s", channel_id
        )
    except Exception:
        logger.exception("[LOG CHANNEL] Failed to send message to channel %s", channel_id)


def format_pack_emoji(bot: "BallsDexBot", pack: "PackType") -> str:
    """Resolves a PackType's emoji field to a displayable string, falling back to a box.
    Accepts a bare Discord emoji ID, a full <:name:id> / <a:name:id> tag (e.g. pasted directly
    from Discord), or a plain unicode emoji character."""
    if not pack.emoji:
        return "📦"

    raw = pack.emoji.strip()

    tag_match = _EMOJI_TAG_RE.match(raw)
    if tag_match:
        emoji_id = int(tag_match.group(1))
        emoji = bot.get_emoji(emoji_id)
        return str(emoji) if emoji else "📦"

    try:
        emoji_id = int(raw)
        emoji = bot.get_emoji(emoji_id)
        return str(emoji) if emoji else "📦"
    except ValueError:
        # Not a tag, not a bare ID — treat as a plain unicode emoji and pass it through.
        return raw


def compute_rarity_weight(
    rarity: float, min_rarity: float, max_rarity: float, min_weight: float, max_weight: float
) -> float:
    """Smoothly scales a ball's draw weight between min_weight (at min_rarity) and max_weight
    (at max_rarity) using exponential interpolation, instead of hardcoded rarity buckets.
    Hardcoded buckets give every ball inside a bucket the exact same weight regardless of
    where it falls in that range, and produce a hard cliff at each bucket edge — this doesn't.
    """
    if max_rarity <= min_rarity:
        return max(max_weight, 0.0001)
    safe_min_weight = max(min_weight, 0.0001)
    safe_max_weight = max(max_weight, 0.0001)
    clamped_rarity = min(max(rarity, min_rarity), max_rarity)
    t = (clamped_rarity - min_rarity) / (max_rarity - min_rarity)
    return safe_min_weight * (safe_max_weight / safe_min_weight) ** t


def weighted_choice(pairs: list[tuple]):
    """Picks one item from a list of (item, weight) pairs without materializing a
    weight-copies-of-each-item list (which loses precision when weights are floats).
    Callers must pass a non-empty list."""
    if not pairs:
        raise ValueError("weighted_choice called with an empty pool")
    total = sum(w for _, w in pairs)
    if total <= 0:
        return random.choice([item for item, _ in pairs])
    roll = random.uniform(0, total)
    upto = 0.0
    for item, w in pairs:
        upto += w
        if upto >= roll:
            return item
    return pairs[-1][0]


def roll_special(specials: list, modifier: float = 1.0):
    """Rolls against an already-fetched list of specials. The list is shuffled first so that
    no special gets priority just because of its DB ordering. `modifier` scales each
    special's base chance; the result is clamped to 1.0."""
    if not specials or modifier <= 0:
        return None
    for special in random.sample(specials, len(specials)):
        chance = min(special.rarity * modifier, 1.0)
        if random.random() < chance:
            return special
    return None


def pull_sort_key(pull) -> tuple:
    """Lower sorts first = better: specials first, then the rarest ball (lowest rarity
    value), then the highest ATK+HP bonus."""
    inst, ball, special = pull
    return (0 if special else 1, ball.rarity, -(inst.attack_bonus + inst.health_bonus))


def format_pull(inst, ball, special) -> str:
    special_txt = f" [{special.name}]" if special else ""
    return (
        f"**#{inst.pk:0X} {ball.country}**{special_txt} "
        f"(ATK:{inst.attack_bonus:+d}%, HP:{inst.health_bonus:+d}%)"
    )


def build_pack_results(
    total_cards: int,
    pulls: list,
    full_list_threshold: int = PACK_OPEN_FULL_LIST_THRESHOLD,
    limit: int = 4000,
) -> str:
    """Embed text for /packs open.

    Small openings (<= full_list_threshold cards) list every card, one per line.
    Bigger openings get a compact summary instead of a wall of text: totals, the best 5
    pulls, the specials that dropped (grouped), and the most-duplicated cards. The full list
    is attached separately as a .txt file by the command (see build_full_pull_list)."""
    header = f"You obtained **{total_cards}** footballer card(s)!\n"

    if len(pulls) <= full_list_threshold:
        lines = [f"• {format_pull(*p)}" for p in pulls]
        return truncate(header + "\n**Cards Received:**\n" + "\n".join(lines), limit)

    sections = [header]

    special_pulls = [p for p in pulls if p[2]]
    sections.append(
        f"✨ **Specials:** `{len(special_pulls)}`  •  "
        f"🃏 **Unique cards:** `{len({p[1].pk for p in pulls})}`"
    )

    best = sorted(pulls, key=pull_sort_key)[:5]
    best_lines = [
        f"**{rank}.** {format_pull(*p)} · Rarity `{p[1].rarity}`"
        for rank, p in enumerate(best, start=1)
    ]
    sections.append("🏆 **Best 5 pulls**\n" + "\n".join(best_lines))

    if special_pulls:
        special_counts = Counter(p[2].name for p in special_pulls)
        shown = special_counts.most_common(8)
        special_lines = [f"• {name} ×{count}" for name, count in shown]
        hidden = len(special_counts) - len(shown)
        if hidden > 0:
            special_lines.append(f"*...and {hidden} more special type(s)*")
        sections.append("🌟 **Specials pulled**\n" + "\n".join(special_lines))

    country_counts = Counter(p[1].country for p in pulls)
    dupes = [(name, count) for name, count in country_counts.most_common(5) if count > 1]
    if dupes:
        dupe_lines = [f"• {name} ×{count}" for name, count in dupes]
        sections.append("🔁 **Most duplicated**\n" + "\n".join(dupe_lines))

    sections.append("📎 *The full list of every card is attached.*")

    return truncate("\n\n".join(sections), limit)


def build_full_pull_list(pulls: list) -> str:
    """Plain-text list of every pull, for the attachment on big openings."""
    lines = []
    for i, (inst, ball, special) in enumerate(pulls, start=1):
        special_txt = f" [{special.name}]" if special else ""
        lines.append(
            f"{i}. #{inst.pk:0X} {ball.country}{special_txt} "
            f"(ATK {inst.attack_bonus:+d}%, HP {inst.health_bonus:+d}%) "
            f"rarity {ball.rarity}"
        )
    return "\n".join(lines)


class ShopPackTransformer(app_commands.Transformer):
    async def autocomplete(
        self, interaction: discord.Interaction["BallsDexBot"], value: str
    ) -> list[app_commands.Choice[str]]:
        return await self.get_options(interaction, value)

    async def get_options(
        self, interaction: discord.Interaction["BallsDexBot"], value: str
    ) -> list[app_commands.Choice[str]]:
        now = datetime.now(timezone.utc)
        queryset = PackType.filter(active=True).filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=now)
        )
        if value:
            queryset = queryset.filter(name__icontains=value)
        queryset = queryset.limit(25)
        choices = []
        for pack in await queryset:
            choices.append(
                app_commands.Choice(
                    name=truncate(
                        f"{pack.name} ({pack.rarity}) - {pack.cost:,} currency",
                        MAX_CHOICE_NAME_LEN,
                    ),
                    value=str(pack.pk),
                )
            )
        return choices

    async def transform(
        self, interaction: discord.Interaction["BallsDexBot"], value: str
    ) -> Optional[PackType]:
        now = datetime.now(timezone.utc)
        try:
            pack = (
                await PackType.filter(pk=int(value), active=True)
                .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
                .prefetch_related("special_event")
                .first()
            )
            if not pack:
                raise DoesNotExist()
            return pack
        except (DoesNotExist, ValueError):
            logger.info(
                "[TRANSFORM] %s (%s) selected unavailable shop pack value=%r",
                interaction.user, interaction.user.id, value,
            )
            await interaction.response.send_message(
                "Pack not found, no longer active, or has expired.", ephemeral=True
            )
            return None


class OwnerPackTransformer(app_commands.Transformer):
    """Like ShopPackTransformer but ignores active/expiry, for owner tools that can target any pack."""

    async def autocomplete(
        self, interaction: discord.Interaction["BallsDexBot"], value: str
    ) -> list[app_commands.Choice[str]]:
        return await self.get_options(interaction, value)

    async def get_options(
        self, interaction: discord.Interaction["BallsDexBot"], value: str
    ) -> list[app_commands.Choice[str]]:
        queryset = PackType.all()
        if value:
            queryset = queryset.filter(name__icontains=value)
        queryset = queryset.limit(25)
        choices = []
        for pack in await queryset:
            choices.append(
                app_commands.Choice(
                    name=truncate(
                        f"{pack.name} ({pack.rarity}) - {pack.cost:,} currency",
                        MAX_CHOICE_NAME_LEN,
                    ),
                    value=str(pack.pk),
                )
            )
        return choices

    async def transform(
        self, interaction: discord.Interaction["BallsDexBot"], value: str
    ) -> Optional[PackType]:
        try:
            return await PackType.get(pk=int(value)).prefetch_related("special_event")
        except (DoesNotExist, ValueError):
            logger.info(
                "[TRANSFORM] %s (%s) selected unknown owner pack value=%r",
                interaction.user, interaction.user.id, value,
            )
            await interaction.response.send_message("Pack not found.", ephemeral=True)
            return None


class UserOwnedPackTransformer(app_commands.Transformer):
    async def autocomplete(
        self, interaction: discord.Interaction["BallsDexBot"], value: str
    ) -> list[app_commands.Choice[str]]:
        return await self.get_options(interaction, value)

    async def get_options(
        self, interaction: discord.Interaction["BallsDexBot"], value: str
    ) -> list[app_commands.Choice[str]]:
        player, _ = await Player.get_or_create(discord_id=interaction.user.id)
        queryset = UserPack.filter(player=player, quantity__gt=0).select_related("pack_type")
        if value:
            queryset = queryset.filter(pack_type__name__icontains=value)
        queryset = queryset.limit(25)
        choices = []
        for upack in await queryset:
            ptype = upack.pack_type
            choices.append(
                app_commands.Choice(
                    name=truncate(
                        f"{ptype.name} ({ptype.rarity}) - Owned: {upack.quantity}",
                        MAX_CHOICE_NAME_LEN,
                    ),
                    value=str(ptype.pk),
                )
            )
        return choices

    async def transform(
        self, interaction: discord.Interaction["BallsDexBot"], value: str
    ) -> Optional[PackType]:
        try:
            return await PackType.get(pk=int(value)).prefetch_related("special_event")
        except (DoesNotExist, ValueError):
            logger.info(
                "[TRANSFORM] %s (%s) selected unknown owned pack value=%r",
                interaction.user, interaction.user.id, value,
            )
            await interaction.response.send_message("Pack type not found.", ephemeral=True)
            return None


# Credits
# -------
# - crashtestalex
# - hippopotis
# - dot_zz
# -------

# Track last claim times
last_daily_times = {}
last_weekly_times = {}

# Dynamic Pack System Tracking
pack_cooldown_tracking = {}      # Stores {user_id: datetime}
pack_daily_limit_tracking = {}   # Stores {user_id: {"count": int, "reset_time": datetime}}

# Role Configuration Map
ROLE_CONFIG = {
    "premiumPatreon": {
        "dailyLimit": 1000000,
        "cooldownSeconds": 6,
        "roleIds": [1514426022429458663]
    },
    "paidAmbassador": {
        "dailyLimit": 450000,
        "cooldownSeconds": 14,
        "roleIds": [1514424682084831364]
    },
    "ambassador": {
        "dailyLimit": 250000,
        "cooldownSeconds": 26,
        "roleIds": [1379106307319136266]
    },
    "booster": {
        "dailyLimit": 150000,
        "cooldownSeconds": 43,
        "roleIds": [1478300538020958249, 1263953046573158462]
    },
    "default": {
        "dailyLimit": 50000,
        "cooldownSeconds": 120,
        "roleIds": []
    }
}

# Owners who can give packs
ownersid = {
    1096501882224136222,
    837377495530602516,
    784414771993903125,
    749658746535280771,
    1231339940382638080,
    1184739489315299339,
    257972292645027841,
    1250399605733195906,
    596428982694707240,
    1355041922837905529
}

# Cooldowns
DAILY_COOLDOWN = timedelta(hours=24)
WEEKLY_COOLDOWN = timedelta(days=7)
gamble_cooldowns = {}

# Daily / weekly claim settings. The cooldown state itself is stored on the Player row
# (daily_window_start, daily_claims_used, last_weekly_claim), so it survives bot restarts.
DAILY_MAX_USES = 3
DAILY_REWARD_COINS = 50
WEEKLY_REWARD_COINS = 500


async def grant_coins(player: Player, amount: int) -> Optional[int]:
    """Adds coins under a row lock. Returns the new balance, or None on failure. Never raises,
    so a coin problem can't undo a card that was already granted."""
    try:
        async with in_transaction():
            locked = await Player.select_for_update().get(pk=player.pk)
            locked.pack_balance += amount
            await locked.save(update_fields=["pack_balance"])
            return locked.pack_balance
    except Exception:
        logger.exception("[COINS] Failed to grant %s coins to player pk=%s", amount, player.pk)
        return None


async def reserve_daily_use(player_pk: int) -> tuple[bool, int, Optional[timedelta]]:
    """Atomically spends one daily use. Returns (allowed, uses_remaining, cooldown_left).
    The window starts at the first use and lasts DAILY_COOLDOWN; after it expires the next
    claim opens a fresh window."""
    now = datetime.now(timezone.utc)
    async with in_transaction():
        p = await Player.select_for_update().get(pk=player_pk)
        if p.daily_window_start is None or now - p.daily_window_start >= DAILY_COOLDOWN:
            p.daily_window_start = now
            p.daily_claims_used = 0
        if p.daily_claims_used >= DAILY_MAX_USES:
            return False, 0, p.daily_window_start + DAILY_COOLDOWN - now
        p.daily_claims_used += 1
        await p.save(update_fields=["daily_window_start", "daily_claims_used"])
        return True, DAILY_MAX_USES - p.daily_claims_used, None


async def refund_daily_use(player_pk: int) -> None:
    """Gives back a reserved daily use that never produced a card. Never raises."""
    try:
        async with in_transaction():
            p = await Player.select_for_update().get(pk=player_pk)
            p.daily_claims_used = max(0, p.daily_claims_used - 1)
            if p.daily_claims_used == 0:
                # No uses left in the window, so don't leave a half-expired window running.
                p.daily_window_start = None
            await p.save(update_fields=["daily_window_start", "daily_claims_used"])
        logger.info("[DAILY PACK] Refunded a daily use for player pk=%s", player_pk)
    except Exception:
        logger.exception("[DAILY PACK] Failed to refund daily use for player pk=%s", player_pk)


async def reserve_weekly_claim(
    player_pk: int,
) -> tuple[bool, Optional[datetime], Optional[datetime]]:
    """Atomically spends the weekly claim. Returns (claimed, ready_at, previous_claim)."""
    now = datetime.now(timezone.utc)
    async with in_transaction():
        p = await Player.select_for_update().get(pk=player_pk)
        if p.last_weekly_claim and now - p.last_weekly_claim < WEEKLY_COOLDOWN:
            return False, p.last_weekly_claim + WEEKLY_COOLDOWN, None
        previous = p.last_weekly_claim
        p.last_weekly_claim = now
        await p.save(update_fields=["last_weekly_claim"])
        return True, None, previous


async def release_weekly_claim(player_pk: int, previous: Optional[datetime]) -> None:
    """Restores the previous claim time after a failed claim. Never raises."""
    try:
        await Player.filter(pk=player_pk).update(last_weekly_claim=previous)
        logger.info("[WEEKLY PACK] Released weekly claim for player pk=%s", player_pk)
    except Exception:
        logger.exception("[WEEKLY PACK] Failed to release weekly claim for player pk=%s", player_pk)


class Claim(commands.GroupCog, name="packs"):
    """
    A little simple daily pack!
    """

    def __init__(self, bot: BallsDexBot):
        self.bot = bot
        self.bot_tutorial_seen = set()
        self.active_users = set()
        super().__init__()

    owners = app_commands.Group(name="owners", description="Owner-only commands")

    @app_commands.command(name="shop", description="Browse available packs in the pack shop")
    async def pack_shop(self, interaction: discord.Interaction["BallsDexBot"]):
        # Defer immediately: the queries below can easily outlast Discord's 3-second window.
        await interaction.response.defer()
        logger.debug("[PACK SHOP] %s (%s) opened the shop", interaction.user, interaction.user.id)

        now = datetime.now(timezone.utc)
        packs = (
            await PackType.filter(active=True)
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .order_by("cost")
            .prefetch_related("special_event")
        )

        if not packs:
            logger.info("[PACK SHOP] %s (%s) viewed an empty shop", interaction.user, interaction.user.id)
            await interaction.followup.send("The pack shop is currently empty.")
            return

        player, _ = await Player.get_or_create(discord_id=interaction.user.id)
        today = datetime.now(timezone.utc).date()

        # One query for every pack's usage row instead of a get_or_create per pack. The shop
        # is read-only now: stale rows (from a previous day) are simply treated as 0 bought.
        usage_rows = await UserPackDailyUsage.filter(
            player=player, pack_type_id__in=[p.pk for p in packs]
        )
        usage_by_pack = {u.pack_type_id: u for u in usage_rows}

        hidden_count = max(0, len(packs) - MAX_EMBED_FIELDS)
        if hidden_count:
            logger.warning(
                "[PACK SHOP] %s active packs exceed the embed field limit; %s hidden from the shop",
                len(packs), hidden_count,
            )
        packs = packs[:MAX_EMBED_FIELDS]

        embed = Embed(
            title="🛒 FootballDex Pack Shop",
            description=(
                f"Welcome to the FBD Pack Shop! Spend your coins here to buy packs.\n"
                f"🪙 **Your Balance:** `{player.pack_balance:,} coins`\n\n"
                f"*These packs are strictly untradeable*"
            ),
            color=Color.gold(),
        )

        for p in packs:
            usage = usage_by_pack.get(p.pk)
            if usage and usage.last_reset_date >= today:
                bought = usage.bought_count
            else:
                bought = 0

            remaining = max(0, p.daily_limit - bought)
            event_tag = f" 🎉 **Event:** {p.special_event.name}" if p.special_event else ""
            regime_tag = (
                f" 🌍 **Regime:** {regimes[p.regime_id].name}"
                if p.regime_id and p.regime_id in regimes
                else ""
            )
            expiry_tag = (
                f"\n• **Available until:** {discord.utils.format_dt(p.expires_at, 'R')}"
                if p.expires_at
                else ""
            )
            stock_tag = (
                f"\n• **Stock:** `{max(0, p.purchase_limit - p.total_purchased):,}` left "
                f"(limit `{p.purchase_limit:,}`)"
                if p.purchase_limit_enabled and p.purchase_limit
                else ""
            )
            pack_emoji = format_pack_emoji(self.bot, p)
            description = p.description or "No description."

            embed.add_field(
                name=truncate(f"{pack_emoji} {p.name} ({p.rarity})", 256),
                value=truncate(
                    f"• **Cost:** `{p.cost:,}` currency\n"
                    f"• **Cards:** `{p.card_count}` per pack\n"
                    f"• **Daily Allowance:** `{remaining}/{p.daily_limit}` remaining today\n"
                    f"• *{description}*{regime_tag}{event_tag}{stock_tag}{expiry_tag}",
                    1024,
                ),
                inline=False,
            )

        footer = "Use /packs buy pack_name:<pack> quantity:<amount> to purchase packs!"
        if hidden_count:
            footer += f" ({hidden_count} more pack(s) not shown — use the buy autocomplete to find them.)"
        embed.set_footer(text=footer)
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="buy", description="Buy packs from the pack shop")
    @app_commands.describe(
        pack_name="Select the pack you wish to buy",
        quantity="How many packs to buy",
    )
    async def buy_pack(
        self,
        interaction: discord.Interaction["BallsDexBot"],
        pack_name: app_commands.Transform[PackType, ShopPackTransformer],
        quantity: app_commands.Range[int, 1, 100] = 1,
    ):
        if not pack_name:
            return

        logger.info(
            "[PACK BUY] %s (%s) started purchase: pack=%s (id=%s) qty=%s",
            interaction.user, interaction.user.id, pack_name.name, pack_name.pk, quantity,
        )

        player, _ = await Player.get_or_create(discord_id=interaction.user.id)
        today = datetime.now(timezone.utc).date()

        usage, _ = await UserPackDailyUsage.get_or_create(
            player=player, pack_type=pack_name, defaults={"bought_count": 0, "last_reset_date": today}
        )
        if usage.last_reset_date < today:
            usage.bought_count = 0
            usage.last_reset_date = today
            await usage.save(update_fields=["bought_count", "last_reset_date"])

        # Early checks for fast feedback. These are repeated authoritatively inside the
        # transaction below, since the confirmation prompt can sit open for a long time (and
        # several prompts can be open at once).
        if usage.bought_count + quantity > pack_name.daily_limit:
            remaining = max(0, pack_name.daily_limit - usage.bought_count)
            logger.info(
                "[PACK BUY] %s (%s) blocked by daily limit: pack=%s wanted=%s remaining=%s limit=%s",
                interaction.user, interaction.user.id, pack_name.name, quantity,
                remaining, pack_name.daily_limit,
            )
            await interaction.response.send_message(
                f"❌ Daily limit reached for **{pack_name.name}**! "
                f"You can only buy `{remaining}` more today (Daily Limit: `{pack_name.daily_limit}`).",
                ephemeral=True,
            )
            return

        # Total stock check: a pack with a purchase limit sells out across all users,
        # not just per-player-per-day.
        if (
            pack_name.purchase_limit_enabled
            and pack_name.purchase_limit
            and pack_name.total_purchased + quantity > pack_name.purchase_limit
        ):
            stock_left = max(0, pack_name.purchase_limit - pack_name.total_purchased)
            logger.info(
                "[PACK BUY] %s (%s) blocked by stock limit: pack=%s wanted=%s left=%s limit=%s",
                interaction.user, interaction.user.id, pack_name.name, quantity,
                stock_left, pack_name.purchase_limit,
            )
            await interaction.response.send_message(
                f"❌ **{pack_name.name}** is sold out! Only `{stock_left}` left in total "
                f"(Purchase Limit: `{pack_name.purchase_limit}`).",
                ephemeral=True,
            )
            return

        # Per-user permanent limit: each player can only ever buy per_user_limit of this
        # pack (opening or spending them doesn't reset the count).
        if pack_name.per_user_limit_enabled and pack_name.per_user_limit:
            user_upack = await UserPack.get_or_none(player=player, pack_type=pack_name)
            lifetime = user_upack.lifetime_purchased if user_upack else 0
            if lifetime + quantity > pack_name.per_user_limit:
                left = max(0, pack_name.per_user_limit - lifetime)
                logger.info(
                    "[PACK BUY] %s (%s) blocked by per-user limit: pack=%s wanted=%s "
                    "left=%s limit=%s",
                    interaction.user, interaction.user.id, pack_name.name, quantity,
                    left, pack_name.per_user_limit,
                )
                await interaction.response.send_message(
                    f"❌ You've reached your limit for **{pack_name.name}**! "
                    f"Only `{left}` more allowed per player "
                    f"(Per-User Limit: `{pack_name.per_user_limit}`).",
                    ephemeral=True,
                )
                return

        total_cost = pack_name.cost * quantity
        if player.pack_balance < total_cost:
            logger.info(
                "[PACK BUY] %s (%s) insufficient funds: pack=%s qty=%s cost=%s balance=%s",
                interaction.user, interaction.user.id, pack_name.name, quantity,
                total_cost, player.pack_balance,
            )
            await interaction.response.send_message(
                f"❌ You don't have enough currency! Required: `{total_cost:,}`, Balance: `{player.pack_balance:,}`.",
                ephemeral=True,
            )
            return

        confirm_view = ConfirmChoiceView(interaction)
        confirm_embed = Embed(
            title="🛒 Confirm Purchase",
            description=(
                f"Are you sure you want to buy **{quantity}x {pack_name.name}** "
                f"for **{total_cost:,} currency**?"
            ),
            color=Color.blue(),
        )
        await interaction.response.send_message(embed=confirm_embed, view=confirm_view, ephemeral=True)
        await confirm_view.wait()

        if not confirm_view.value:
            logger.info(
                "[PACK BUY] %s (%s) cancelled (or timed out) purchase of %sx %s",
                interaction.user, interaction.user.id, quantity, pack_name.name,
            )
            await interaction.followup.send("Cancelled purchase.", ephemeral=True)
            return

        # Re-validate the pack is still active and unexpired: the confirmation prompt can sit
        # open for a while, and a pack could expire or be deactivated while the user waits.
        fresh_pack = await PackType.get_or_none(pk=pack_name.pk)
        now = datetime.now(timezone.utc)
        if (
            not fresh_pack
            or not fresh_pack.active
            or (fresh_pack.expires_at and fresh_pack.expires_at <= now)
        ):
            logger.warning(
                "[PACK BUY] %s (%s) pack %s (id=%s) expired/deactivated during confirmation",
                interaction.user, interaction.user.id, pack_name.name, pack_name.pk,
            )
            await interaction.followup.send(
                "❌ This pack is no longer available for purchase.", ephemeral=True
            )
            return

        # If an admin changed the price while the prompt was open, don't charge a price the
        # user never agreed to.
        if fresh_pack.cost != pack_name.cost:
            logger.warning(
                "[PACK BUY] %s (%s) price of %s changed during confirmation: %s -> %s",
                interaction.user, interaction.user.id, fresh_pack.name,
                pack_name.cost, fresh_pack.cost,
            )
            await interaction.followup.send(
                f"❌ The price of **{fresh_pack.name}** changed while you were confirming "
                f"(now `{fresh_pack.cost:,}` each). Please run the command again.",
                ephemeral=True,
            )
            return

        today = datetime.now(timezone.utc).date()
        error: Optional[str] = None
        old_balance: Optional[int] = None
        new_balance: Optional[int] = None

        try:
            async with in_transaction():
                # Locking the player row serializes every purchase by this user, so the daily
                # limit and balance checks below can't be raced by parallel confirmations.
                p_lock = await Player.select_for_update().get(discord_id=interaction.user.id)
                pack_lock = await PackType.select_for_update().get(pk=pack_name.pk)

                dusage, _ = await UserPackDailyUsage.get_or_create(
                    player=p_lock,
                    pack_type=pack_name,
                    defaults={"bought_count": 0, "last_reset_date": today},
                )
                if dusage.last_reset_date < today:
                    dusage.bought_count = 0
                    dusage.last_reset_date = today

                if dusage.bought_count + quantity > fresh_pack.daily_limit:
                    remaining = max(0, fresh_pack.daily_limit - dusage.bought_count)
                    error = (
                        f"❌ Daily limit reached for **{fresh_pack.name}**! "
                        f"You can only buy `{remaining}` more today "
                        f"(Daily Limit: `{fresh_pack.daily_limit}`)."
                    )
                elif (
                    pack_lock.purchase_limit_enabled
                    and pack_lock.purchase_limit
                    and pack_lock.total_purchased + quantity > pack_lock.purchase_limit
                ):
                    stock_left = max(0, pack_lock.purchase_limit - pack_lock.total_purchased)
                    error = (
                        f"❌ **{fresh_pack.name}** is sold out! "
                        f"Only `{stock_left}` left in total "
                        f"(Purchase Limit: `{pack_lock.purchase_limit}`)."
                    )
                elif p_lock.pack_balance < total_cost:
                    error = "❌ Insufficient currency balance."
                else:
                    # Lock the user's pack row so the per-user lifetime counter can't be
                    # raced by parallel purchases of the same pack.
                    upack, _ = await UserPack.get_or_create(
                        player=p_lock, pack_type=pack_name, defaults={"quantity": 0}
                    )
                    upack_lock = await UserPack.select_for_update().get(pk=upack.pk)

                    if (
                        pack_lock.per_user_limit_enabled
                        and pack_lock.per_user_limit
                        and upack_lock.lifetime_purchased + quantity
                        > pack_lock.per_user_limit
                    ):
                        left = max(0, pack_lock.per_user_limit - upack_lock.lifetime_purchased)
                        error = (
                            f"❌ You've reached your limit for **{fresh_pack.name}**! "
                            f"Only `{left}` more allowed per player "
                            f"(Per-User Limit: `{pack_lock.per_user_limit}`)."
                        )
                    else:
                        old_balance = p_lock.pack_balance
                        p_lock.pack_balance -= total_cost
                        new_balance = p_lock.pack_balance
                        await p_lock.save(update_fields=["pack_balance"])

                        upack_lock.quantity = F("quantity") + quantity
                        upack_lock.lifetime_purchased = F("lifetime_purchased") + quantity
                        await upack_lock.save(
                            update_fields=["quantity", "lifetime_purchased"]
                        )

                        pack_lock.total_purchased = F("total_purchased") + quantity
                        await pack_lock.save(update_fields=["total_purchased"])

                        dusage.bought_count += quantity
                        await dusage.save(update_fields=["bought_count", "last_reset_date"])
        except Exception:
            logger.exception(
                "[PACK BUY] Transaction failed for %s (%s): %sx %s (id=%s) cost=%s",
                interaction.user, interaction.user.id, quantity, pack_name.name,
                pack_name.pk, total_cost,
            )
            await interaction.followup.send(
                "❌ Something went wrong with your purchase. "
                "You were not charged — please try again.",
                ephemeral=True,
            )
            return

        if error:
            logger.warning(
                "[PACK BUY] %s (%s) rejected inside transaction (race): pack=%s qty=%s | %s",
                interaction.user, interaction.user.id, pack_name.name, quantity, error,
            )
            await interaction.followup.send(error, ephemeral=True)
            return

        # Discord audit log for the purchase.
        buy_log_embed = Embed(
            title="Pack Purchase Log",
            description=(
                f"Buyer: {interaction.user.mention} (`{interaction.user.id}`)\n"
                f"Pack: **{quantity}x {pack_name.name}** (`#{pack_name.pk}`)\n"
                f"Unit price: **{pack_name.cost:,}** | Total: **{total_cost:,}** coins\n"
                f"Balance: `{old_balance:,}` → `{new_balance:,}`"
            ),
            color=Color.orange(),
            timestamp=datetime.now(timezone.utc),
        )
        buy_log_embed.set_footer(text="FootballDex Pack Shop Logs")
        buy_log_embed.set_thumbnail(url=interaction.user.display_avatar.url)
        await send_log_embed(self.bot, PACK_BUY_LOG_CHANNEL_ID, buy_log_embed)

        success_embed = Embed(
            title="🎉 Packs Purchased!",
            description=(
                f"{interaction.user.name} Successfully bought **{quantity}x {pack_name.name}** for **{total_cost:,} currency**!\n"
                f"Packs have been added to your untradable pack inventory.\n\n"
                f"Use `/packs list` to view your packs or `/packs open` to open them!"
            ),
            color=Color.green(),
        )
        await interaction.followup.send(embed=success_embed, ephemeral=True)

    @app_commands.command(name="list", description="View your inventory of untradable packs")
    async def list_packs(self, interaction: discord.Interaction["BallsDexBot"]):
        player, _ = await Player.get_or_create(discord_id=interaction.user.id)
        user_packs = await UserPack.filter(player=player, quantity__gt=0).select_related("pack_type")

        if not user_packs:
            logger.debug("[PACK LIST] %s (%s) has no packs", interaction.user, interaction.user.id)
            await interaction.response.send_message(
                "📦 You don't have any packs in your inventory. Buy some from `/packs shop`!",
                ephemeral=True,
            )
            return

        logger.debug(
            "[PACK LIST] %s (%s) viewed inventory (%s pack types)",
            interaction.user, interaction.user.id, len(user_packs),
        )

        embed = Embed(
            title=f"📦 {interaction.user.display_name}'s Pack Inventory",
            description="Here are the packs you currently hold in your wallet (untradable):",
            color=Color.gold(),
        )

        for up in user_packs[:MAX_EMBED_FIELDS]:
            ptype = up.pack_type
            pack_emoji = format_pack_emoji(self.bot, ptype)
            embed.add_field(
                name=truncate(f"{pack_emoji} {ptype.name} ({ptype.rarity})", 256),
                value=f"• **Quantity Owned:** `{up.quantity}`\n• **Cards per Pack:** `{ptype.card_count}`",
                inline=False,
            )

        embed.set_footer(text="Use /packs open pack_name:<pack> quantity:<amount> to open your packs!")
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="open", description="Open one or more packs from your inventory")
    @app_commands.describe(
        pack_name="Select the pack you want to open",
        quantity="Number of packs to open at the same time",
    )
    async def open_pack(
        self,
        interaction: discord.Interaction["BallsDexBot"],
        pack_name: app_commands.Transform[PackType, UserOwnedPackTransformer],
        quantity: app_commands.Range[int, 1, 100] = 1,
    ):
        if not pack_name:
            return

        logger.info(
            "[PACK OPEN] %s (%s) started opening: pack=%s (id=%s) qty=%s",
            interaction.user, interaction.user.id, pack_name.name, pack_name.pk, quantity,
        )

        player, _ = await Player.get_or_create(discord_id=interaction.user.id)
        upack = await UserPack.get_or_none(player=player, pack_type=pack_name)

        if not upack or upack.quantity < quantity:
            owned = upack.quantity if upack else 0
            logger.info(
                "[PACK OPEN] %s (%s) not enough %s: owned=%s requested=%s",
                interaction.user, interaction.user.id, pack_name.name, owned, quantity,
            )
            await interaction.response.send_message(
                f"❌ You don't have enough **{pack_name.name}** packs! Owned: `{owned}`, Requested: `{quantity}`.",
                ephemeral=True,
            )
            return

        confirm_view = ConfirmChoiceView(interaction)
        confirm_embed = Embed(
            title="🎁 Confirm Pack Opening",
            description=f"Are you sure you want to open **{quantity}x {pack_name.name}**?",
            color=Color.blue(),
        )
        await interaction.response.send_message(embed=confirm_embed, view=confirm_view, ephemeral=True)
        await confirm_view.wait()

        if not confirm_view.value:
            logger.info(
                "[PACK OPEN] %s (%s) cancelled (or timed out) opening %sx %s",
                interaction.user, interaction.user.id, quantity, pack_name.name,
            )
            await interaction.followup.send("Cancelled pack opening.", ephemeral=True)
            return

        total_cards = quantity * pack_name.card_count

        # Everything read-only is fetched BEFORE the transaction so it stays short, and so a
        # problem here (e.g. no balls to pull) returns without consuming the user's packs.
        ball_query = Ball.filter(enabled=True, hidden_from_packs=False)
        if pack_name.regime_id:
            ball_query = ball_query.filter(regime_id=pack_name.regime_id)

        all_balls = await ball_query.filter(
            rarity__gte=pack_name.min_rarity,
            rarity__lte=pack_name.max_rarity,
        ).all()

        if not all_balls:
            logger.warning(
                "[PACK OPEN] No enabled balls in rarity range %s-%s for pack %s (id=%s); "
                "falling back to all enabled balls in this pool",
                pack_name.min_rarity, pack_name.max_rarity, pack_name.name, pack_name.pk,
            )
            all_balls = await ball_query.all()

        if not all_balls:
            logger.error(
                "[PACK OPEN] No enabled balls at all; %s (%s) opening of %sx %s aborted, nothing consumed",
                interaction.user, interaction.user.id, quantity, pack_name.name,
            )
            await interaction.followup.send(
                "❌ There are no footballers available to pull right now. "
                "Your packs were not used.",
                ephemeral=True,
            )
            return

        # Store packs were previously a flat uniform pick within min_rarity/max_rarity —
        # every ball in the pool had equal odds regardless of rarity. Now weighted the same
        # way as daily/weekly, but with per-pack endpoints admins can tune in the panel via
        # rarity_weight_min / rarity_weight_max.
        weighted_pool = [
            (
                ball,
                compute_rarity_weight(
                    ball.rarity,
                    pack_name.min_rarity,
                    pack_name.max_rarity,
                    pack_name.rarity_weight_min,
                    pack_name.rarity_weight_max,
                ),
            )
            for ball in all_balls
        ]

        # Fetch the active specials ONCE for the whole opening instead of once per card.
        event_special = pack_name.special_event
        active_specials = [] if event_special else await self.get_active_specials()

        logger.debug(
            "[PACK OPEN] pool=%s balls, active_specials=%s, event_special=%s, total_cards=%s",
            len(weighted_pool), len(active_specials),
            event_special.name if event_special else None, total_cards,
        )

        pulls = []  # (instance, ball, special), in pull order

        try:
            async with in_transaction():
                upack_lock = await UserPack.select_for_update().get_or_none(
                    player=player, pack_type=pack_name
                )
                if not upack_lock or upack_lock.quantity < quantity:
                    logger.warning(
                        "[PACK OPEN] %s (%s) no longer has enough %s at lock time (race): "
                        "requested=%s, have=%s",
                        interaction.user, interaction.user.id, pack_name.name, quantity,
                        upack_lock.quantity if upack_lock else 0,
                    )
                    await interaction.followup.send(
                        "❌ You no longer have enough packs to open.", ephemeral=True
                    )
                    return

                upack_lock.quantity -= quantity
                await upack_lock.save(update_fields=["quantity"])

                for _ in range(total_cards):
                    chosen_ball = weighted_choice(weighted_pool)
                    special_bg = event_special or roll_special(
                        active_specials, pack_name.special_chance_modifier
                    )

                    inst = await BallInstance.create(
                        ball=chosen_ball,
                        player=player,
                        attack_bonus=random.randint(-20, 20),
                        health_bonus=random.randint(-20, 20),
                        special=special_bg,
                    )
                    pulls.append((inst, chosen_ball, special_bg))
        except Exception:
            # The transaction has rolled back, so no packs were consumed and no cards created.
            logger.exception(
                "[PACK OPEN] Failed opening %sx %s for %s (%s)",
                quantity, pack_name.name, interaction.user, interaction.user.id,
            )
            await interaction.followup.send(
                "❌ Something went wrong while opening your packs. "
                "Nothing was consumed — please try again.",
                ephemeral=True,
            )
            return

        if pulls:
            special_count = sum(1 for _, _, s in pulls if s)
            best = min(pulls, key=pull_sort_key)
            logger.info(
                "[PACK OPEN] %s (%s) opened %sx %s -> %s cards, %s specials | best: %s (rarity %s)%s",
                interaction.user, interaction.user.id, quantity, pack_name.name, len(pulls),
                special_count, best[1].country, best[1].rarity,
                f" [{best[2].name}]" if best[2] else "",
            )

        result_embed = Embed(
            title=f"🎉 {interaction.user.name} Opened {quantity}x {pack_name.name}!",
            description=build_pack_results(total_cards, pulls),
            color=Color.green(),
        )

        # Big openings get a compact embed plus the complete list as a text file, so the
        # channel doesn't fill up with one line per card.
        send_kwargs = {"embed": result_embed}
        if len(pulls) > PACK_OPEN_FULL_LIST_THRESHOLD:
            full_list = build_full_pull_list(pulls)
            send_kwargs["file"] = discord.File(
                io.BytesIO(full_list.encode("utf-8")), filename="pack_results.txt"
            )

        try:
            await interaction.followup.send(**send_kwargs)
        except Exception:
            # The cards were already granted, so a send failure must not look like a lost opening.
            logger.exception(
                "[PACK OPEN] Failed to send results to %s (%s); %s cards WERE granted",
                interaction.user, interaction.user.id, len(pulls),
            )
            try:
                await interaction.followup.send(
                    f"⚠️ I couldn't display the results, but your {len(pulls)} card(s) were added. "
                    f"Check your collection!",
                    ephemeral=True,
                )
            except Exception:
                pass

    def get_user_pack_tier(self, user: discord.User | discord.Member) -> dict:
        """Determines the user's tier based on their highest qualifying Discord role."""
        if not isinstance(user, discord.Member):
            return ROLE_CONFIG["default"]

        user_role_ids = {role.id for role in user.roles}
        for tier_name in ["premiumPatreon", "paidAmbassador", "ambassador", "booster"]:
            tier = ROLE_CONFIG[tier_name]
            if any(role_id in user_role_ids for role_id in tier["roleIds"]):
                return tier
        return ROLE_CONFIG["default"]

    async def get_active_specials(self) -> list[Special]:
        """Fetches the specials that are currently rollable (not hidden, inside their date
        window). Returns an empty list on failure instead of falling back to every special,
        so hidden or expired specials can never leak into a roll."""
        now = datetime.now(timezone.utc)
        try:
            return await Special.filter(
                Q(start_date__isnull=True) | Q(start_date__lte=now),
                Q(end_date__isnull=True) | Q(end_date__gte=now),
                hidden=False,
            ).all()
        except Exception:
            logger.exception("[SPECIALS] Failed to fetch active specials")
            return []

    async def get_random_special(self, modifier: float = 1.0) -> Special | None:
        """Rolls for a random active special. `modifier` scales each special's base rarity
        chance (from its own `rarity` field) — 1.0 is normal odds, 0 disables specials
        entirely, values above 1.0 increase them. The resulting per-special chance is
        clamped to 1.0 so a high modifier can't produce an invalid probability. Specials are
        rolled in random order so none gets priority from DB ordering."""
        if modifier <= 0:
            return None
        return roll_special(await self.get_active_specials(), modifier)

    async def get_random_ball(self, player: Player) -> Ball | None:
        # Endpoints unchanged from the old bucket ladder (lowest bucket weight was 20, highest
        # was 1600) — only the flat, cliff-edged steps in between are now a smooth curve.
        MIN_RARITY, MAX_RARITY = 0.5, 30.0
        MIN_WEIGHT, MAX_WEIGHT = 20.0, 1600.0

        all_balls = await Ball.filter(
            rarity__gte=MIN_RARITY, rarity__lte=MAX_RARITY, enabled=True
        ).all()

        if not all_balls:
            logger.error(
                "[DAILY BALL] No enabled balls in rarity range %s-%s", MIN_RARITY, MAX_RARITY
            )
            return None

        weighted_choices = [
            (
                ball,
                compute_rarity_weight(ball.rarity, MIN_RARITY, MAX_RARITY, MIN_WEIGHT, MAX_WEIGHT),
            )
            for ball in all_balls
        ]
        return weighted_choice(weighted_choices)

    async def getdasigmaballmate(self, player: Player) -> Ball | None:
        # Endpoints unchanged from the old bucket ladder (lowest bucket weight was 20, highest
        # was 900) — weekly's spread stays where it was, just without the flat cliffs.
        MIN_RARITY, MAX_RARITY = 0.1, 5.0
        MIN_WEIGHT, MAX_WEIGHT = 20.0, 900.0

        all_balls = await Ball.filter(
            rarity__gte=MIN_RARITY, rarity__lte=MAX_RARITY, enabled=True
        ).all()

        if not all_balls:
            logger.error(
                "[WEEKLY BALL] No enabled balls in rarity range %s-%s", MIN_RARITY, MAX_RARITY
            )
            return None

        weighted_choices = [
            (
                ball,
                compute_rarity_weight(ball.rarity, MIN_RARITY, MAX_RARITY, MIN_WEIGHT, MAX_WEIGHT),
            )
            for ball in all_balls
        ]
        return weighted_choice(weighted_choices)

    def format_special_emoji(self, special: Special | None) -> str:
        if not special:
            return ""

        if special.emoji:
            try:
                emoji_id = int(special.emoji)
                emoji = self.bot.get_emoji(emoji_id) or "⚡"
                return str(emoji)
            except ValueError:
                return special.emoji
        return "⚡"

    @owners.command(name="give")
    @app_commands.describe(
        user="User to give packs to",
        pack_name="Pack type to give (any pack, active or not)",
        quantity="How many packs to give",
    )
    async def owners_give(
        self,
        interaction: discord.Interaction["BallsDexBot"],
        user: discord.User,
        pack_name: app_commands.Transform[PackType, OwnerPackTransformer],
        quantity: app_commands.Range[int, 1, 1000] = 1,
    ):
        """Directly grants packs to a user's untradable inventory. Owners only."""
        if interaction.user.id not in ownersid:
            logger.warning(
                "[OWNER GIVE PACK] Unauthorized attempt by %s (%s) in guild=%s",
                interaction.user, interaction.user.id,
                interaction.guild.id if interaction.guild else None,
            )
            await interaction.response.send_message(
                "You are not allowed to give packs ❌", ephemeral=True
            )
            return
        if not pack_name:
            return

        target_player, _ = await Player.get_or_create(discord_id=str(user.id))
        upack, _ = await UserPack.get_or_create(
            player=target_player, pack_type=pack_name, defaults={"quantity": 0}
        )
        upack.quantity = F("quantity") + quantity
        await upack.save(update_fields=["quantity"])

        await send_log_embed(
            self.bot,
            OWNER_LOG_CHANNEL_ID,
            Embed(
                title="Owner Log: Packs Granted",
                description=(
                    f"Owner: {interaction.user.mention} (`{interaction.user.id}`)\n"
                    f"Target: {user.mention} (`{user.id}`)\n"
                    f"Pack: **{quantity}x {pack_name.name}** (`#{pack_name.pk}`)"
                ),
                color=Color.orange(),
            ),
        )

        pack_emoji = format_pack_emoji(self.bot, pack_name)
        embed = Embed(
            title="🎁 Packs Granted",
            description=(
                f"{interaction.user.mention} gave **{quantity}x {pack_emoji} {pack_name.name}** "
                f"to {user.mention}."
            ),
            color=Color.green(),
        )
        embed.set_footer(text="FootballDex Owner Tools")
        await interaction.response.send_message(embed=embed)

    @app_commands.command(
        name="daily", description="Claim your daily Footballer! (3 uses per day)"
    )
    async def daily(self, interaction: discord.Interaction["BallsDexBot"]):
        user_id = str(interaction.user.id)

        min_creation = datetime.now(timezone.utc) - timedelta(days=14)
        if interaction.user.created_at > min_creation:
            logger.info(
                "[DAILY PACK] %s (%s) rejected: account younger than 14 days (created %s)",
                interaction.user, interaction.user.id, interaction.user.created_at.isoformat(),
            )
            await interaction.response.send_message(
                "Your account must be at least 14 days old to use this command.", ephemeral=True
            )
            return

        player, _ = await Player.get_or_create(discord_id=user_id)

        # Reserve the use in the DB under a row lock so concurrent invocations can't all pass.
        allowed, new_remaining, cooldown_left = await reserve_daily_use(player.pk)
        if not allowed:
            total_seconds = int(cooldown_left.total_seconds())
            hours, minutes = total_seconds // 3600, (total_seconds % 3600) // 60
            logger.info(
                "[DAILY PACK] %s (%s) on cooldown (%s remaining)",
                interaction.user, interaction.user.id, cooldown_left,
            )
            await interaction.response.send_message(
                f"⏰ You've used all {DAILY_MAX_USES} daily packs! Come back in {hours}h {minutes}m "
                f"for your next set of daily packs.",
                ephemeral=True,
            )
            return

        try:
            await interaction.response.defer()
            ball = await self.get_random_ball(player)

            if not ball:
                logger.error(
                    "[DAILY PACK] No balls available for %s (%s), use refunded",
                    interaction.user, interaction.user.id,
                )
                await refund_daily_use(player.pk)
                await interaction.followup.send("No balls are available.", ephemeral=True)
                return

            special = await self.get_random_special()
            instance = await BallInstance.create(
                ball=ball,
                player=player,
                attack_bonus=random.randint(-20, 20),
                health_bonus=random.randint(-20, 20),
                special=special,
            )
        except Exception:
            await refund_daily_use(player.pk)
            logger.exception(
                "[DAILY PACK] Failed for %s (%s)", interaction.user, interaction.user.id
            )
            try:
                await interaction.followup.send(
                    "❌ Something went wrong with your daily pack. "
                    "Your use was not consumed — please try again.",
                    ephemeral=True,
                )
            except Exception:
                logger.exception("[DAILY PACK] Also failed to notify %s of the error", interaction.user.id)
            return

        # The card exists now, so a coin failure must not undo it: grant_coins never raises.
        coins_earned = DAILY_REWARD_COINS
        if await grant_coins(player, coins_earned) is None:
            coins_earned = 0

        logger.debug(
            "[DAILY PACK] Created instance #%s (%s) for %s (%s), starting reveal",
            f"{instance.pk:0X}", ball.country, interaction.user, interaction.user.id,
        )

        walkout_embed = Embed(title="🎉 Daily Pack Opening...", color=Color.dark_gray())
        remaining_text = (
            f"Remaining daily uses: {new_remaining}/{DAILY_MAX_USES}"
            if new_remaining > 0
            else "All daily uses consumed! Come back tomorrow."
        )
        walkout_embed.set_footer(text=remaining_text)

        # The card already exists at this point, so a failure during the cosmetic reveal must
        # never look like a lost pack: log it and tell the user where to find the card.
        try:
            msg = await interaction.followup.send(embed=walkout_embed)

            await asyncio.sleep(1.5)
            walkout_embed.description = f"✨ **Rarity:** `{ball.rarity}`"
            await msg.edit(embed=walkout_embed)

            await asyncio.sleep(1.5)
            regime_name = ball.cached_regime.name if ball.cached_regime else "Unknown"
            walkout_embed.description += f"\n💳 **Card:** **{regime_name}**"
            await msg.edit(embed=walkout_embed)

            if special:
                await asyncio.sleep(1.5)
                special_emoji = ""
                if special.emoji:
                    try:
                        emoji_id = int(special.emoji)
                        special_emoji = self.bot.get_emoji(emoji_id) or "⚡"
                    except ValueError:
                        special_emoji = special.emoji
                else:
                    special_emoji = "⚡"

                walkout_embed.description += f"\n{special_emoji} **Special:** **{special.name}**"
                await msg.edit(embed=walkout_embed)

            await asyncio.sleep(1.5)
            walkout_embed.description += (
                f"\n💖 **Health:** `{instance.health}`\n⚽ **Attack:** `{instance.attack}`"
            )
            if coins_earned:
                walkout_embed.description += f"\n🪙 **Coins:** `+{coins_earned:,}`"
            await msg.edit(embed=walkout_embed)

            await asyncio.sleep(1.5)
            special_text = f" with **{special.name}** special!" if special else "!"
            walkout_embed.title = f"🎁 You got **{ball.country}**{special_text}"
            walkout_embed.color = Color.gold()

            content, file, view = await instance.prepare_for_message(interaction)
            walkout_embed.set_image(url="attachment://" + file.filename)
            walkout_embed.set_author(
                name=interaction.user.display_name, icon_url=interaction.user.display_avatar.url
            )

            await msg.edit(embed=walkout_embed, attachments=[file], view=view)
            file.close()
        except Exception:
            logger.exception(
                "[DAILY PACK] Reveal failed for %s (%s); card #%s (%s) WAS granted",
                interaction.user, interaction.user.id, f"{instance.pk:0X}", ball.country,
            )
            try:
                await interaction.followup.send(
                    f"⚠️ The reveal animation failed, but you received **{ball.country}**. "
                    f"Check your collection!",
                    ephemeral=True,
                )
            except Exception:
                pass

        account_created = interaction.user.created_at.strftime("%Y-%m-%d %H:%M:%S")
        special_info = f" | Special: {special.name}" if special else ""

        await send_log_embed_text(
            self.bot,
            PACK_LOG_CHANNEL_ID,
            f"**{interaction.user.mention}** claimed a Daily pack and got **{ball.country}** "
            f"(Use {DAILY_MAX_USES - new_remaining}/{DAILY_MAX_USES}){special_info}\n"
            f"• Rarity: `{ball.rarity}` 💖 `{instance.attack_bonus}` ⚽ `{instance.health_bonus}`\n"
            f"• Coins: `+{coins_earned:,}`\n"
            f"• Footballer ID: `#{ball.pk:0X}`\n"
            f"• Account created: `{account_created}`",
        )


    @app_commands.command(name="weekly", description="Claim your weekly Footballer!")
    async def weekly(self, interaction: discord.Interaction["BallsDexBot"]):
        user_id = str(interaction.user.id)

        min_creation = datetime.now(timezone.utc) - timedelta(days=14)
        if interaction.user.created_at > min_creation:
            logger.info(
                "[WEEKLY PACK] %s (%s) rejected: account younger than 14 days (created %s)",
                interaction.user, interaction.user.id, interaction.user.created_at.isoformat(),
            )
            await interaction.response.send_message(
                "Your account must be at least 14 days old to use this command.", ephemeral=True
            )
            return

        player, _ = await Player.get_or_create(discord_id=user_id)

        # Reserve the claim in the DB under a row lock. It is only kept if the claim succeeds:
        # rejected or failed attempts don't cost a week.
        claimed, ready_at, previous_claim = await reserve_weekly_claim(player.pk)
        if not claimed:
            logger.info(
                "[WEEKLY PACK] %s (%s) on cooldown until %s",
                interaction.user, interaction.user.id, ready_at.isoformat(),
            )
            await interaction.response.send_message(
                f"⏰ You already claimed your weekly Footballer! "
                f"Come back {discord.utils.format_dt(ready_at, 'R')}.",
                ephemeral=True,
            )
            return

        try:
            ball = await self.getdasigmaballmate(player)

            if not ball:
                logger.error(
                    "[WEEKLY PACK] No balls available for %s (%s), claim released",
                    interaction.user, interaction.user.id,
                )
                await release_weekly_claim(player.pk, previous_claim)
                await interaction.response.send_message("No balls are available.", ephemeral=True)
                return

            special = await self.get_random_special()
            instance = await BallInstance.create(
                ball=ball,
                player=player,
                attack_bonus=random.randint(-20, 20),
                health_bonus=random.randint(-20, 20),
                special=special,
            )

            walkout_embed = discord.Embed(
                title="🎉 Weekly Pack Opening...", color=discord.Color.dark_gray()
            )
            walkout_embed.set_footer(text="Come back in 7 days for your next claim!")
            await interaction.response.defer()
            msg = await interaction.followup.send(embed=walkout_embed)
        except Exception:
            await release_weekly_claim(player.pk, previous_claim)
            logger.exception(
                "[WEEKLY PACK] Failed for %s (%s)", interaction.user, interaction.user.id
            )
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(
                        "❌ Something went wrong with your weekly pack. "
                        "Your claim was not used — please try again.",
                        ephemeral=True,
                    )
                else:
                    await interaction.response.send_message(
                        "❌ Something went wrong with your weekly pack. "
                        "Your claim was not used — please try again.",
                        ephemeral=True,
                    )
            except Exception:
                logger.exception("[WEEKLY PACK] Also failed to notify %s of the error", interaction.user.id)
            return

        # The card exists now, so a coin failure must not undo it: grant_coins never raises.
        coins_earned = WEEKLY_REWARD_COINS
        if await grant_coins(player, coins_earned) is None:
            coins_earned = 0

        logger.debug(
            "[WEEKLY PACK] Created instance #%s (%s) for %s (%s), starting reveal",
            f"{instance.pk:0X}", ball.country, interaction.user, interaction.user.id,
        )

        # The card already exists, so a failure during the cosmetic reveal must not look like
        # a lost claim.
        try:
            await asyncio.sleep(1.5)
            walkout_embed.description = f"✨ **Rarity:** `{ball.rarity}`"
            await msg.edit(embed=walkout_embed)

            await asyncio.sleep(1.5)
            regime_name = ball.cached_regime.name if ball.cached_regime else "Unknown"
            walkout_embed.description += f"\n💳 **Card:** **{regime_name}**"
            await msg.edit(embed=walkout_embed)

            if special:
                await asyncio.sleep(1.5)
                special_emoji = ""
                if special.emoji:
                    try:
                        emoji_id = int(special.emoji)
                        special_emoji = self.bot.get_emoji(emoji_id) or "⚡"
                    except ValueError:
                        special_emoji = special.emoji
                else:
                    special_emoji = "⚡"

                walkout_embed.description += f"\n{special_emoji} **Special:** **{special.name}**"
                await msg.edit(embed=walkout_embed)

            await asyncio.sleep(1.5)
            walkout_embed.description += (
                f"\n💖 **Health:** `{instance.health}`\n⚽ **Attack:** `{instance.attack}`"
            )
            if coins_earned:
                walkout_embed.description += f"\n🪙 **Coins:** `+{coins_earned:,}`"
            await msg.edit(embed=walkout_embed)

            await asyncio.sleep(1.5)
            special_text = f" with **{special.name}** special!" if special else "!"
            walkout_embed.title = f"🎁 You got **{ball.country}**{special_text}"
            walkout_embed.color = discord.Color.from_rgb(229, 255, 0)

            content, file, view = await instance.prepare_for_message(interaction)
            walkout_embed.set_image(url="attachment://" + file.filename)
            walkout_embed.set_author(
                name=interaction.user.display_name, icon_url=interaction.user.display_avatar.url
            )

            await msg.edit(embed=walkout_embed, attachments=[file], view=view)
            file.close()
        except Exception:
            logger.exception(
                "[WEEKLY PACK] Reveal failed for %s (%s); card #%s (%s) WAS granted",
                interaction.user, interaction.user.id, f"{instance.pk:0X}", ball.country,
            )
            try:
                await interaction.followup.send(
                    f"⚠️ The reveal animation failed, but you received **{ball.country}**. "
                    f"Check your collection!",
                    ephemeral=True,
                )
            except Exception:
                pass

        account_created = interaction.user.created_at.strftime("%Y-%m-%d %H:%M:%S")
        special_info = f" | Special: {special.name}" if special else ""

        await send_log_embed_text(
            self.bot,
            PACK_LOG_CHANNEL_ID,
            f"**{interaction.user.mention}** claimed a Weekly pack and got **{ball.country}**{special_info}\n"
            f"• Rarity: `{ball.rarity}` 💖 `{instance.attack_bonus}` ⚽ `{instance.health_bonus}`\n"
            f"• Coins: `+{coins_earned:,}`\n"
            f"• Footballer ID: `#{ball.pk:0X}`\n"
            f"• Account created: `{account_created}`",
        )



class Coins(commands.GroupCog, name="coins"):
    """
    Currency / wallet management commands, separated from the packs group.
    """

    def __init__(self, bot: BallsDexBot):
        self.bot = bot
        super().__init__()

    owners = app_commands.Group(name="owners", description="Owner-only commands")

    async def safe_send_pinged_embed(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        embed: discord.Embed,
        *,
        content_mention: str | None = None,
    ):
        allowed = discord.AllowedMentions(users=True, roles=False, everyone=False)
        content = content_mention or user.mention

        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    content=content, embed=embed, allowed_mentions=allowed
                )
                return
        except discord.InteractionResponded:
            pass
        except Exception:
            logger.exception("[SAFE SEND] interaction.response.send_message failed")

        try:
            await interaction.followup.send(content=content, embed=embed, allowed_mentions=allowed)
            return
        except discord.NotFound:
            logger.warning("[SAFE SEND] followup not found (interaction expired), trying channel")
        except Exception:
            logger.exception("[SAFE SEND] interaction.followup.send failed")

        try:
            if interaction.channel:
                await interaction.channel.send(
                    content=content, embed=embed, allowed_mentions=allowed
                )
                return
        except Exception:
            logger.exception("[SAFE SEND] channel.send fallback failed")

        logger.error("[SAFE SEND] All delivery methods failed for user %s", user.id)

    @owners.command(name="add")
    async def owners_add(
        self,
        interaction: discord.Interaction["BallsDexBot"],
        user: discord.User,
        amount: app_commands.Range[int, 1, MAX_CURRENCY_AMOUNT],
    ):
        """Add currency to a user's wallet (owners only)."""
        if interaction.user.id not in ownersid:
            logger.warning(
                "[OWNER COINS] Unauthorized ADD attempt by %s (%s): target=%s (%s) amount=%s",
                interaction.user, interaction.user.id, user, user.id, f"{amount:,}",
            )
            await interaction.response.send_message(
                "You are not allowed to add currency to other people or yourself ❌", ephemeral=True
            )
            return

        target_player, _ = await Player.get_or_create(
            discord_id=str(user.id), defaults={"pack_balance": 0}
        )

        # Lock the row so a concurrent buy/give can't overwrite this change with a stale balance.
        async with in_transaction():
            locked = await Player.select_for_update().get(pk=target_player.pk)
            old_balance = locked.pack_balance
            locked.pack_balance += amount
            await locked.save(update_fields=["pack_balance"])
            new_balance = locked.pack_balance

        await send_log_embed(
            self.bot,
            OWNER_LOG_CHANNEL_ID,
            discord.Embed(
                title="Owner Log: Currency Added",
                description=(
                    f"Owner: {interaction.user.mention} (`{interaction.user.id}`)\n"
                    f"Target: {user.mention} (`{user.id}`)\n"
                    f"Amount: **{amount:,}**\n"
                    f"Balance: `{old_balance:,}` → `{new_balance:,}`"
                ),
                color=discord.Color.orange(),
            ),
        )

        embed = discord.Embed(
            title="🪙 Currency Added Successfully!",
            description=(
                f"**{interaction.user.display_name}** has added **{amount:,}** currency to your balance! 🎁\n\n"
                f"🪙 **Your New Balance:** `{new_balance:,} coins`"
            ),
            color=discord.Color.green(),
        )
        embed.set_footer(text="FootballDex Wallet System")
        embed.set_thumbnail(url=user.display_avatar.url)

        await self.safe_send_pinged_embed(
            interaction, user, embed, content_mention=f"{user.mention}"
        )

    @owners.command(name="remove")
    async def owners_remove(
        self,
        interaction: discord.Interaction["BallsDexBot"],
        user: discord.User,
        amount: app_commands.Range[int, 1, MAX_CURRENCY_AMOUNT],
    ):
        """Remove currency from a user's wallet (owners only)."""
        if interaction.user.id not in ownersid:
            logger.warning(
                "[OWNER COINS] Unauthorized REMOVE attempt by %s (%s): target=%s (%s) amount=%s",
                interaction.user, interaction.user.id, user, user.id, f"{amount:,}",
            )
            await interaction.response.send_message(
                "You are not allowed to remove currency from other people or yourself ❌",
                ephemeral=True,
            )
            return

        target_player, _ = await Player.get_or_create(discord_id=str(user.id))

        async with in_transaction():
            locked = await Player.select_for_update().get(pk=target_player.pk)
            old_balance = locked.pack_balance
            locked.pack_balance = max(0, locked.pack_balance - amount)
            actually_removed = old_balance - locked.pack_balance  # may be less than `amount`
            await locked.save(update_fields=["pack_balance"])
            new_balance = locked.pack_balance

        await send_log_embed(
            self.bot,
            OWNER_LOG_CHANNEL_ID,
            discord.Embed(
                title="Owner Log: Currency Removed",
                description=(
                    f"Owner: {interaction.user.mention} (`{interaction.user.id}`)\n"
                    f"Target: {user.mention} (`{user.id}`)\n"
                    f"Requested: **{amount:,}** | Actually removed: **{actually_removed:,}**\n"
                    f"Balance: `{old_balance:,}` → `{new_balance:,}`"
                ),
                color=discord.Color.orange(),
            ),
        )

        embed = discord.Embed(
            title="🪙 Currency Removed!",
            description=(
                f"{interaction.user.mention} has removed **{amount:,}** currency from {user.mention}'s wallet.\n"
                f"🪙 **{user.name}'s New Balance**: `{new_balance:,} coins`"
            ),
            color=discord.Color.red(),
        )
        embed.set_footer(text="FootballDex Economy System")
        embed.set_thumbnail(url=user.display_avatar.url)

        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="give", description="Give currency to another user")
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 10, key=lambda i: i.user.id)
    async def give(
        self,
        interaction: discord.Interaction["BallsDexBot"],
        member: discord.Member,
        amount: app_commands.Range[int, 1, MAX_CURRENCY_AMOUNT],
    ):
        """Give currency to a user or a friend!"""

        if interaction.user.id == member.id:
            logger.info(
                "[COINS GIVE] %s (%s) tried to give currency to themselves",
                interaction.user, interaction.user.id,
            )
            await interaction.response.send_message(
                "You cannot give currency to yourself.", ephemeral=True
            )
            return

        if member.bot:
            logger.info(
                "[COINS GIVE] %s (%s) tried to give currency to bot %s (%s)",
                interaction.user, interaction.user.id, member, member.id,
            )
            await interaction.response.send_message(
                "You cannot give currency to bots.", ephemeral=True
            )
            return

        sender, _ = await Player.get_or_create(discord_id=str(interaction.user.id))
        receiver, _ = await Player.get_or_create(discord_id=str(member.id))

        error: Optional[str] = None
        locked_sender = None
        locked_receiver = None

        async with in_transaction():
            # Lock both rows in a fixed (pk) order so two opposite transfers can't deadlock,
            # and so the balance check and the update happen atomically.
            locked_rows = await (
                Player.select_for_update()
                .filter(pk__in=[sender.pk, receiver.pk])
                .order_by("id")
            )
            locked = {p.pk: p for p in locked_rows}
            locked_sender = locked[sender.pk]
            locked_receiver = locked[receiver.pk]

            if locked_sender.pack_balance < amount:
                error = (
                    f"You don't have enough currency. You currently have "
                    f"**{locked_sender.pack_balance:,} coins**."
                )
            else:
                locked_sender.pack_balance -= amount
                locked_receiver.pack_balance += amount
                await locked_sender.save(update_fields=["pack_balance"])
                await locked_receiver.save(update_fields=["pack_balance"])

        if error:
            logger.info(
                "[COINS GIVE] %s (%s) -> %s (%s) failed: insufficient funds (amount=%s, balance=%s)",
                interaction.user, interaction.user.id, member, member.id,
                f"{amount:,}", f"{locked_sender.pack_balance:,}",
            )
            await interaction.response.send_message(error, ephemeral=True)
            return

        sender = locked_sender
        receiver = locked_receiver

        log_embed = discord.Embed(
            title="Currency Transfer Log",
            description=(
                f"Sender: {interaction.user.mention}\n"
                f"Receiver: {member.mention}\n"
                f"Amount: **{amount:,}** coins\n\n"
                f"Sender New Balance: **{sender.pack_balance:,}**\n"
                f"Receiver New Balance: **{receiver.pack_balance:,}**"
            ),
            color=discord.Color.orange(),
        )
        log_embed.set_footer(text="FootballDex Economy Logs")
        await send_log_embed(self.bot, COINS_LOG_CHANNEL_ID, log_embed)

        embed = discord.Embed(
            title="💸 Currency Transferred!",
            description=(
                f"{interaction.user.mention} gave **{amount:,} coins** to {member.mention}.\n\n"
                f"**{interaction.user.name}** now has **{sender.pack_balance:,} coins**.\n"
                f"**{member.name}** now has **{receiver.pack_balance:,} coins**."
            ),
            color=discord.Color.green(),
        )

        embed.set_footer(text="FootballDex Economy")
        await interaction.response.send_message(
            content=f"{interaction.user.mention} {member.mention}", embed=embed
        )

    @app_commands.command(name="leaderboard", description="View the top 10 richest users")
    @app_commands.guild_only()
    async def leaderboard(self, interaction: discord.Interaction["BallsDexBot"]):
        """See the top 10 richest users with the most currency!"""

        top_players = await Player.filter(pack_balance__gt=0).order_by("-pack_balance").limit(10)

        if not top_players:
            logger.debug("[COINS LEADERBOARD] %s (%s) viewed an empty leaderboard",
                         interaction.user, interaction.user.id)
            await interaction.response.send_message("No one has any currency yet.", ephemeral=True)
            return

        logger.debug("[COINS LEADERBOARD] %s (%s) viewed the leaderboard",
                     interaction.user, interaction.user.id)

        embed = discord.Embed(title="🤑 Currency Leaderboard", color=discord.Color.gold())
        description = ""

        for index, player in enumerate(top_players, start=1):
            user = interaction.guild.get_member(int(player.discord_id))
            username = user.name if user else f"<@{player.discord_id}>"
            description += f"**#{index}** — {username} • **{player.pack_balance:,} coins**\n"

        embed.description = description
        embed.set_footer(text="FootballDex Economy")
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="wallet", description="Check your wallet balance")
    @app_commands.checks.cooldown(1, 10, key=lambda i: i.user.id)
    async def wallet(self, interaction: discord.Interaction["BallsDexBot"]):
        player, _ = await Player.get_or_create(discord_id=str(interaction.user.id))
        balance = player.pack_balance
        logger.debug("[WALLET] %s (%s) checked balance: %s",
                     interaction.user, interaction.user.id, f"{balance:,}")
        embed = discord.Embed(
            title=f"🪙 {interaction.user.name}'s Wallet",
            description=f"You currently have **{balance:,} coins**.",
            color=discord.Color.green(),
        )
        embed.set_footer(text="FootballDex Wallet")
        await interaction.response.send_message(embed=embed, ephemeral=False)