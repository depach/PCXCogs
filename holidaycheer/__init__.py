from .holidaycheer import HolidayCheer


async def setup(bot):
    await bot.add_cog(HolidayCheer(bot))
