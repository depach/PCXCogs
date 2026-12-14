import asyncio
import logging
import random
import time
from pathlib import Path

import discord
from redbot.core import commands, Config

log = logging.getLogger('red.holidaycards')
ASSETS = Path(__file__).parent / 'assets'
CARDS = {
    'uk': ("❄️ Season's Greetings from ukSpeedo!", "May your holidays be filled with wonderful company, unforgettable moments, and a little Christmas magic. Wherever you're celebrating this year, sending you plenty of warmth, happiness, and holiday cheer!"),
    'steve': ('🎄 Merry and Bright with Steve!', 'May the little joys of the season remind you of all the wonderful things life has to offer. Wishing our lovely Gaybors a Christmas filled with kindness, laughter, and love.'),
    'declan': ('🥂 A Christmas Toast from Declan!', "Here's to the friendships we've made, the memories we've shared, and the adventures still to come. Wishing everyone a beautiful Christmas and a fabulous new year!"),
    'lopa': ('☕ Warm Holiday Wishes from Lopa!', 'May your days be cozy, your hearts be full, and your holidays be sprinkled with happiness. Sending a little extra love to every Gaybor this Christmas season.'),
    'davey': ('🍪 Sweet Christmas Wishes from Davey!', 'Wishing you all the sweetest things this season has to offer: good food, great company, hearty laughter, and moments worth remembering. Have a wonderfully merry Christmas!'),
    'george': ('🎁 A Little Christmas Magic from George!', 'May this festive season bring unexpected joys, meaningful connections, and plenty of reasons to smile. Sending warm wishes to our wonderful little corner of the world!'),
    'michael': ('✨ Making Spirits Bright with Michael!', 'Take a moment to enjoy the simple pleasures of the season and celebrate the people who make life a little brighter. Wishing you peace, happiness, and a magical Christmas.'),
    'dom': ('🥂 Cheers to Christmas with Dom!', 'Raise a glass to another year of friendship, laughter, and unforgettable Gayborhood moments. May your holidays be merry, your spirits bright, and your new year absolutely fabulous!'),
    'geddy': ('🎄 Christmas Cheer from Geddy!', 'May the spirit of Christmas fill your homes with warmth and your hearts with love. Thank you for being part of this wonderful community we get to call home. Happy holidays, Gaybors!'),
}

