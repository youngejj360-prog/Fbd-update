from typing import TYPE_CHECKING

from ballsdex.packages.legacy.cog import Legacy

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot


async def setup(bot: "BallsDexBot"):
    await bot.add_cog(Legacy(bot))