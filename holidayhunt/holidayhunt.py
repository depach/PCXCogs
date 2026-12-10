import asyncio
import logging
import random
import re
from pathlib import Path
import discord
from redbot.core import commands, Config
from redbot.core.utils.chat_formatting import pagify

ASSETS = Path(__file__).parent / 'assets'
log = logging.getLogger(__name__)
GIFTS = [('Common',10,60), ('Rare',25,25), ('Epic',50,12), ('Legendary',100,3)]

class Gift(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=60)
        self.cog = cog
        self.claimed = False
        self.claim_lock = asyncio.Lock()
        self.message = None

    @discord.ui.button(label='Unwrap Present', emoji='🎁', style=discord.ButtonStyle.green)
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.claim_lock.locked() or self.is_finished():
            await interaction.response.send_message(
                'This gift is already being unwrapped or is no longer available.',
                ephemeral=True,
            )
            return
        async with self.claim_lock:
            await self.award(interaction, button)

    async def award(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await interaction.response.defer()
        except discord.HTTPException:
            log.warning('Could not acknowledge gift claim on message %s.', interaction.message.id, exc_info=True)
            return

        rarity, points, _ = random.choices(GIFTS, weights=[g[2] for g in GIFTS])[0]
        try:
            async with self.cog.config.member(interaction.user).score() as score:
                score['points'] += points
                score['gifts'] += 1
        except Exception:
            log.exception('Could not save gift claim on message %s.', interaction.message.id)
            await interaction.followup.send(
                'Your score could not be saved. Try again if the gift is still available.',
                ephemeral=True,
            )
            return

        self.claimed = True
        self.stop()
        self.cog.views.discard(self)
        button.disabled = True
        button.label = 'Present Claimed'
        embed = discord.Embed(title=f'🎅 {rarity} present!', description=f'{interaction.user.mention} earned **{points} Christmas points!**', color=0x228B22)
        try:
            file = self.cog.art(embed, f'gift_{rarity.lower()}.png')
            await interaction.edit_original_response(embed=embed, view=self, attachments=[file] if file else [])
        except (discord.HTTPException, OSError):
            log.warning('Could not update claimed gift on message %s.', interaction.message.id, exc_info=True)
            await interaction.followup.send(f'You earned **{points} Christmas points!**', ephemeral=True)

    async def on_timeout(self):
        self.cog.views.discard(self)
        async with self.claim_lock:
            if self.claimed:
                return
            for item in self.children:
                item.disabled = True
            if self.message:
                try:
                    await self.message.edit(embed=discord.Embed(title='❄️ Too late!', description='Santa took the present back.'), view=self, attachments=[])
                except discord.HTTPException:
                    pass

class HolidayHunt(commands.Cog):
    """Christmas gift hunt for The Gayborhood."""
    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=763920184651, force_registration=True)
        self.config.register_guild(channel=0, channels=[], enabled=False, minimum=300, maximum=900)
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

    async def red_delete_data_for_user(self, *, requester: str, user_id: int) -> None:
        """Remove the user's saved gift scores from all guilds."""
        for guild_id, members in (await self.config.all_members()).items():
            if user_id in members:
                member = self.config.member_from_ids(guild_id, user_id)
                async with member.score.get_lock():
                    await member.clear()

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
        view = Gift(self)
        embed = discord.Embed(title='🎁 Santa dropped a present!', description='Oh deer! Be the first to unwrap it!', color=0xB22222)
        embed.set_footer(text='Ho Ho Homo • The Gayborhood')
        file = self.art(embed, 'gift_drop.gif')
        kwargs = {'file':file} if file else {}
        view.message = await channel.send(embed=embed, view=view, **kwargs)
        self.views.add(view)

    async def loop(self, guild):
        config = self.config.guild(guild)
        settings = await config.all()
        while settings['enabled']:
            await asyncio.sleep(random.randint(settings['minimum'], settings['maximum']))
            settings = await config.all()
            if not settings['enabled']:
                return
            channel_ids = self.drop_channel_ids(settings)
            random.shuffle(channel_ids)
            for channel_id in channel_ids:
                try:
                    channel = guild.get_channel_or_thread(channel_id)
                    if channel is None:
                        channel = await guild.fetch_channel(channel_id)
                    if not isinstance(channel, discord.abc.Messageable):
                        log.warning('Holiday gift channel %s is unavailable in guild %s.', channel_id, guild.id)
                        continue
                    await self.drop(channel)
                    break
                except (discord.HTTPException, discord.InvalidData, OSError):
                    log.warning('Could not drop a holiday gift in channel %s (guild %s).', channel_id, guild.id, exc_info=True)

    @staticmethod
    def drop_channel_ids(settings):
        # Older installs stored a single channel. Keep it until the list is edited.
        return list(settings['channels']) or ([settings['channel']] if settings['channel'] else [])

    @staticmethod
    def can_drop_in(channel, bot_member):
        if not isinstance(channel, discord.abc.Messageable):
            return False
        permissions = channel.permissions_for(bot_member)
        can_send = (
            permissions.send_messages_in_threads
            if isinstance(channel, discord.Thread)
            else permissions.send_messages
        )
        return (
            permissions.view_channel
            and can_send
            and permissions.embed_links
            and (permissions.attach_files or not (ASSETS / 'gift_drop.gif').is_file())
        )

    @commands.group(name='holiday', invoke_without_command=True)
    @commands.guild_only()
    async def holiday(self, ctx):
        """Holiday gift hunt commands."""
        await ctx.send_help()

    @holiday.command(name='addchannel')
    @commands.admin_or_permissions(administrator=True)
    async def add_channel(self, ctx, channel: discord.TextChannel | discord.Thread):
        """Add a text channel or thread to the automatic drop list."""
        if not self.can_drop_in(channel, ctx.me):
            await ctx.send(f'I need permission to view {channel.mention} and send gift embeds and any configured artwork there.')
            return
        async with self.config.guild(ctx.guild).all() as settings:
            channel_ids = self.drop_channel_ids(settings)
            if channel.id in channel_ids:
                message = f'{channel.mention} is already a drop channel.'
            else:
                settings['channels'] = [*channel_ids, channel.id]
                settings['channel'] = 0
                message = f'Added {channel.mention} to the automatic drop list.'
        await ctx.send(message)

    @holiday.command(name='removechannel')
    @commands.admin_or_permissions(administrator=True)
    async def remove_channel(self, ctx, channel: str):
        """Remove a drop channel by mention or channel ID."""
        match = re.fullmatch(r'(?:<#([0-9]{1,20})>|([0-9]{1,20}))', channel)
        if match is None:
            await ctx.send('Provide a channel mention or channel ID.')
            return
        channel_id = int(match[1] or match[2])
        async with self.config.guild(ctx.guild).all() as settings:
            channel_ids = self.drop_channel_ids(settings)
            if channel_id not in channel_ids:
                message = 'That channel is not on the automatic drop list.'
            else:
                channel_ids.remove(channel_id)
                settings['channels'] = channel_ids
                settings['channel'] = 0
                message = f'Removed <#{channel_id}> from the automatic drop list.'
                if not channel_ids:
                    settings['enabled'] = False
                    message += ' Automatic drops are now off.'
        if not settings['enabled']:
            self.cancel_loop(ctx.guild)
        await ctx.send(message)

    @holiday.command(name='settings', aliases=['channels'])
    @commands.admin_or_permissions(administrator=True)
    async def show_settings(self, ctx):
        """Show automatic drop channels, status, and interval."""
        settings = await self.config.guild(ctx.guild).all()
        status = 'on' if settings['enabled'] else 'off'
        channels = '\n'.join(
            f'- <#{channel_id}> (`{channel_id}`)' for channel_id in self.drop_channel_ids(settings)
        ) or 'No drop channels configured.'
        message = (
            f'Automatic drops are **{status}**. '
            f'The interval is **{settings["minimum"]}–{settings["maximum"]} seconds**.\n\n'
            f'**Drop channels**\n{channels}'
        )
        for page in pagify(message):
            await ctx.send(page)

    @holiday.command(name='start')
    @commands.admin_or_permissions(administrator=True)
    async def start(self, ctx):
        """Start automatic gifts using the configured channel list."""
        async with self.config.guild(ctx.guild).all() as settings:
            channel_ids = self.drop_channel_ids(settings)
            if channel_ids:
                settings['enabled'] = True
        if not channel_ids:
            await ctx.send(f'Add a drop channel first with `{ctx.clean_prefix}holiday addchannel #channel`.')
            return
        self.launch(ctx.guild)
        await ctx.send('🎅 Ho Ho Homo is officially underway!')

    def cancel_loop(self, guild):
        task = self.tasks.pop(guild.id, None)
        if task:
            task.cancel()

    @holiday.command(name='stop')
    @commands.admin_or_permissions(administrator=True)
    async def stop(self, ctx):
        """Stop automatic gifts in all configured channels."""
        async with self.config.guild(ctx.guild).all() as settings:
            settings['enabled'] = False
        self.cancel_loop(ctx.guild)
        await ctx.send('Automatic gift drops stopped. Existing gifts may still be claimed until expiry.')

    @holiday.command(name='drop')
    @commands.admin_or_permissions(administrator=True)
    async def manual_drop(self, ctx, channel: discord.TextChannel | discord.Thread | None = None):
        """Drop one gift here or in the specified channel or thread."""
        channel = channel or ctx.channel
        if not self.can_drop_in(channel, ctx.me):
            await ctx.send(f'I need permission to view {channel.mention} and send gift embeds and any configured artwork there.')
            return
        await self.drop(channel)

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