class HolidayCards(commands.Cog):
    """Christmas Greetings from City Hall."""
    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=7284916033, force_registration=True)
        self.config.register_guild(enabled=False, channels=[], minimum=60, maximum=120, lifespan=600, next_drop=0, remaining=[], last='')
        self.lock = asyncio.Lock()
        self.task = None

    async def cog_load(self):
        self.task = asyncio.create_task(self.loop())

    def cog_unload(self):
        if self.task:
            self.task.cancel()

    async def schedule(self, guild):
        c = self.config.guild(guild)
        s = await c.all()
        await c.next_drop.set(time.time() + random.randint(s['minimum'], s['maximum']) * 60)

    async def send_card(self, channel, name, lifespan):
        title, body = CARDS[name]
        filename = name + '.jpeg'
        embed = discord.Embed(title=title, description=body, color=0xB22222)
        embed.set_image(url='attachment://' + filename)
        embed.set_footer(text='With Love, The Gayborhood Staff')
        attachment = discord.File(ASSETS / filename, filename=filename)
        await channel.send(embed=embed, file=attachment, delete_after=lifespan, allowed_mentions=discord.AllowedMentions.none())

    async def loop(self):
        await self.bot.wait_until_red_ready()
        while True:
            for guild in self.bot.guilds:
                try:
                    async with self.lock:
                        c = self.config.guild(guild)
                        s = await c.all()
                        if not s['enabled'] or time.time() < s['next_drop']:
                            continue
                        if await self.bot.cog_disabled_in_guild(self, guild):
                            continue
                        await self.schedule(guild)
                        channels = [guild.get_channel(i) for i in s['channels']]
                        if guild.me is None:
                            continue
                        channels = [ch for ch in channels if isinstance(ch, discord.TextChannel) and all(getattr(ch.permissions_for(guild.me), p) for p in ('view_channel', 'send_messages', 'embed_links', 'attach_files'))]
                        if not channels:
                            continue
                        remaining = [n for n in s['remaining'] if n in CARDS]
                        if not remaining:
                            remaining = list(CARDS)
                        choices = [n for n in remaining if n != s['last']] or remaining
                        name = random.choice(choices)
                        await self.send_card(random.choice(channels), name, s['lifespan'])
                        remaining.remove(name)
                        await c.remaining.set(remaining)
                        await c.last.set(name)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception('Holiday card failed in guild %s', guild.id)
            await asyncio.sleep(15)

    @commands.group()
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def holidaycards(self, ctx):
        """Manage Christmas Greetings from City Hall."""
        pass

    @holidaycards.command()
    async def addchannel(self, ctx, channel: discord.TextChannel):
        async with self.lock:
            async with self.config.guild(ctx.guild).channels() as channels:
                if channel.id not in channels:
                    channels.append(channel.id)
        await ctx.send(f'🎄 Added {channel.mention}.')

    @holidaycards.command()
    async def removechannel(self, ctx, channel: discord.TextChannel):
        async with self.lock:
            async with self.config.guild(ctx.guild).channels() as channels:
                if channel.id in channels:
                    channels.remove(channel.id)
        await ctx.send(f'🎄 Removed {channel.mention}.')

    @holidaycards.command()
    async def interval(self, ctx, minimum: int, maximum: int):
        if not 1 <= minimum <= maximum <= 10080:
            return await ctx.send('Enter a valid interval in minutes (1–10080).')
        async with self.lock:
            c = self.config.guild(ctx.guild)
            await c.minimum.set(minimum)
            await c.maximum.set(maximum)
            await self.schedule(ctx.guild)
        await ctx.send(f'🎅🏻 Cards will appear every {minimum}–{maximum} minutes.')

    @holidaycards.command()
    async def lifespan(self, ctx, minutes: int):
        if not 1 <= minutes <= 60:
            return await ctx.send('Enter a lifespan of 1–60 minutes.')
        async with self.lock:
            await self.config.guild(ctx.guild).lifespan.set(minutes * 60)
        await ctx.send(f'Cards will disappear after {minutes} minute(s).')

    @holidaycards.command()
    async def start(self, ctx):
        async with self.lock:
            c = self.config.guild(ctx.guild)
            if not await c.channels():
                return await ctx.send('Add a broadcast channel first.')
            await self.schedule(ctx.guild)
            await c.enabled.set(True)
        await ctx.send('🎄 **Christmas Greetings from City Hall Are Live!**')

    @holidaycards.command()
    async def stop(self, ctx):
        async with self.lock:
            await self.config.guild(ctx.guild).enabled.set(False)
        await ctx.send('🎅🏻 Holiday card broadcasts are disabled.')

    @holidaycards.command()
    async def test(self, ctx, moderator: str = ''):
        name = moderator.lower() or random.choice(list(CARDS))
        if name not in CARDS:
            return await ctx.send('Choose: ' + ', '.join(CARDS))
        await self.send_card(ctx.channel, name, await self.config.guild(ctx.guild).lifespan())

    @holidaycards.command()
    async def status(self, ctx):
        s = await self.config.guild(ctx.guild).all()
        embed = discord.Embed(title='🎄 Holiday Card Settings', color=0xB22222)
        embed.add_field(name='Broadcast Status', value='Enabled' if s['enabled'] else 'Disabled')
        embed.add_field(name='Broadcast Frequency', value=f"{s['minimum']}–{s['maximum']} minutes")
        embed.add_field(name='Message Lifespan', value=f"{s['lifespan']//60} minutes")
        embed.add_field(name='Designated Channels', value=' '.join(f'<#{i}>' for i in s['channels'])[:1024] or 'None', inline=False)
        if s['enabled']:
            embed.add_field(name='Next Scheduled Broadcast', value=f"<t:{int(s['next_drop'])}:R>")
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
