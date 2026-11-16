from __future__ import annotations

from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from ballsdex.settings import settings

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot

BALLS = settings.players_group_cog_name

# Commands hidden from the /guide lookup (staff-only).
HIDDEN_ROOTS = {
    "admin",
    getattr(settings, "admin_group_cog_name", "admin"),
    "broadcast",
    "list_broadcast_channels",
}

# Topic pages. Edit the text here; no other code needs to change.
CATEGORIES: dict[str, tuple[str, str]] = {
    "start": (
        "Getting started",
        "Footballers drop in spawn channels. Catch them to build your collection.\n\n"
        "**First steps**\n"
        "1. Catch footballers when they spawn\n"
        f"2. `/{BALLS} list` to see what you own\n"
        "3. `/picks daily` and `/picks weekly` for free footballers\n"
        "4. `/packs shop` to spend coins on packs\n"
        "5. Build a team with `/xi begin`, then `/match start` to challenge someone\n\n"
        "Look up any command with `/guide command:<name>`.",
    ),
    "collection": (
        "Your collection",
        f"`/{BALLS} list` - everything you own\n"
        f"`/{BALLS} info` - details of one footballer\n"
        f"`/{BALLS} last` - your latest catch\n"
        f"`/{BALLS} favorite` - mark favourites\n"
        f"`/{BALLS} completion` - collection progress\n"
        f"`/{BALLS} compare` - compare collections\n"
        f"`/{BALLS} count` - count your footballers\n"
        f"`/{BALLS} rarity` - rarity list\n"
        "`/legacy list` - footballers from archived seasons",
    ),
    "packs": (
        "Packs and coins",
        "`/packs shop` - browse available packs\n"
        "`/packs buy` - buy packs\n"
        "`/packs list` - your untradable packs\n"
        "`/packs open` - open packs from your inventory\n"
        "`/coins wallet` - check your balance\n"
        "`/coins give` - send coins to someone\n"
        "`/coins leaderboard` - top 10 richest users",
    ),
    "picks": (
        "Picks",
        "`/picks daily` - pick your daily footballer\n"
        "`/picks weekly` - pick your weekly footballer\n"
        "`/picks wallet` - check your pick balance\n"
        "`/picks pick` - open a pick from your wallet\n"
        "`/picks gamble` - gamble picks for a chance to win more",
    ),
    "match": (
        "Starting XI and matches",
        "1. `/xi begin` - start building a team\n"
        "2. `/xi add` and `/xi edit` - fill or replace slots\n"
        "3. `/xi tactic` - choose a tactic\n"
        "4. `/xi save` - save it as a named team\n"
        "5. `/xi active` - set it as your match team\n"
        "6. `/match start` - challenge another player\n\n"
        "Also: `/xi view`, `/xi list`, `/xi delete`, `/xi cancel`.",
    ),
    "market": (
        "Transfer market",
        "`/transfermarket add` - list one footballer\n"
        "`/transfermarket bulklist` - list several copies at one price each\n"
        "`/transfermarket list` - browse the market\n"
        "`/transfermarket mine` - manage your listings\n"
        "`/transfermarket history` - price history and stats\n"
        "`/transfermarket dm` - DM me when a listing sells",
    ),
    "trade": (
        "Trading and betting",
        "`/trade begin` - start a trade with someone\n"
        "`/trade add`, `/trade bulk add`, `/trade remove` - edit your offer\n"
        "`/trade view`, `/trade cancel` - check or cancel it\n\n"
        "Betting works the same way: `/bet begin`, `/bet add`, `/bet view`, `/bet cancel`.",
    ),
    "social": (
        "Friends and profile",
        "`/player friend add|remove|list`\n"
        "`/player block add|remove|list`\n"
        "`/player policy` - privacy and trade settings\n"
        "`/player info` - your profile info\n"
        "`/player delete` - permanently delete your data",
    ),
}


