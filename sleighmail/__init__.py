from .sleighmail import SleighMail

async def setup(bot):
    await bot.add_cog(SleighMail(bot))
