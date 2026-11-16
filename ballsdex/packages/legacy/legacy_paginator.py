"""
Place at: ballsdex/packages/legacy/legacy_paginator.py
"""

from __future__ import annotations

from typing import TYPE_CHECKING, List

import discord

from ballsdex.core.models import LegacyBallInstance
from ballsdex.core.utils import menus
from ballsdex.core.utils.paginator import Pages
from ballsdex.settings import settings

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot


class LegacyCountryballsSource(menus.ListPageSource):
    def __init__(self, entries: List[LegacyBallInstance]):
        super().__init__(entries, per_page=25)

    async def format_page(self, menu: LegacyCountryballsSelector, balls: List[LegacyBallInstance]):
        menu.set_options(balls)
        return True  # signal to edit the page


class LegacyCountryballsSelector(Pages):
    def __init__(
        self, interaction: discord.Interaction["BallsDexBot"], balls: List[LegacyBallInstance]
    ):
        self.bot = interaction.client
        source = LegacyCountryballsSource(balls)
        super().__init__(source, interaction=interaction)
        self.add_item(self.select_ball_menu)

    def set_options(self, balls: List[LegacyBallInstance]):
        options: List[discord.SelectOption] = []
        for ball in balls:
            emoji = self.bot.get_emoji(int(ball.countryball.emoji_id))
            favorite = f"{settings.favorited_collectible_emoji} " if ball.favorite else ""
            special = ball.special_emoji(self.bot, True)
            options.append(
                discord.SelectOption(
                    label=f"{favorite}{special}#{ball.original_id:0X} {ball.countryball.country}",
                    description=(
                        f"ATK: {ball.attack}({ball.attack_bonus:+d}%) "
                        f"• HP: {ball.health}({ball.health_bonus:+d}%) • "
                        f"{ball.catch_date.strftime('%Y/%m/%d | %H:%M')}"
                    ),
                    emoji=emoji,
                    value=f"{ball.pk}",
                )
            )
        self.select_ball_menu.options = options

    @discord.ui.select()
    async def select_ball_menu(
        self, interaction: discord.Interaction["BallsDexBot"], item: discord.ui.Select
    ):
        await interaction.response.defer(thinking=True)
        ball_instance = await LegacyBallInstance.get(
            id=int(interaction.data.get("values")[0])  # type: ignore
        ).prefetch_related("legacy_ball__regime", "legacy_ball__economy", "special")
        await self.ball_selected(interaction, ball_instance)

    async def ball_selected(
        self, interaction: discord.Interaction["BallsDexBot"], ball_instance: LegacyBallInstance
    ):
        raise NotImplementedError()


class LegacyCountryballsViewer(LegacyCountryballsSelector):
    async def ball_selected(
        self, interaction: discord.Interaction["BallsDexBot"], ball_instance: LegacyBallInstance
    ):
        content, file, view = await ball_instance.prepare_for_message(interaction)
        await interaction.followup.send(content=content, file=file, view=view)
        file.close()