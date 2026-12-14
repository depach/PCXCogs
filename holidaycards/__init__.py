from .holidaycards import HolidayCards

async def setup(bot):
    await bot.add_cog(HolidayCards(bot))
