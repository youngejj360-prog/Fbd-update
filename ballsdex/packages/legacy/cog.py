"""
Place at: ballsdex/packages/legacy/cog.py
(setup() lives in __init__.py per your convention, not here)
"""

import logging
from collections import Counter
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands
from tortoise.exceptions import DoesNotExist
from tortoise.expressions import Q

from ballsdex.core.models import LegacyBallInstance, Player
from ballsdex.core.utils.sorting import SortingChoices
from ballsdex.core.utils.transformers import RegimeTransform, SpecialEnabledTransform
from ballsdex.core.utils.utils import inventory_privacy, is_staff
from ballsdex.packages.legacy.legacy_paginator import LegacyCountryballsViewer
from ballsdex.settings import settings

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot

log = logging.getLogger("ballsdex.packages.legacy")


class Legacy(commands.GroupCog, group_name="legacy"):
    """
    View your Season 1 (archived) collection.
    """

    def __init__(self, bot: "BallsDexBot"):
        self.bot = bot

    @app_commands.command()
    async def list(
        self,
        interaction: discord.Interaction["BallsDexBot"],
        user: discord.User | None = None,
        sort: SortingChoices | None = None,
        reverse: bool = False,
        special: SpecialEnabledTransform | None = None,
        regime: RegimeTransform | None = None,
    ):
        """
        List your Season 1 countryballs with optional filters and sorting.

        Parameters
        ----------
        user: discord.User
            The user whose Season 1 collection you want to view, if not yours.
        sort: SortingChoices
            Choose how countryballs are sorted. Can be used to show duplicates.
        reverse: bool
            Reverse the output of the list.
        special: Special
            Filter the list by a specific special event.
        regime: Regime
            Filter the list by a specific regime.
        """
        user_obj = user or interaction.user
        await interaction.response.defer(thinking=True)

        # Fetch player
        try:
            player = await Player.get(discord_id=user_obj.id)
        except DoesNotExist:
            msg = (
                f"You don't have any Season 1 {settings.plural_collectible_name} yet."
                if user_obj == interaction.user
                else f"{user_obj.name} doesn't have any Season 1 {settings.plural_collectible_name} yet."
            )
            await interaction.followup.send(msg)
            return

        # Privacy checks — identical to the live /list
        interaction_player, _ = await Player.get_or_create(discord_id=interaction.user.id)

        if user is not None and user_obj.id != interaction.user.id:
            is_blocked = await player.is_blocked(interaction_player)

            if is_blocked and not is_staff(interaction):
                await interaction.followup.send(
                    "You cannot view this user's countryballs.", ephemeral=True
                )
                return

            allowed = await inventory_privacy(self.bot, interaction, player, user_obj)

            if not allowed:
                await interaction.followup.send(
                    "This user's inventory is private.", ephemeral=True
                )
                return

        # SQL Filter ONLY!
        query = player.legacy_balls.all()
        if special:
            query = query.filter(special=special)
        if regime:
            query = query.filter(legacy_ball__regime=regime)

        MAX_PAGES = 200
        ITEMS_PER_PAGE = 25
        MAX_ITEMS = MAX_PAGES * ITEMS_PER_PAGE

        total = await query.count()

        if not total:
            special_txt = special if special else ""
            regime_txt = regime if regime else ""

            if special_txt and regime_txt:
                combined = f"{special_txt} {regime_txt}"
            elif special_txt:
                combined = special_txt
            elif regime_txt:
                combined = regime_txt
            else:
                combined = ""

            if user_obj == interaction.user:
                await interaction.followup.send(
                    f"You don't have any {combined} Season 1 {settings.plural_collectible_name} yet.",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    f"{user_obj.name} doesn't have any {combined} Season 1 "
                    f"{settings.plural_collectible_name} yet."
                )
            return

        # Sortings — identical logic to the live /list
        countryballs_list = None

        if sort:
            if sort == SortingChoices.duplicates:
                all_balls = list(
                    await query.prefetch_related("legacy_ball__regime", "legacy_ball__economy", "special").limit(MAX_ITEMS)
                )

                # most-duplicated footballers first, each footballer's copies kept together
                count_map = Counter(bi.legacy_ball_id for bi in all_balls)
                countryballs_list = sorted(
                    all_balls,
                    key=lambda bi: (-count_map[bi.legacy_ball_id], bi.legacy_ball_id),
                    reverse=reverse,
                )
            else:
                order_field = sort.value
                descending = order_field.startswith("-")
                field_name = order_field.lstrip("-")

                if reverse:
                    order_field = field_name if descending else f"-{field_name}"

                # SortingChoices values are written against the live
                # BallInstance model, whose catalog FK is named `ball`.
                # LegacyBallInstance's equivalent FK is `legacy_ball` —
                # remap the prefix so e.g. "ball__rarity" becomes
                # "legacy_ball__rarity" instead of hitting a field that
                # doesn't exist on this model.
                order_field = order_field.replace("ball__", "legacy_ball__", 1)

                query = query.order_by(order_field, "legacy_ball__country")
                countryballs_list = list(
                    await query.prefetch_related("legacy_ball__regime", "legacy_ball__economy", "special").limit(MAX_ITEMS)
                )
        else:
            query = query.order_by("-favorite", "id")
            countryballs_list = list(
                await query.prefetch_related("legacy_ball__regime", "legacy_ball__economy", "special").limit(MAX_ITEMS)
            )

        info_content = (
            f"Showing first **{MAX_ITEMS} of {total} {settings.plural_collectible_name}.**\n\n"
            "*Use more specific filters to find what you're looking for.*"
            if total > MAX_ITEMS
            else None
        )

        paginator = LegacyCountryballsViewer(interaction, countryballs_list)
        content = (
            (info_content or f"Your Season 1 {settings.plural_collectible_name}")
            if user_obj == interaction.user
            else f"Viewing {user_obj.name}'s Season 1 {settings.plural_collectible_name}"
            + (f" - {info_content}" if info_content else "")
        )
        await paginator.start(content=content)

    @app_commands.command()
    @app_commands.checks.cooldown(1, 5, key=lambda i: i.user.id)
    async def info(
        self,
        interaction: discord.Interaction["BallsDexBot"],
        countryball: str,
        special: SpecialEnabledTransform | None = None,
    ):
        """
        Display info from one of your Season 1 countryballs.

        Parameters
        ----------
        countryball: str
            The Season 1 countryball you want to inspect
        special: Special
            Filter the results of autocompletion to a special event. Ignored afterwards.
        """
        value = countryball.strip()
        try:
            # autocomplete sends the decimal id; a typed "#4F2" (as shown in /legacy list) is hex
            original_id = int(value[1:], 16) if value.startswith("#") else int(value)
        except ValueError:
            await interaction.response.send_message(
                f"Pick a Season 1 {settings.collectible_name} from the suggestions, "
                "or type its ID like `#4F2`.",
                ephemeral=True,
            )
            return

        # only the owner can inspect, same as the live /info
        card = await LegacyBallInstance.get_or_none(
            original_id=original_id, player__discord_id=interaction.user.id
        )
        if card is None:
            await interaction.response.send_message(
                f"That Season 1 {settings.collectible_name} wasn't found in your collection.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        content, file, view = await card.prepare_for_message(interaction)
        await interaction.followup.send(content=content, file=file, view=view)
        file.close()

    # NOTE: no `-> list[...]` return annotation here on purpose. Inside this class the name
    # `list` is the /legacy list command, so the annotation would crash at import time.
    @info.autocomplete("countryball")
    async def info_autocomplete(self, interaction: discord.Interaction["BallsDexBot"], current: str):
        query = LegacyBallInstance.filter(player__discord_id=interaction.user.id)

        special = getattr(interaction.namespace, "special", None)
        if special and str(special).isdigit():
            query = query.filter(special_id=int(special))

        current = current.strip().lstrip("#")
        if current:
            condition = Q(legacy_ball__country__icontains=current)
            try:
                condition |= Q(original_id=int(current, 16))
            except ValueError:
                pass
            query = query.filter(condition)

        cards = await (
            query.order_by("-favorite", "legacy_ball__country", "original_id")
            .prefetch_related("legacy_ball", "special")
            .limit(25)
        )
        return [
            app_commands.Choice(name=card.description(bot=interaction.client)[:100], value=str(card.original_id))
            for card in cards
        ]