def category_embed(key: str) -> discord.Embed:
    title, text = CATEGORIES[key]
    embed = discord.Embed(title=f"Guide: {title}", description=text, colour=discord.Colour.blurple())
    embed.set_footer(text="Use /guide command:<name> to look up any command")
    return embed


def command_embed(cmd: app_commands.Command) -> discord.Embed:
    args = " ".join(f"<{p.display_name}>" if p.required else f"[{p.display_name}]" for p in cmd.parameters)
    embed = discord.Embed(
        title=f"/{cmd.qualified_name}",
        description=cmd.description or "No description.",
        colour=discord.Colour.blurple(),
    )
    embed.add_field(name="Usage", value=f"`/{cmd.qualified_name} {args}`".replace(" `", "`"), inline=False)
    lines = [f"`{p.display_name}` - {p.description}" for p in cmd.parameters if p.description and p.description != "…"]
    if lines:
        embed.add_field(name="Options", value="\n".join(lines)[:1024], inline=False)
    embed.set_footer(text="<required>  [optional]")
    return embed


class TopicSelect(discord.ui.Select):
    def __init__(self, current: str):
        options = [
            discord.SelectOption(label=title, value=key, default=(key == current))
            for key, (title, _) in CATEGORIES.items()
        ]
        super().__init__(placeholder="Choose a topic", options=options)

    async def callback(self, interaction: discord.Interaction):
        key = self.values[0]
        for option in self.options:
            option.default = option.value == key
        await interaction.response.edit_message(embed=category_embed(key), view=self.view)


class GuideView(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.interaction: Optional[discord.Interaction] = None
        self.add_item(TopicSelect("start"))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "This guide belongs to someone else. Run `/guide` to open your own.", ephemeral=True
            )
            return False
        return True

    async def on_timeout(self):
        if self.interaction:
            try:
                await self.interaction.edit_original_response(view=None)
            except discord.HTTPException:
                pass


class Guide(commands.Cog):
    def __init__(self, bot: "BallsDexBot"):
        self.bot = bot

    def _lookup(self) -> dict[str, app_commands.Command]:
        """Live list of public commands, read from the bot's command tree."""
        result: dict[str, app_commands.Command] = {}
        for cmd in self.bot.tree.walk_commands():
            if not isinstance(cmd, app_commands.Command):
                continue
            parts = cmd.qualified_name.split()
            if parts[0] in HIDDEN_ROOTS or "owners" in parts:
                continue
            result[cmd.qualified_name] = cmd
        return result

    @app_commands.command(name="guide", description="Learn how the bot works, or look up a specific command.")
    @app_commands.describe(
        command="Look up a specific command",
        ephemeral="Only show the guide to you (default: no)",
    )
    async def guide(
        self,
        interaction: discord.Interaction["BallsDexBot"],
        command: Optional[str] = None,
        ephemeral: bool = False,
    ):
        if command:
            lookup = self._lookup()
            key = command.lower().lstrip("/").strip()
            cmd = lookup.get(key)
            if cmd is None:
                matches = [name for name in lookup if key in name]
                if len(matches) == 1:
                    cmd = lookup[matches[0]]
            if cmd is None:
                await interaction.response.send_message(
                    f"No command matching `{command}`. Start typing in the command field to see suggestions.",
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(embed=command_embed(cmd), ephemeral=ephemeral)
            return

        view = GuideView(interaction.user.id)
        await interaction.response.send_message(embed=category_embed("start"), view=view, ephemeral=ephemeral)
        view.interaction = interaction

    @guide.autocomplete("command")
    async def guide_autocomplete(self, interaction: discord.Interaction, current: str):
        current = current.lower().lstrip("/").strip()
        matches = [
            name
            for name, cmd in self._lookup().items()
            if current in name or current in (cmd.description or "").lower()
        ]
        matches.sort(key=lambda n: (not n.startswith(current), n))
        return [app_commands.Choice(name=f"/{n}"[:100], value=n) for n in matches[:25]]