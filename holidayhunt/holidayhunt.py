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
DROP_CHANNEL_TYPES = [
    discord.ChannelType.text,
    discord.ChannelType.news,
    discord.ChannelType.public_thread,
    discord.ChannelType.private_thread,
    discord.ChannelType.news_thread,
]


class HolidayHuntPanel(discord.ui.View):
    """Interactive server settings for automatic gift drops."""

    def __init__(self, cog):
        super().__init__(timeout=300)
        self.cog = cog
        self.message = None

    async def on_timeout(self):
        self.cog.views.discard(self)
        if self.message:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        guild = interaction.guild
        user = interaction.user
        if (
            not self.is_finished()
            and guild is not None
            and isinstance(user, discord.Member)
            and not await self.cog.bot.cog_disabled_in_guild(self.cog, guild)
            and (
                user.guild_permissions.administrator
                or await self.cog.bot.is_owner(user)
                or await self.cog.bot.is_admin(user)
            )
        ):
            return True
        await interaction.response.send_message(
            'This panel is available to server admins while HolidayHunt is enabled and the panel is open.',
            ephemeral=True,
        )
        return False

    async def refresh(self, interaction: discord.Interaction, message: str):
        settings = await self.cog.config.guild(interaction.guild).all()
        await interaction.edit_original_response(content=self.cog.settings_text(settings))
        await interaction.followup.send(message, ephemeral=True)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder='Add drop channels',
        channel_types=DROP_CHANNEL_TYPES,
        max_values=25,
        row=0,
    )
    async def add_channels(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        channel_ids = [channel.id for channel in select.values]
        await interaction.response.defer()
        added = []
        unavailable = []
        guild = interaction.guild
        for channel_id in channel_ids:
            try:
                channel = await self.cog.resolve_drop_channel(guild, channel_id)
            except (discord.HTTPException, discord.InvalidData):
                unavailable.append(channel_id)
                continue
            if self.cog.can_drop_in(channel, guild.me):
                added.append(channel_id)
            else:
                unavailable.append(channel_id)
        count = await self.cog.add_drop_channels(guild, added)
        message = f'Added {count} drop channel(s).'
        if unavailable:
            mentions = ', '.join(f'<#{channel_id}>' for channel_id in unavailable)
            message += f' Could not post gifts in {mentions}.'
        await self.refresh(interaction, message)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder='Remove drop channels',
        channel_types=DROP_CHANNEL_TYPES,
        max_values=25,
        row=1,
    )
    async def remove_channels(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        channel_ids = {channel.id for channel in select.values}
        await interaction.response.defer()
        count, stopped = await self.cog.remove_drop_channels(interaction.guild, channel_ids)
        message = f'Removed {count} drop channel(s).'
        if stopped:
            message += ' Automatic drops are now off.'
        await self.refresh(interaction, message)

    @discord.ui.button(label='Start', style=discord.ButtonStyle.success, row=2)
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        started = await self.cog.start_drops(interaction.guild)
        await self.refresh(interaction, 'Automatic drops are on.' if started else 'Add a drop channel first.')

    @discord.ui.button(label='Stop', style=discord.ButtonStyle.danger, row=2)
    async def stop_drops(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await self.cog.stop_drops(interaction.guild)
        await self.refresh(interaction, 'Automatic drops are off. Existing gifts can still be claimed until expiry.')

    @discord.ui.button(label='Interval', style=discord.ButtonStyle.secondary, row=2)
    async def interval(self, interaction: discord.Interaction, button: discord.ui.Button):
        settings = await self.cog.config.guild(interaction.guild).all()
        await interaction.response.send_modal(HolidayHuntInterval(self, settings))

    @discord.ui.button(label='Refresh', style=discord.ButtonStyle.secondary, row=2)
    async def reload_settings(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        settings = await self.cog.config.guild(interaction.guild).all()
        await interaction.edit_original_response(content=self.cog.settings_text(settings))


class HolidayHuntInterval(discord.ui.Modal, title='Gift drop interval'):
    def __init__(self, panel, settings):
        super().__init__(timeout=300)
        self.panel = panel
        self.minimum = discord.ui.TextInput(
            label='Minimum seconds', default=str(settings['minimum']), max_length=5
        )
        self.maximum = discord.ui.TextInput(
            label='Maximum seconds', default=str(settings['maximum']), max_length=5
        )
        self.add_item(self.minimum)
        self.add_item(self.maximum)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.panel.interaction_check(interaction)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            minimum, maximum = int(self.minimum.value), int(self.maximum.value)
        except ValueError:
            await interaction.response.send_message('Enter whole numbers for both intervals.', ephemeral=True)
            return
        if not self.panel.cog.valid_interval(minimum, maximum):
            await interaction.response.send_message('Use 60 <= minimum <= maximum <= 86400 seconds.', ephemeral=True)
            return
        await interaction.response.defer()
        await self.panel.cog.set_interval(interaction.guild, minimum, maximum)
        await self.panel.refresh(interaction, 'Interval updated for the next scheduling cycle.')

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
                    channel = await self.resolve_drop_channel(guild, channel_id)
                    if not isinstance(channel, discord.abc.Messageable):
                        log.warning('Holiday gift channel %s is unavailable in guild %s.', channel_id, guild.id)
                        continue
                    await self.drop(channel)
                    break
                except (discord.HTTPException, discord.InvalidData, OSError):
                    log.warning('Could not drop a holiday gift in channel %s (guild %s).', channel_id, guild.id, exc_info=True)

    @staticmethod
    async def resolve_drop_channel(guild, channel_id):
        return guild.get_channel_or_thread(channel_id) or await guild.fetch_channel(channel_id)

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
        if await self.add_drop_channels(ctx.guild, [channel.id]):
            await ctx.send(f'Added {channel.mention} to the automatic drop list.')
        else:
            await ctx.send(f'{channel.mention} is already a drop channel.')

    async def add_drop_channels(self, guild, channel_ids):
        async with self.config.guild(guild).all() as settings:
            existing = self.drop_channel_ids(settings)
            added = [channel_id for channel_id in dict.fromkeys(channel_ids) if channel_id not in existing]
            if added:
                settings['channels'] = [*existing, *added]
                settings['channel'] = 0
        return len(added)

    @holiday.command(name='removechannel')
    @commands.admin_or_permissions(administrator=True)
    async def remove_channel(self, ctx, channel: str):
        """Remove a drop channel by mention or channel ID."""
        match = re.fullmatch(r'(?:<#([0-9]{1,20})>|([0-9]{1,20}))', channel)
        if match is None:
            await ctx.send('Provide a channel mention or channel ID.')
            return
        channel_id = int(match[1] or match[2])
        count, stopped = await self.remove_drop_channels(ctx.guild, {channel_id})
        if count:
            message = f'Removed <#{channel_id}> from the automatic drop list.'
            if stopped:
                message += ' Automatic drops are now off.'
        else:
            message = 'That channel is not on the automatic drop list.'
        await ctx.send(message)

    async def remove_drop_channels(self, guild, to_remove):
        async with self.config.guild(guild).all() as settings:
            channel_ids = self.drop_channel_ids(settings)
            remaining = [channel_id for channel_id in channel_ids if channel_id not in to_remove]
            removed = len(channel_ids) - len(remaining)
            stopped = bool(removed and not remaining)
            if removed:
                settings['channels'] = remaining
                settings['channel'] = 0
            if stopped:
                settings['enabled'] = False
        if stopped:
            self.cancel_loop(guild)
        return removed, stopped

    @holiday.command(name='panel', aliases=['settingspanel'])
    @commands.admin_or_permissions(administrator=True)
    async def panel(self, ctx):
        """Open the interactive settings panel for HolidayHunt."""
        settings = await self.config.guild(ctx.guild).all()
        view = HolidayHuntPanel(self)
        self.views = {active for active in self.views if not active.is_finished()}
        self.views.add(view)
        try:
            view.message = await ctx.send(self.settings_text(settings), view=view)
        except discord.HTTPException:
            view.stop()
            self.views.discard(view)
            raise

    @holiday.command(name='settings', aliases=['channels'])
    @commands.admin_or_permissions(administrator=True)
    async def show_settings(self, ctx):
        """Show automatic drop channels, status, and interval."""
        settings = await self.config.guild(ctx.guild).all()
        for page in pagify(self.settings_text(settings, channel_limit=None)):
            await ctx.send(page)

    def settings_text(self, settings, *, channel_limit=30):
        status = 'on' if settings['enabled'] else 'off'
        channel_ids = self.drop_channel_ids(settings)
        channels = '\n'.join(
            f'- <#{channel_id}> (`{channel_id}`)' for channel_id in channel_ids[:channel_limit]
        ) or 'No drop channels configured.'
        if channel_limit is not None and len(channel_ids) > channel_limit:
            channels += f'\n…and {len(channel_ids) - channel_limit} more. Use `holiday settings` for the full list.'
        return (
            '**HolidayHunt settings**\n'
            f'Automatic drops are **{status}**. '
            f'The interval is **{settings["minimum"]}–{settings["maximum"]} seconds**.\n\n'
            f'**Drop channels**\n{channels}'
        )

    @holiday.command(name='start')
    @commands.admin_or_permissions(administrator=True)
    async def start(self, ctx):
        """Start automatic gifts using the configured channel list."""
        if not await self.start_drops(ctx.guild):
            await ctx.send(f'Add a drop channel first with `{ctx.clean_prefix}holiday addchannel #channel`.')
            return
        await ctx.send('🎅 Ho Ho Homo is officially underway!')

    async def start_drops(self, guild):
        async with self.config.guild(guild).all() as settings:
            if not self.drop_channel_ids(settings):
                return False
            settings['enabled'] = True
        self.launch(guild)
        return True

    def cancel_loop(self, guild):
        task = self.tasks.pop(guild.id, None)
        if task:
            task.cancel()

    @holiday.command(name='stop')
    @commands.admin_or_permissions(administrator=True)
    async def stop(self, ctx):
        """Stop automatic gifts in all configured channels."""
        await self.stop_drops(ctx.guild)
        await ctx.send('Automatic gift drops stopped. Existing gifts may still be claimed until expiry.')

    async def stop_drops(self, guild):
        async with self.config.guild(guild).all() as settings:
            settings['enabled'] = False
        self.cancel_loop(guild)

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
        if not self.valid_interval(minimum, maximum):
            await ctx.send('Use 60 <= minimum <= maximum <= 86400 seconds.')
            return
        await self.set_interval(ctx.guild, minimum, maximum)
        await ctx.send('Interval updated for the next scheduling cycle.')

    @staticmethod
    def valid_interval(minimum, maximum):
        return 60 <= minimum <= maximum <= 86400

    async def set_interval(self, guild, minimum, maximum):
        async with self.config.guild(guild).all() as settings:
            settings['minimum'], settings['maximum'] = minimum, maximum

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
