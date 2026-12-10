from .holidayhunt import HolidayHunt

async def setup(bot):
    await bot.add_cog(HolidayHunt(bot))
