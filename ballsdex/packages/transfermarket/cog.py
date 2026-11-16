import asyncio
import logging
import math
import statistics
import weakref
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks
from tortoise.expressions import F, Q
from tortoise.transactions import in_transaction

from ballsdex.core.models import (
    Ball,
    BallInstance,
    MarketListing,
    Player,
    Special,
    XiTeam,
    specials,
)
from ballsdex.core.utils.buttons import ConfirmChoiceView
from ballsdex.core.utils.transformers import (
    BallInstanceTransformer,
    BallTransformer,
    SpecialTransformer,
)

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot

log = logging.getLogger("ballsdex.packages.transfermarket")

# ---- Config (fee / price limits / duration are pending client answers) ----
LISTING_DURATION = timedelta(hours=72)
REMOVAL_COOLDOWN = timedelta(seconds=120)  # card stays locked this long after manual removal
FEE_PERCENT = 0  # % taken from the seller on each sale
MIN_PRICE, MAX_PRICE = 1, 100_000_000  # pack_balance is a 32-bit int
MAX_BALANCE = 2_147_483_647  # 32-bit signed int ceiling for pack_balance
BULK_MAX = 25
SWEEP_SECONDS = 30
HUB_TIMEOUT = 300

# ---- Logging ----
LOG_CHANNEL_ID = 1341228457417248940  # <-- paste the channel ID where every listing and purchase is logged (0 = logging off)

SORT_LABELS = {
    "newest": "Newly listed",
    "price_low": "Price: low → high",
    "price_high": "Price: high → low",
    "most_items": "Most items",  # sellers view only
}
ORDER = {
    "newest": ("-created_at",),
    "price_low": ("price", "-created_at"),
    "price_high": ("-price", "-created_at"),
}
# sellers view: (sort key on the per-seller aggregate, descending?)
SELLER_SORT = {
    "newest": (lambda a: a["new"], True),
    "price_low": (lambda a: a["lo"], False),
    "price_high": (lambda a: a["hi"], True),
    "most_items": (lambda a: a["n"], True),
}
TITLES = {"footballers": "Footballers", "sellers": "Sellers", "special": "Specials", "mine": "My listings"}
FEE_LINE = f"\n💸 A **{FEE_PERCENT}%** market fee is taken when it sells." if FEE_PERCENT else ""
GENERIC_ERROR = "❌ Something went wrong. You were not charged. Please try again."


def _as_int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def cards_in_lineup(player_id: int, card_ids: list[int]) -> set[int]:
    """Ids among `card_ids` placed in any of this player's saved Starting XI teams."""
    wanted = set(card_ids)
    used: set[int] = set()
    for team in await XiTeam.filter(player_id=player_id):
        for value in (team.slots or {}).values():
            card_id = _as_int(value)
            if card_id in wanted:
                used.add(card_id)
    return used


async def strip_from_lineups(player_id: int, card_id: int) -> None:
    """Remove a sold card from the previous owner's XI teams so no team points at a card they lost."""
    for team in await XiTeam.filter(player_id=player_id):
        slots = team.slots or {}
        kept = {k: v for k, v in slots.items() if _as_int(v) != card_id}
        if len(kept) != len(slots):
            team.slots = kept
            await team.save(update_fields=["slots"])


SPARKS = "▁▂▃▄▅▆▇█"
TREND_EPS = 3.0  # % change smaller than this counts as "stable"
HISTORY_WINDOW = 500  # most recent sales used for history stats


def sparkline(prices: list[int]) -> str:
    """Tiny text chart. `prices` is oldest -> newest."""
    lo, hi = min(prices), max(prices)
    if lo == hi:
        return SPARKS[3] * len(prices)
    top = len(SPARKS) - 1
    return "".join(SPARKS[round((p - lo) / (hi - lo) * top)] for p in prices)


