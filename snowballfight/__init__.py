from .snowballfight import SnowballFight

async def setup(bot):
    await bot.add_cog(SnowballFight(bot))
