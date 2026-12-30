import logging
import random
import sys
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.app_commands.translator import (
    TranslationContext,
    TranslationContextLocation,
    Translator,
    locale_str,
)
from discord.ext import commands

from ballsdex import __version__ as ballsdex_version
from ballsdex.core.models import Ball, Player
from ballsdex.core.models import balls as countryballs
from ballsdex.core.utils.formatting import pagify
from ballsdex.core.utils.tortoise import row_count_estimate
from ballsdex.packages.boxes.cog import DAILY_COOLDOWN as PACKS_DAILY_COOLDOWN
from ballsdex.packages.boxes.cog import DAILY_MAX_USES as PACKS_DAILY_MAX_USES
from ballsdex.packages.boxes.cog import WEEKLY_COOLDOWN as PACKS_WEEKLY_COOLDOWN
from ballsdex.packages.picks.cog import (
    DAILY_COOLDOWN as PICKS_DAILY_COOLDOWN,
    WEEKLY_COOLDOWN as PICKS_WEEKLY_COOLDOWN,
    daily_usage_tracking,
    weekly_pick_last_used,
)
from ballsdex.settings import settings

from .license import LicenseInfo

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot

log = logging.getLogger("ballsdex.packages.info")

# CommandTree has no .translator attribute in discord.py 2.6; keep our own instance.
_translator = Translator()


def mention_app_command(app_command: app_commands.Command | app_commands.Group) -> str:
    if "mention" in app_command.extras:
        return app_command.extras["mention"]
    else:
        if isinstance(app_command, app_commands.ContextMenu):
            return f"`{app_command.name}`"
        else:
            return f"`/{app_command.name}`"


