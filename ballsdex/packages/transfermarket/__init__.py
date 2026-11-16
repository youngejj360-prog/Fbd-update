from typing import TYPE_CHECKING
from ballsdex.packages.transfermarket.cog import TransferMarket

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot


async def setup(bot: "BallsDexBot"):
    await bot.add_cog(TransferMarket(bot))
