import asyncio
import random
from pathlib import Path
import discord
from redbot.core import commands, Config

ASSETS = Path(__file__).parent / 'assets'
GIFTS = [('Common',10,60), ('Rare',25,25), ('Epic',50,12), ('Legendary',100,3)]

class Gift(discord.ui.View):
    def __init__(self, cog, guild):
        super().__init__(timeout=60)
        self.cog, self.guild = cog, guild
        self.claimed = False
        self.message = None

    @discord.ui.button(label='Unwrap Present', emoji='🎁', style=discord.ButtonStyle.green)
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.claimed or self.is_finished():
            await interaction.response.send_message('This gift is no longer available.', ephemeral=True)
            return
        self.claimed = True
        self.stop()
        button.disabled = True
        button.label = 'Present Claimed'
        rarity, points, _ = random.choices(GIFTS, weights=[g[2] for g in GIFTS])[0]
        await interaction.response.defer()
        async with self.cog.config.member(interaction.user).score() as score:
            score['points'] += points
            score['gifts'] += 1
        embed = discord.Embed(title=f'🎅 {rarity} present!', description=f'{interaction.user.mention} earned **{points} Christmas points!**', color=0x228B22)
        file = self.cog.art(embed, f'gift_{rarity.lower()}.png')
        await interaction.edit_original_response(embed=embed, view=self, attachments=[file] if file else [])

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(embed=discord.Embed(title='❄️ Too late!', description='Santa took the present back.'), view=self, attachments=[])
            except discord.HTTPException:
                pass
        self.cog.views.discard(self)

class HolidayHunt(commands.Cog):
    """Christmas gift hunt for The Gayborhood."""
    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=763920184651, force_registration=True)
        self.config.register_guild(channel=0, enabled=False, minimum=300, maximum=900)
        self.config.register_member(score={'points':0, 'gifts':0})
        self.tasks = {}
        self.views = set()
        self.restore = asyncio.create_task(self.resume())

    def cog_unload(self):
        self.restore.cancel()
        for task in self.tasks.values():
            task.cancel()
        for view in self.views:
            view.stop()

    async def resume(self):
        await self.bot.wait_until_ready()
        for guild in self.bot.guilds:
            if await self.config.guild(guild).enabled():
                self.launch(guild)

    def launch(self, guild):
        if guild.id not in self.tasks or self.tasks[guild.id].done():
            self.tasks[guild.id] = asyncio.create_task(self.loop(guild))

    @staticmethod
    def art(embed, name):
        path = ASSETS / name
        if path.is_file():
            embed.set_image(url=f'attachment://{name}')
            return discord.File(path, filename=name)
        return None

    async def drop(self, channel):
        self.views = {v for v in self.views if not v.is_finished()}
        view = Gift(self, channel.guild)
        embed = discord.Embed(title='🎁 Santa dropped a present!', description='Oh deer! Be the first to unwrap it!', color=0xB22222)
        embed.set_footer(text='Ho Ho Homo • The Gayborhood')
        file = self.art(embed, 'gift_drop.gif')
        kwargs = {'file':file} if file else {}
        view.message = await channel.send(embed=embed, view=view, **kwargs)
        self.views.add(view)

    async def loop(self, guild):
        while await self.config.guild(guild).enabled():
            settings = await self.config.guild(guild).all()
            await asyncio.sleep(random.randint(settings['minimum'], settings['maximum']))
            if not await self.config.guild(guild).enabled():
                return
            channel = guild.get_channel(settings['channel'])
            if channel:
                try:
                    await self.drop(channel)
                except discord.HTTPException:
                    pass

    @commands.group(name='holiday', invoke_without_command=True)
    @commands.guild_only()
    async def holiday(self, ctx):
        """Holiday gift hunt commands."""
        await ctx.send_help()

    @holiday.command(name='start')
    @commands.admin_or_permissions(administrator=True)
    async def start(self, ctx):
        await self.config.guild(ctx.guild).channel.set(ctx.channel.id)
        await self.config.guild(ctx.guild).enabled.set(True)
        old = self.tasks.pop(ctx.guild.id, None)
        if old:
            old.cancel()
        self.launch(ctx.guild)
        await ctx.send('🎅 Ho Ho Homo is officially underway!')

    @holiday.command(name='stop')
    @commands.admin_or_permissions(administrator=True)
    async def stop(self, ctx):
        await self.config.guild(ctx.guild).enabled.set(False)
        task = self.tasks.pop(ctx.guild.id, None)
        if task:
            task.cancel()
        await ctx.send('Automatic gift drops stopped. Existing gifts may still be claimed until expiry.')

    @holiday.command(name='drop')
    @commands.admin_or_permissions(administrator=True)
    async def manual_drop(self, ctx):
        await self.drop(ctx.channel)

    @holiday.command(name='interval')
    @commands.admin_or_permissions(administrator=True)
    async def interval(self, ctx, minimum: int, maximum: int):
        """Set minimum and maximum drop interval in seconds."""
        if not 60 <= minimum <= maximum <= 86400:
            await ctx.send('Use 60 <= minimum <= maximum <= 86400 seconds.')
            return
        async with self.config.guild(ctx.guild).all() as settings:
            settings['minimum'], settings['maximum'] = minimum, maximum
        await ctx.send('Interval updated for the next scheduling cycle.')

    @holiday.command(name='points')
    async def points(self, ctx):
        score = await self.config.member(ctx.author).score()
        await ctx.send(f"🎁 {ctx.author.mention}: **{score['points']} points**, {score['gifts']} presents.")

    @holiday.command(name='leaderboard')
    async def leaderboard(self, ctx):
        members = await self.config.all_members(ctx.guild)
        rows = sorted(members.items(), key=lambda row: (row[1]['score']['points'], row[1]['score']['gifts']), reverse=True)
        lines = [f'{i}. <@{uid}> — **{data["score"]["points"]} points**' for i,(uid,data) in enumerate(rows[:10],1) if data['score']['points'] > 0]
        embed = discord.Embed(title="🏆 Santa's Nice List", description='\n'.join(lines) or 'No gifts collected yet!', color=0xFFD700)
        file = self.art(embed, 'leaderboard.png')
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(), **({'file':file} if file else {}))