class Info(commands.Cog):
    """
    Simple info commands.
    """

    def __init__(self, bot: "BallsDexBot"):
        self.bot = bot

    async def _get_10_balls_emojis(self) -> list[discord.Emoji]:
        balls: list[Ball] = random.choices(
            [x for x in countryballs.values() if x.enabled], k=min(10, len(countryballs))
        )
        emotes: list[discord.Emoji] = []

        for ball in balls:
            if emoji := self.bot.get_emoji(ball.emoji_id):
                emotes.append(emoji)

        return emotes

    @app_commands.command()
    async def about(self, interaction: discord.Interaction["BallsDexBot"]):
        """
        Get information about this bot.
        """
        embed = discord.Embed(
            title=f"{settings.bot_name} Discord bot", color=discord.Colour.blurple()
        )

        try:
            balls = await self._get_10_balls_emojis()
        except Exception:
            log.error("Failed to fetch 10 balls emotes", exc_info=True)
            balls = []

        balls_count = len([x for x in countryballs.values() if x.enabled])
        players_count = await row_count_estimate("player")
        balls_instances_count = await row_count_estimate("ballinstance")

        if self.bot.startup_time is not None:
            uptime_duration = datetime.now() - self.bot.startup_time
            formatted_uptime = str(uptime_duration).split(".")[0]
        else:
            formatted_uptime = "N/A"

        assert self.bot.user
        assert self.bot.application
        try:
            assert self.bot.application.install_params
        except AssertionError:
            invite_link = discord.utils.oauth_url(
                self.bot.application.id,
                permissions=discord.Permissions(
                    manage_webhooks=True,
                    read_messages=True,
                    send_messages=True,
                    manage_messages=True,
                    embed_links=True,
                    attach_files=True,
                    use_external_emojis=True,
                    add_reactions=True,
                ),
                scopes=("bot", "applications.commands"),
            )
        else:
            invite_link = discord.utils.oauth_url(
                self.bot.application.id,
                permissions=self.bot.application.install_params.permissions,
                scopes=self.bot.application.install_params.scopes,
            )

        bot_info = await self.bot.application_info()
        if bot_info.team:
            owner = bot_info.team.name
        else:
            owner = bot_info.owner
        owner_credits = "by the team" if bot_info.team else "by"
        dex_credits = (
            f"This instance is owned {owner_credits} {owner}.\nAn instance of [Ballsdex]"
            f"({settings.github_link}) by El Laggron and maintained by the Ballsdex Team "
            f"and community of [contributors]({settings.github_link}/graphs/contributors)."
        )
        embed.description = (
            f"{' '.join(str(x) for x in balls)}\n"
            f"{settings.about_description}\n"
            f"*Running version **[{ballsdex_version}]({settings.github_link}/releases)***\n"
            f"The bot has been online for **{formatted_uptime}**.\n\n"
            f"**{balls_count:,}** {settings.plural_collectible_name} to collect\n"
            f"**{players_count:,}** players that caught "
            f"**{balls_instances_count:,}** {settings.plural_collectible_name}\n"
            f"**{len(self.bot.guilds):,}** servers playing\n\n"
            f"{dex_credits}\n\n"
            "Consider supporting El Laggron on "
            "[Patreon](https://patreon.com/retke) :heart:\n\n"
            f"[Discord server]({settings.discord_invite}) • [Invite me]({invite_link}) • "
            f"[Source code and issues]({settings.github_link})\n"
            f"[Terms of Service]({settings.terms_of_service}) • "
            f"[Privacy policy]({settings.privacy_policy})"
        )

        embed.set_thumbnail(url=self.bot.user.display_avatar.url)
        v = sys.version_info
        embed.set_footer(
            text=f"Python {v.major}.{v.minor}.{v.micro} • discord.py {discord.__version__}"
        )

        await interaction.response.send_message(embed=embed, view=LicenseInfo())

    @app_commands.command()
    async def help(self, interaction: discord.Interaction["BallsDexBot"]):
        """
        Show the list of commands from the bot.
        """
        assert self.bot.user

        # Collect (field name, page) pairs first, then pack them into embeds that respect
        # Discord's limits (25 fields / ~6000 chars per embed, 10 embeds per message) -
        # with this many commands a single embed would overflow.
        fields: list[tuple[str, str]] = []
        for cog in self.bot.cogs.values():
            if cog.qualified_name == "Admin":
                continue
            content = ""
            for app_command in cog.walk_app_commands():
                translated = (
                    await _translator.translate(
                        locale_str(app_command.description),
                        interaction.locale,
                        TranslationContext(TranslationContextLocation.other, None),
                    )
                ) or str(app_command.description)
                content += f"{mention_app_command(app_command)}: {translated}\n"
            if not content:
                continue
            pages = pagify(content, page_length=1024)
            for i, page in enumerate(pages):
                fields.append((cog.qualified_name if i == 0 else "​", page))

        embeds: list[discord.Embed] = []
        current = discord.Embed(
            title=f"{settings.bot_name} Discord bot - help menu",
            color=discord.Colour.blurple(),
        )
        current.set_thumbnail(url=self.bot.user.display_avatar.url)
        def embed_text_size(e: discord.Embed) -> int:
            # Mirrors what Discord counts toward the ~6000 char embed limit.
            total = len(e.title or "") + len(e.description or "")
            if e.footer:
                total += len(e.footer.text or "")
            if e.author:
                total += len(e.author.name or "")
            for f in e.fields:
                total += len(f.name) + len(f.value)
            return total

        for name, page in fields:
            # Check the size the embed WOULD have with this field included.
            if len(current.fields) >= 24 or (
                embed_text_size(current) + len(name) + len(page) > 4000
            ):
                embeds.append(current)
                current = discord.Embed(color=discord.Colour.blurple())
            current.add_field(name=name, value=page, inline=False)
        embeds.append(current)

        log.info(
            "[HELP] built %s embeds, sizes=%s, total fields=%s",
            len(embeds), [embed_text_size(e) for e in embeds], len(fields),
        )

        # Discord caps the TOTAL embed text of a single message at ~6000 chars
        # (summed across all embeds), so pack embeds into message batches.
        batches: list[list[discord.Embed]] = []
        batch: list[discord.Embed] = []
        batch_size = 0
        for e in embeds:
            size = embed_text_size(e)
            if batch and (len(batch) >= 10 or batch_size + size > 5900):
                batches.append(batch)
                batch, batch_size = [], 0
            batch.append(e)
            batch_size += size
        if batch:
            batches.append(batch)

        log.info(
            "[HELP] built %s embeds in %s messages, sizes=%s, total fields=%s",
            len(embeds), len(batches),
            [[embed_text_size(e) for e in b] for b in batches], len(fields),
        )

        for b in batches:
            for e in b[:-1]:
                e.set_footer(text="FootballDex help")
        batches[-1][-1].set_footer(text="FootballDex help")

        await interaction.response.send_message(embeds=batches[0])
        for extra in batches[1:]:
            await interaction.followup.send(embeds=extra)

    @app_commands.command(name="cooldown", description="Show all of your active cooldowns")
    @app_commands.checks.cooldown(1, 120, key=lambda i: i.user.id)
    async def cooldowns(self, interaction: discord.Interaction["BallsDexBot"]):
        now = datetime.now(timezone.utc)
        uid = interaction.user.id
        lines = []

        # Daily pick: 1 use per 24h window tracked in picks cog memory.
        daily_data = daily_usage_tracking.get(str(uid))
        if not daily_data or now - daily_data["first_use"] >= PICKS_DAILY_COOLDOWN:
            lines.append("• **Daily pick:** ✅ available")
        elif daily_data["count"] >= 1:
            ready = daily_data["first_use"] + PICKS_DAILY_COOLDOWN
            lines.append(f"• **Daily pick:** ⏳ ready {discord.utils.format_dt(ready, 'R')}")
        else:
            lines.append("• **Daily pick:** ✅ available")

        # Weekly pick: mirrored timestamp of the 7-day decorator.
        last_weekly_pick = weekly_pick_last_used.get(uid)
        if not last_weekly_pick or now - last_weekly_pick >= PICKS_WEEKLY_COOLDOWN:
            lines.append("• **Weekly pick:** ✅ available")
        else:
            ready = last_weekly_pick + PICKS_WEEKLY_COOLDOWN
            lines.append(f"• **Weekly pick:** ⏳ ready {discord.utils.format_dt(ready, 'R')}")

        player = await Player.get_or_none(discord_id=uid)

        # Daily packs: DAILY_MAX_USES uses per DAILY_COOLDOWN window on the Player row.
        if player and player.daily_window_start:
            window_end = player.daily_window_start + PACKS_DAILY_COOLDOWN
            if now - player.daily_window_start >= PACKS_DAILY_COOLDOWN:
                lines.append("• **Daily packs:** ✅ available")
            elif player.daily_claims_used >= PACKS_DAILY_MAX_USES:
                lines.append(
                    f"• **Daily packs:** ⏳ {PACKS_DAILY_MAX_USES - player.daily_claims_used} "
                    f"uses left — resets {discord.utils.format_dt(window_end, 'R')}"
                )
            else:
                left = PACKS_DAILY_MAX_USES - player.daily_claims_used
                lines.append(
                    f"• **Daily packs:** ✅ {left}/{PACKS_DAILY_MAX_USES} uses left "
                    f"(window resets {discord.utils.format_dt(window_end, 'R')})"
                )
        else:
            lines.append(f"• **Daily packs:** ✅ {PACKS_DAILY_MAX_USES}/{PACKS_DAILY_MAX_USES} uses left")

        # Weekly packs: one claim per WEEKLY_COOLDOWN.
        if player and player.last_weekly_claim:
            ready = player.last_weekly_claim + PACKS_WEEKLY_COOLDOWN
            if now - player.last_weekly_claim >= PACKS_WEEKLY_COOLDOWN:
                lines.append("• **Weekly packs:** ✅ available")
            else:
                lines.append(f"• **Weekly packs:** ⏳ ready {discord.utils.format_dt(ready, 'R')}")
        else:
            lines.append("• **Weekly packs:** ✅ available")

        # /players drop cooldown lives on the Balls cog.
        balls_cog = self.bot.get_cog("Balls")
        drop_ready = getattr(balls_cog, "drop_cooldowns", {}).get(uid) if balls_cog else None
        if drop_ready and drop_ready > now:
            mins = max(1, int((drop_ready - now).total_seconds() // 60))
            lines.append(f"• **Drop a footballer:** ⏳ ready in ~{mins} minute(s)")
        else:
            lines.append("• **Drop a footballer:** ✅ available")

        embed = discord.Embed(
            title="⏱️ Your cooldowns",
            description="\n".join(lines),
            color=discord.Colour.blurple(),
        )
        embed.set_footer(text="Cooldowns reset on their own — no need to do anything.")
        await interaction.response.send_message(embed=embed, ephemeral=True)