def price_trend(prices: list[int]) -> tuple[str, str, str, float]:
    """`prices` is newest -> oldest. Returns (emoji, headline, detail, pct).

    Compares the average of the latest k sales against the k sales before them
    (k = up to 5), so one odd sale doesn't flip the trend.
    """
    n = len(prices)
    if n < 2:
        return "➡️", "Not enough data", "Needs at least 2 sales to show a trend.", 0.0
    k = min(5, n // 2)
    recent = sum(prices[:k]) / k
    prev = sum(prices[k : 2 * k]) / k
    pct = (recent - prev) / prev * 100 if prev else 0.0
    plural = "s" if k != 1 else ""
    detail = f"Latest {k} sale{plural} avg **{recent:,.0f}** vs previous {k} avg **{prev:,.0f}**"
    if pct >= TREND_EPS:
        return "📈", f"Rising ({pct:+.1f}%)", detail, pct
    if pct <= -TREND_EPS:
        return "📉", f"Dropping ({pct:+.1f}%)", detail, pct
    return "➡️", f"Stable ({pct:+.1f}%)", detail, pct


class NavButton(discord.ui.Button):
    def __init__(self, market: "MarketView", action: str, **kwargs):
        super().__init__(style=discord.ButtonStyle.secondary, **kwargs)
        self.market = market
        self.action = action

    async def callback(self, interaction: discord.Interaction):
        await self.market.handle(interaction, self.action)


class PickSelect(discord.ui.Select):
    def __init__(self, market: "MarketView", action: str, options, placeholder: str, row: int):
        super().__init__(placeholder=placeholder, options=options, row=row)
        self.market = market
        self.action = action

    async def callback(self, interaction: discord.Interaction):
        await self.market.handle(interaction, self.action, self.values[0])


class MarketView(discord.ui.View):
    """One ephemeral hub: paging, sorting, buying (or removing, in `mine` mode)."""

    def __init__(
        self,
        cog: "TransferMarket",
        origin: discord.Interaction,
        mode: str,
        sort: str,
        per_page: int,
        name: Optional[str],
        seller_id: Optional[int],
    ):
        super().__init__(timeout=HUB_TIMEOUT)
        self.cog = cog
        self.origin = origin
        self.user_id = origin.user.id
        self.mode = mode
        self.sort = sort
        self.per_page = per_page
        self.name = name
        self.seller_id = seller_id
        self.drilled = False  # True when a seller was picked from the sellers view
        self.page = 0
        self.pages = 1
        self.total = 0
        self.items: list = []

    # ---------- data ----------
    async def load(self):
        qs = self.cog.active()
        if self.mode == "mine":
            qs = qs.filter(seller__discord_id=self.user_id)
        else:
            qs = qs.exclude(seller__discord_id=self.user_id)
        if self.seller_id and self.mode != "sellers":
            qs = qs.filter(seller__discord_id=self.seller_id)
        if self.mode == "special":
            qs = qs.filter(ball_instance__special_id__isnull=False)
        if self.name:
            cond = Q(ball_instance__ball__country__icontains=self.name)
            if self.mode == "special":
                cond |= Q(ball_instance__special__name__icontains=self.name)
            qs = qs.filter(cond)

        if self.mode == "sellers":
            agg: dict[int, dict] = {}
            rows = await qs.limit(20000).values_list("seller__discord_id", "price", "created_at")
            for did, price, created in rows:
                a = agg.setdefault(did, {"n": 0, "lo": price, "hi": price, "new": created})
                a["n"] += 1
                a["lo"] = min(a["lo"], price)
                a["hi"] = max(a["hi"], price)
                a["new"] = max(a["new"], created)
            keyfn, desc = SELLER_SORT[self.sort]
            ordered = sorted(agg.items(), key=lambda kv: keyfn(kv[1]), reverse=desc)
            self.total = len(ordered)
            self._clamp()
            start = self.page * self.per_page
            self.items = ordered[start : start + self.per_page]
        else:
            self.total = await qs.count()
            self._clamp()
            self.items = (
                await qs.order_by(*ORDER[self.sort])
                .offset(self.page * self.per_page)
                .limit(self.per_page)
                .prefetch_related("ball_instance", "seller")
            )

    def _clamp(self):
        self.pages = max(1, math.ceil(self.total / self.per_page))
        self.page = max(0, min(self.page, self.pages - 1))

    # ---------- rendering ----------
    def _seller_name(self, discord_id: int) -> str:
        user = self.cog.bot.get_user(discord_id)
        return user.display_name if user else f"Seller {discord_id}"

    def _card_desc(self, card: BallInstance) -> str:
        return card.description(short=True, include_emoji=True, bot=self.cog.bot)

    def _line(self, listing) -> str:
        card = listing.ball_instance
        ends = f" · ⏳ {discord.utils.format_dt(listing.expires_at, 'R')}" if listing.expires_at else ""
        who = "" if self.mode == "mine" else f" · <@{listing.seller.discord_id}>"
        return f"`#{card.pk:0X}` {self._card_desc(card)} — **{listing.price:,}** 💰{who}{ends}"

    def _options(self) -> list[discord.SelectOption]:
        opts = []
        for item in self.items:
            if self.mode == "sellers":
                did, a = item
                opts.append(
                    discord.SelectOption(
                        label=f"{self._seller_name(did)} — {a['n']} card{'s' if a['n'] != 1 else ''}"[:100],
                        description=f"from {a['lo']:,} currency",
                        value=str(did),
                    )
                )
            else:
                card = item.ball_instance
                label = f"#{card.pk:0X} {card.countryball.country}"
                special = specials.get(card.special_id) if card.special_id else None
                if special:
                    label += f" ({special.name})"
                opts.append(
                    discord.SelectOption(
                        label=label[:100],
                        description="Click to remove" if self.mode == "mine" else f"{item.price:,} currency",
                        value=str(item.pk),
                    )
                )
        return opts

    def render(self) -> discord.Embed:
        self.clear_items()
        self.add_item(NavButton(self, "prev", emoji="◀", disabled=self.page <= 0, row=0))
        self.add_item(discord.ui.Button(label=f"{self.page + 1}/{self.pages}", disabled=True, row=0))
        self.add_item(NavButton(self, "next", emoji="▶", disabled=self.page >= self.pages - 1, row=0))
        self.add_item(NavButton(self, "refresh", emoji="🔄", row=0))
        if self.drilled:
            self.add_item(NavButton(self, "back", label="All sellers", row=0))

        keys = list(SORT_LABELS) if self.mode == "sellers" else ["newest", "price_low", "price_high"]
        self.add_item(
            PickSelect(
                self,
                "sort",
                [discord.SelectOption(label=SORT_LABELS[k], value=k, default=k == self.sort) for k in keys],
                "Sort by",
                row=1,
            )
        )
        if self.items:
            placeholder = {
                "sellers": "Open a seller's listings",
                "mine": "Remove one of your listings",
            }.get(self.mode, "Pick a card to buy")
            self.add_item(PickSelect(self, "pick", self._options(), placeholder, row=2))

        if self.mode == "sellers":
            lines = [
                f"<@{did}> — **{a['n']}** card{'s' if a['n'] != 1 else ''} · from **{a['lo']:,}** 💰"
                for did, a in self.items
            ]
            unit = "sellers"
        else:
            lines = [self._line(l) for l in self.items]
            unit = "listings"

        title = f"🛒 Transfer Market · {TITLES[self.mode]}"
        if self.drilled and self.seller_id:
            title += f" · {self._seller_name(self.seller_id)}"
        embed = discord.Embed(
            title=title,
            description="\n".join(lines) or "*Nothing matches right now.*",
            color=discord.Color.gold(),
        )
        embed.set_footer(text=f"{self.total} {unit} · {SORT_LABELS[self.sort]}")
        return embed

    # ---------- interaction ----------
    async def handle(self, interaction: discord.Interaction, action: str, value: Optional[str] = None):
        if action == "pick" and self.mode != "sellers":
            return await self.buy_or_remove(interaction, int(value))

        if action == "pick":  # sellers view → drill into one seller
            self.seller_id = int(value)
            self.mode = "footballers"
            self.drilled = True
            self.page = 0
            if self.sort == "most_items":
                self.sort = "newest"
        elif action == "prev":
            self.page = max(0, self.page - 1)
        elif action == "next":
            self.page += 1
        elif action == "sort":
            self.sort = value
            self.page = 0
        elif action == "back":
            self.mode, self.seller_id, self.drilled, self.page = "sellers", None, False, 0

        await interaction.response.defer()
        await self.load()
        await interaction.edit_original_response(embed=self.render(), view=self)

    async def buy_or_remove(self, interaction: discord.Interaction, listing_id: int):
        cog = self.cog
        listing = await cog.active().filter(pk=listing_id).prefetch_related("ball_instance", "seller").first()
        if not listing:
            await interaction.response.send_message("❌ That listing is no longer available.", ephemeral=True)
        else:
            desc = self._card_desc(listing.ball_instance)
            if self.mode == "mine":
                embed = discord.Embed(
                    title="Remove listing?",
                    description=(
                        f"Remove **{desc}** from the market?\n"
                        f"⏳ The card stays untradable for {int(REMOVAL_COOLDOWN.total_seconds())}s."
                    ),
                    color=discord.Color.orange(),
                )
                if await cog.confirm(interaction, embed):
                    try:
                        msg = await cog.execute_remove(interaction.user.id, listing_id)
                    except Exception:
                        log.exception("Market remove failed (listing %s)", listing_id)
                        msg = "❌ Something went wrong. Your listing was not changed. Please try again."
                    await interaction.followup.send(msg, ephemeral=True)
            else:
                embed = discord.Embed(
                    title="Confirm purchase",
                    description=f"Buy **{desc}** for **{listing.price:,} currency**?",
                    color=discord.Color.blue(),
                )
                if await cog.confirm(interaction, embed):
                    try:
                        msg, sale = await cog.execute_buy(interaction.user.id, listing_id)
                    except Exception:
                        log.exception("Market buy failed (listing %s)", listing_id)
                        msg, sale = GENERIC_ERROR, None
                    await interaction.followup.send(msg, ephemeral=True)
                    if sale:  # purchase is committed: log it and DM the seller
                        await cog.notify_sale(sale)
        try:
            await self.load()
            await self.origin.edit_original_response(embed=self.render(), view=self)
        except discord.HTTPException:
            pass
        except Exception:
            log.exception("Market hub refresh failed")

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        try:
            await self.origin.edit_original_response(view=self)
        except discord.HTTPException:
            pass


@app_commands.guild_only()
class TransferMarket(commands.GroupCog, name="transfermarket"):
    """
    Virtual transfer market for buying and selling footballers with currency.
    """

    def __init__(self, bot: "BallsDexBot"):
        self.bot = bot
        # Weak values: a lock disappears once nobody is holding or waiting on it,
        # so this dict doesn't grow forever.
        self.user_locks: "weakref.WeakValueDictionary[int, asyncio.Lock]" = weakref.WeakValueDictionary()

    async def cog_load(self):
        self.sweep.start()

    async def cog_unload(self):
        self.sweep.cancel()

    # ---------- helpers ----------
    def get_lock(self, user_id: int) -> asyncio.Lock:
        lock = self.user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self.user_locks[user_id] = lock
        return lock

    def active(self):
        now = datetime.now(timezone.utc)
        return MarketListing.filter(status="ACTIVE").filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=now)
        )

    async def confirm(self, interaction: discord.Interaction, embed: discord.Embed) -> bool:
        view = ConfirmChoiceView(interaction)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        await view.wait()
        return bool(view.value)

    # ---------- logging + notifications (never raise into the buy/list flow) ----------
    async def _send_log(self, embed: discord.Embed):
        if not LOG_CHANNEL_ID:
            return
        try:
            channel = self.bot.get_channel(LOG_CHANNEL_ID) or await self.bot.fetch_channel(LOG_CHANNEL_ID)
            await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            log.exception("Couldn't send market log to channel %s", LOG_CHANNEL_ID)

    async def notify_listing(self, uid: int, descs: list[str], price: int, expires: datetime):
        try:
            n = len(descs)
            body = "\n".join(f"• {d}" for d in descs)
            if len(body) > 3900:
                body = body[:3900].rsplit("\n", 1)[0] + "\n…"
            embed = discord.Embed(
                title="📋 New listing" if n == 1 else f"📋 New bulk listing ×{n}",
                description=body,
                color=discord.Color.gold(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.add_field(name="Seller", value=f"<@{uid}> (`{uid}`)", inline=True)
            embed.add_field(
                name="Price",
                value=f"**{price:,}**" if n == 1 else f"**{price:,}** each\n**{price * n:,}** total",
                inline=True,
            )
            embed.add_field(name="Expires", value=discord.utils.format_dt(expires, "R"), inline=True)
            await self._send_log(embed)
        except Exception:
            log.exception("notify_listing failed")

    async def notify_sale(self, sale: dict):
        await self._log_sale(sale)
        await self._dm_seller(sale)

    async def _log_sale(self, sale: dict):
        try:
            embed = discord.Embed(
                title="✅ Card sold",
                description=sale["desc"],
                color=discord.Color.green(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.add_field(name="Price", value=f"**{sale['price']:,}**", inline=True)
            if sale["fee"]:
                embed.add_field(name="Fee", value=f"**{sale['fee']:,}**", inline=True)
            embed.add_field(name="Seller", value=f"<@{sale['seller_did']}> (`{sale['seller_did']}`)", inline=False)
            embed.add_field(name="Buyer", value=f"<@{sale['buyer_did']}> (`{sale['buyer_did']}`)", inline=False)
            embed.set_footer(text=f"Listing #{sale['listing_id']} · Card #{sale['card_id']:0X}")
            await self._send_log(embed)
        except Exception:
            log.exception("_log_sale failed")

    async def _dm_seller(self, sale: dict):
        seller_did = sale["seller_did"]
        if not sale.get("dm_enabled", True):
            return
        try:
            user = self.bot.get_user(seller_did) or await self.bot.fetch_user(seller_did)
            embed = discord.Embed(
                title="💰 Your card was sold!",
                description=f"**{sale['desc']}** was bought by <@{sale['buyer_did']}> for **{sale['price']:,}** currency.",
                color=discord.Color.green(),
                timestamp=datetime.now(timezone.utc),
            )
            received = f"**{sale['payout']:,}**"
            if sale["fee"]:
                received += f" (after a {sale['fee']:,} market fee)"
            embed.add_field(name="You received", value=received, inline=True)
            embed.add_field(name="New balance", value=f"**{sale['seller_balance']:,}**", inline=True)
            embed.set_footer(text="Don't want these DMs? Use /transfermarket dm disabled")
            await user.send(embed=embed)
        except (discord.Forbidden, discord.NotFound):
            pass  # DMs closed or user gone: nothing to do
        except Exception:
            log.exception("Couldn't DM seller %s", seller_did)

    # ---------- expiry + restart-safe unlocking ----------
    @tasks.loop(seconds=SWEEP_SECONDS)
    async def sweep(self):
        try:
            now = datetime.now(timezone.utc)
            await MarketListing.filter(status="ACTIVE", expires_at__lte=now).update(
                status="EXPIRED", removed_at=F("expires_at")
            )
            due = (
                await MarketListing.filter(
                    status__in=["REMOVED", "EXPIRED", "CANCELLED"], card_unlocked=False
                )
                .filter(Q(removed_at__isnull=True) | Q(removed_at__lte=now - REMOVAL_COOLDOWN))
                .limit(200)
            )
            for listing in due:
                async with in_transaction():
                    still_listed = await MarketListing.filter(
                        ball_instance_id=listing.ball_instance_id, status="ACTIVE"
                    ).exists()
                    if not still_listed:
                        await BallInstance.filter(pk=listing.ball_instance_id, tradeable=False).update(
                            tradeable=True
                        )
                    await MarketListing.filter(pk=listing.pk).update(card_unlocked=True)
        except Exception:
            log.exception("Market sweep failed")

    @sweep.before_loop
    async def _before_sweep(self):
        await self.bot.wait_until_ready()

    # ---------- write paths ----------
    async def create_listings(
        self, uid: int, card_ids: list[int], price: int, skip_favorites: bool
    ) -> tuple[int, int]:
        """Returns (listed, skipped_because_in_a_starting_xi)."""
        async with self.get_lock(uid):
            async with in_transaction():
                player, _ = await Player.get_or_create(discord_id=uid)
                qs = BallInstance.filter(pk__in=card_ids, player=player, tradeable=True, deleted=False)
                if skip_favorites:
                    qs = qs.filter(favorite=False)
                cards = [c for c in await qs.select_for_update() if c.is_tradeable]
                blocked = await cards_in_lineup(player.pk, [c.pk for c in cards])
                cards = [c for c in cards if c.pk not in blocked]
                if not cards:
                    return 0, len(blocked)
                expires = datetime.now(timezone.utc) + LISTING_DURATION
                await MarketListing.bulk_create(
                    [
                        MarketListing(
                            seller=player,
                            ball_instance=c,
                            price=price,
                            status="ACTIVE",
                            expires_at=expires,
                            card_unlocked=False,
                        )
                        for c in cards
                    ]
                )
                await BallInstance.filter(pk__in=[c.pk for c in cards]).update(tradeable=False)
                descs = [c.description(short=True, include_emoji=True, bot=self.bot) for c in cards]
                result = (len(cards), len(blocked))
        # committed: now log it (a logging failure can never undo or block the listing)
        await self.notify_listing(uid, descs, price, expires)
        return result

    async def execute_buy(self, uid: int, listing_id: int) -> tuple[str, Optional[dict]]:
        """Returns (message for the buyer, sale info for logs/DMs or None if nothing was bought)."""
        now = datetime.now(timezone.utc)
        async with self.get_lock(uid):
            async with in_transaction():
                listing = await MarketListing.filter(pk=listing_id, status="ACTIVE").select_for_update().first()
                if not listing or (listing.expires_at and listing.expires_at <= now):
                    return "❌ This listing is no longer available.", None
                buyer_ref, _ = await Player.get_or_create(discord_id=uid)
                if listing.seller_id == buyer_ref.pk:
                    return "❌ You can't buy your own listing.", None

                # lock both players in id order so two opposite buys can't deadlock
                locked = {
                    p.pk: p
                    for p in await Player.filter(pk__in=[buyer_ref.pk, listing.seller_id])
                    .order_by("id")
                    .select_for_update()
                }
                buyer, seller = locked[buyer_ref.pk], locked[listing.seller_id]
                if buyer.pack_balance < listing.price:
                    return (
                        f"❌ Not enough currency. Price: **{listing.price:,}**, "
                        f"your balance: **{buyer.pack_balance:,}**.",
                        None,
                    )

                fee = listing.price * FEE_PERCENT // 100
                payout = listing.price - fee
                if seller.pack_balance + payout > MAX_BALANCE:
                    return "❌ The seller's balance is too high to receive this payment.", None

                card = await BallInstance.filter(pk=listing.ball_instance_id).select_for_update().first()
                if not card or card.player_id != seller.pk:
                    return "❌ This listing is invalid (the seller no longer owns the card).", None

                buyer.pack_balance -= listing.price
                seller.pack_balance += payout
                await buyer.save(update_fields=["pack_balance"])
                await seller.save(update_fields=["pack_balance"])

                await strip_from_lineups(seller.pk, card.pk)
                card.player = buyer
                card.trade_player = seller
                card.tradeable = True
                card.favorite = False  # favorites are per-owner; don't carry over
                await card.save(update_fields=["player_id", "trade_player_id", "tradeable", "favorite"])

                listing.status = "SOLD"
                listing.buyer = buyer
                listing.sold_at = now
                listing.fee = fee
                listing.card_unlocked = True
                await listing.save(
                    update_fields=["status", "buyer_id", "sold_at", "fee", "card_unlocked"]
                )

                desc = card.description(short=True, include_emoji=True, bot=self.bot)
                sale = {
                    "listing_id": listing.pk,
                    "card_id": card.pk,
                    "desc": desc,
                    "price": listing.price,
                    "fee": fee,
                    "payout": payout,
                    "seller_did": seller.discord_id,
                    "buyer_did": buyer.discord_id,
                    "seller_balance": seller.pack_balance,
                    "dm_enabled": seller.market_dm_enabled,
                }
                text = f"🎉 Bought **{desc}** from <@{seller.discord_id}> for **{listing.price:,}** currency."
                return text, sale

    async def execute_remove(self, uid: int, listing_id: int) -> str:
        async with self.get_lock(uid):
            async with in_transaction():
                player = await Player.get_or_none(discord_id=uid)
                listing = (
                    await MarketListing.filter(pk=listing_id, status="ACTIVE", seller=player)
                    .select_for_update()
                    .first()
                    if player
                    else None
                )
                if not listing:
                    return "❌ That listing is no longer active."
                listing.status = "REMOVED"
                listing.removed_at = datetime.now(timezone.utc)
                await listing.save(update_fields=["status", "removed_at"])
        return f"🗑️ Removed. The card is tradable again in {int(REMOVAL_COOLDOWN.total_seconds())}s."

    # ---------- commands ----------
    @app_commands.command(name="add", description="List one footballer on the transfer market")
    @app_commands.describe(footballer="The card from your inventory", price="Asking price in currency")
    async def add(
        self,
        interaction: discord.Interaction["BallsDexBot"],
        footballer: app_commands.Transform[BallInstance, BallInstanceTransformer],
        price: app_commands.Range[int, MIN_PRICE, MAX_PRICE],
    ):
        if not footballer:
            return
        # use the FK id directly so we never depend on `player` being prefetched
        owner = await Player.get_or_none(pk=footballer.player_id)
        if not owner or owner.discord_id != interaction.user.id:
            await interaction.response.send_message("❌ That card isn't yours.", ephemeral=True)
            return
        if not footballer.is_tradeable:
            await interaction.response.send_message("❌ This card is untradable or locked.", ephemeral=True)
            return

        desc = footballer.description(short=True, include_emoji=True, bot=self.bot)
        embed = discord.Embed(
            title="Confirm listing",
            description=(
                f"List **{desc}** for **{price:,} currency**?\n"
                f"⏳ Expires in {int(LISTING_DURATION.total_seconds() // 3600)}h. "
                f"The card is untradable while listed.{FEE_LINE}"
            ),
            color=discord.Color.gold(),
        )
        if not await self.confirm(interaction, embed):
            return
        try:
            n, skipped = await self.create_listings(
                interaction.user.id, [footballer.pk], price, skip_favorites=False
            )
        except Exception:
            log.exception("Market add failed")
            await interaction.followup.send(
                "❌ Something went wrong while listing. Please try again.", ephemeral=True
            )
            return
        if n:
            text = f"✅ Listed **{desc}** for **{price:,}**."
        elif skipped:
            text = "❌ That card is in one of your Starting XI teams. Take it out of the XI first."
        else:
            text = "❌ That card can't be listed right now."
        await interaction.followup.send(text, ephemeral=True)

    @app_commands.command(name="bulklist", description="List several copies of a footballer at one price each")
    @app_commands.describe(
        footballer="Which footballer",
        count="How many copies to list",
        price="Price per card",
        special="Only list this special (default: normal cards only)",
    )
    async def bulklist(
        self,
        interaction: discord.Interaction["BallsDexBot"],
        footballer: app_commands.Transform[Ball, BallTransformer],
        count: app_commands.Range[int, 1, BULK_MAX],
        price: app_commands.Range[int, MIN_PRICE, MAX_PRICE],
        special: Optional[app_commands.Transform[Special, SpecialTransformer]] = None,
    ):
        label = f"{footballer.country}{f' ({special.name})' if special else ''}"
        player = await Player.get_or_none(discord_id=interaction.user.id)
        cards: list[BallInstance] = []
        if player:
            qs = BallInstance.filter(
                player=player,
                ball=footballer,
                tradeable=True,
                deleted=False,
                favorite=False,
            )
            qs = qs.filter(special=special) if special else qs.filter(special_id__isnull=True)
            candidates = [c for c in await qs.order_by("catch_date").limit(200) if c.is_tradeable]
            # drop Starting XI cards *before* slicing so free copies aren't skipped
            blocked = await cards_in_lineup(player.pk, [c.pk for c in candidates])
            cards = [c for c in candidates if c.pk not in blocked][:count]
            in_xi_only = not cards and bool(blocked)
        else:
            in_xi_only = False

        if not cards:
            if in_xi_only:
                msg = f"❌ Your available **{label}** cards are in your Starting XI teams. Take them out first."
            else:
                msg = (
                    f"❌ You have no listable **{footballer.country}** cards"
                    f"{f' ({special.name})' if special else ' (normal, non-favorite)'}."
                )
            await interaction.response.send_message(msg, ephemeral=True)
            return

        n = len(cards)
        embed = discord.Embed(
            title="Confirm bulk listing",
            description=(
                f"List **{n}× {label}** "
                f"at **{price:,}** each (total **{n * price:,}**)?"
                f"{'' if n == count else f' *(you only have {n} available)*'}\n"
                f"⏳ Expires in {int(LISTING_DURATION.total_seconds() // 3600)}h. "
                f"Favorites are never included.{FEE_LINE}"
            ),
            color=discord.Color.gold(),
        )
        if not await self.confirm(interaction, embed):
            return
        try:
            listed, skipped = await self.create_listings(
                interaction.user.id, [c.pk for c in cards], price, skip_favorites=True
            )
        except Exception:
            log.exception("Market bulklist failed")
            await interaction.followup.send(
                "❌ Something went wrong while listing. Please try again.", ephemeral=True
            )
            return
        if listed:
            text = f"✅ Listed **{listed}× {footballer.country}** at **{price:,}** each."
            if skipped:
                text += f"\n⚠️ {skipped} skipped: in your Starting XI teams."
        elif skipped:
            text = "❌ Those cards are in your Starting XI teams. Take them out of the XI first."
        else:
            text = "❌ None of those cards could be listed."
        await interaction.followup.send(text, ephemeral=True)

    @app_commands.command(name="dm", description="Turn DMs on or off for when one of your listed cards sells")
    @app_commands.describe(setting="Enabled = DM me when my card is bought")
    @app_commands.choices(
        setting=[
            app_commands.Choice(name="Enabled", value="enabled"),
            app_commands.Choice(name="Disabled", value="disabled"),
        ]
    )
    async def dm_setting(self, interaction: discord.Interaction["BallsDexBot"], setting: str):
        enabled = setting == "enabled"
        try:
            player, _ = await Player.get_or_create(discord_id=interaction.user.id)
            player.market_dm_enabled = enabled
            await player.save(update_fields=["market_dm_enabled"])
        except Exception:
            log.exception("Couldn't save market DM setting")
            await interaction.response.send_message(
                "❌ Couldn't save your setting. Please try again.", ephemeral=True
            )
            return
        if enabled:
            text = (
                "🔔 Sale DMs are **enabled**. I'll message you when one of your listed cards is bought.\n"
                "Make sure your DMs are open to server members, or I can't reach you."
            )
        else:
            text = "🔕 Sale DMs are **disabled**. You won't be messaged when your cards sell."
        await interaction.response.send_message(text, ephemeral=True)

    async def open_market(self, interaction, mode, sort, per_page, name, seller_id):
        if sort == "most_items" and mode != "sellers":
            sort = "newest"
        view = MarketView(self, interaction, mode, sort, per_page, name, seller_id)
        await interaction.response.defer(ephemeral=True)
        await view.load()
        await interaction.followup.send(embed=view.render(), view=view, ephemeral=True)

    @app_commands.command(name="list", description="Browse the transfer market")
    @app_commands.describe(
        view="What to browse",
        sort="How to sort",
        per_page="Items per page",
        name="Search by footballer name (or special name in Specials)",
        seller="Only show this seller's cards",
    )
    @app_commands.choices(
        view=[
            app_commands.Choice(name="Footballers", value="footballers"),
            app_commands.Choice(name="Sellers", value="sellers"),
            app_commands.Choice(name="Specials", value="special"),
        ],
        sort=[app_commands.Choice(name=label, value=key) for key, label in SORT_LABELS.items()],
        per_page=[app_commands.Choice(name=str(n), value=n) for n in (5, 10, 15)],
    )
    async def list_market(
        self,
        interaction: discord.Interaction["BallsDexBot"],
        view: str = "footballers",
        sort: str = "newest",
        per_page: int = 10,
        name: Optional[str] = None,
        seller: Optional[discord.User] = None,
    ):
        # Picking a specific seller only makes sense on a listings view, so
        # "Sellers" + a seller filter shows that seller's footballers instead of ignoring the filter.
        if seller and view == "sellers":
            view = "footballers"
            if sort == "most_items":
                sort = "newest"
        await self.open_market(interaction, view, sort, per_page, name, seller.id if seller else None)

    @app_commands.command(name="history", description="Price history and market stats for a footballer")
    @app_commands.describe(
        footballer="Which footballer",
        special="Which special (default: normal cards only)",
    )
    async def history(
        self,
        interaction: discord.Interaction["BallsDexBot"],
        footballer: app_commands.Transform[Ball, BallTransformer],
        special: Optional[app_commands.Transform[Special, SpecialTransformer]] = None,
    ):
        await interaction.response.defer(ephemeral=True)

        def scope(qs):
            qs = qs.filter(ball_instance__ball_id=footballer.pk)
            if special:
                return qs.filter(ball_instance__special_id=special.pk)
            return qs.filter(ball_instance__special_id__isnull=True)

        now = datetime.now(timezone.utc)
        label = f"{footballer.country}{f' ({special.name})' if special else ''}"

        try:
            sold_qs = scope(MarketListing.filter(status="SOLD"))
            total_sold = await sold_qs.count()
            sales = await sold_qs.order_by("-sold_at").limit(HISTORY_WINDOW).values_list(
                "price", "sold_at", "seller__discord_id", "buyer__discord_id"
            )
            asks = await scope(self.active()).limit(5000).values_list("price", flat=True)
        except Exception:
            log.exception("Market history failed")
            await interaction.followup.send("❌ Couldn't load the price history. Try again.", ephemeral=True)
            return

        prices = [r[0] for r in sales]  # newest first
        embed = discord.Embed(title=f"📊 Price history · {label}", color=discord.Color.gold())

        # ---- last sold ----
        if sales:
            price, sold_at, seller_did, buyer_did = sales[0]
            who = ""
            if seller_did and buyer_did:
                who = f"\n<@{seller_did}> → <@{buyer_did}>"
            when = discord.utils.format_dt(sold_at, "R") if sold_at else "unknown"
            embed.add_field(name="🏷️ Last sold", value=f"**{price:,}** 💰 {when}{who}", inline=False)

            emoji, headline, detail, pct = price_trend(prices)
            if pct >= TREND_EPS:
                embed.color = discord.Color.green()
            elif pct <= -TREND_EPS:
                embed.color = discord.Color.red()
            extra = ""
            if len(prices) >= 2 and prices[1]:
                step = (prices[0] - prices[1]) / prices[1] * 100
                extra = f"\nLast sale vs the one before: **{step:+.1f}%**"
            embed.add_field(name=f"{emoji} Trend", value=f"**{headline}**\n{detail}{extra}", inline=False)
        else:
            embed.add_field(name="🏷️ Last sold", value="*No sales yet.*", inline=False)

        # ---- on the market now ----
        if asks:
            line = (
                f"**{len(asks)}** listed\n"
                f"Cheapest **{min(asks):,}** · Avg ask **{sum(asks) / len(asks):,.0f}** · "
                f"Highest **{max(asks):,}**"
            )
            if prices:
                ref = sum(prices[:5]) / len(prices[:5])
                if ref:
                    gap = (min(asks) - ref) / ref * 100
                    line += f"\nCheapest ask is **{gap:+.1f}%** vs recent sale average ({ref:,.0f})"
        else:
            line = "**0** listed. Nothing for sale right now."
        embed.add_field(name="🛒 On the market now", value=line, inline=False)

        # ---- sales stats ----
        if sales:
            def count_since(delta: timedelta) -> int:
                cutoff = now - delta
                return sum(1 for r in sales if r[1] and r[1] >= cutoff)

            note = f" (latest {len(prices)})" if total_sold > len(prices) else ""
            stats = (
                f"Total sold: **{total_sold:,}**\n"
                f"Average **{sum(prices) / len(prices):,.0f}** · Median **{statistics.median(prices):,.0f}**\n"
                f"Lowest **{min(prices):,}** · Highest **{max(prices):,}**{note}"
            )
            embed.add_field(name="📦 Sales stats", value=stats, inline=True)
            embed.add_field(
                name="⏱️ Activity",
                value=(
                    f"24h: **{count_since(timedelta(hours=24))}** sold\n"
                    f"7d: **{count_since(timedelta(days=7))}** sold\n"
                    f"30d: **{count_since(timedelta(days=30))}** sold"
                ),
                inline=True,
            )

            chart = prices[:20][::-1]  # oldest -> newest
            embed.add_field(
                name=f"📈 Price chart (last {len(chart)} sales, old → new)",
                value=f"`{sparkline(chart)}`\n{min(chart):,} → {max(chart):,}",
                inline=False,
            )

            recent_lines = [
                f"**{p:,}** · {discord.utils.format_dt(t, 'R') if t else '?'}"
                for p, t, _, _ in sales[:5]
            ]
            embed.add_field(name="🧾 Recent sales", value="\n".join(recent_lines), inline=False)

        embed.set_footer(
            text="Specials are tracked separately from normal cards."
            if not special
            else "Showing this special only."
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="mine", description="Manage your active listings")
    async def mine(self, interaction: discord.Interaction["BallsDexBot"]):
        await self.open_market(interaction, "mine", "newest", 10, None, None)


async def setup(bot: "BallsDexBot"):
    await bot.add_cog(TransferMarket(bot))