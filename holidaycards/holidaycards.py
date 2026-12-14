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


class HolidayCardsPanel(discord.ui.View):
    """Interactive server settings for holiday card broadcasts."""

    def __init__(self, cog):
        super().__init__(timeout=300)
        self.cog = cog
        self.message = None

    async def interaction_check(self, interaction):
        guild, user = interaction.guild, interaction.user
        if (
            not self.is_finished()
            and guild is not None
            and isinstance(user, discord.Member)
            and not await self.cog.bot.cog_disabled_in_guild(self.cog, guild)
            and (
                user.guild_permissions.manage_guild
                or user.guild_permissions.administrator
                or await self.cog.bot.is_owner(user)
                or await self.cog.bot.is_admin(user)
            )
        ):
            return True
        await interaction.response.send_message(
            "Only staff with access to HolidayCards settings can use this panel.",
            ephemeral=True,
        )
        return False

    async def on_timeout(self):
        self.cog.panels.discard(self)
        if self.message is not None:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass

    async def refresh(self, interaction, feedback=None):
        await interaction.edit_original_response(embed=await self.cog.settings_embed(interaction.guild))
        if feedback:
            await interaction.followup.send(feedback, ephemeral=True)

    async def update_channels(self, interaction, *, add):
        values = (interaction.data or {}).get("values", [])
        if not values:
            await interaction.response.send_message("Select at least one text channel.", ephemeral=True)
            return

        guild = interaction.guild
        channel_ids = [int(value) for value in values]
        if add and any(
            not isinstance(guild.get_channel(channel_id), discord.TextChannel)
            for channel_id in channel_ids
        ):
            await interaction.response.send_message("Select available text channels.", ephemeral=True)
            return

        await interaction.response.defer()
        await self.cog.update_channels(guild, channel_ids, add=add)
        await self.refresh(interaction, "Broadcast channels updated.")

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder="Add broadcast channels", max_values=25, row=0,
    )
    async def add_channels(self, interaction, _select):
        await self.update_channels(interaction, add=True)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder="Remove broadcast channels", max_values=25, row=1,
    )
    async def remove_channels(self, interaction, _select):
        await self.update_channels(interaction, add=False)

    @discord.ui.button(label="Start", style=discord.ButtonStyle.success, row=2)
    async def start_broadcasts(self, interaction, _button):
        await interaction.response.defer()
        feedback = await self.cog.set_broadcasts(interaction.guild, enabled=True)
        await self.refresh(interaction, feedback)

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger, row=2)
    async def stop_broadcasts(self, interaction, _button):
        await interaction.response.defer()
        feedback = await self.cog.set_broadcasts(interaction.guild, enabled=False)
        await self.refresh(interaction, feedback)

    @discord.ui.button(label="Edit Timing", style=discord.ButtonStyle.secondary, row=2)
    async def edit_timing(self, interaction, _button):
        settings = await self.cog.config.guild(interaction.guild).all()
        await interaction.response.send_modal(HolidayCardsTiming(self, settings))

    @discord.ui.button(label="Test", style=discord.ButtonStyle.secondary, row=2)
    async def test_broadcast(self, interaction, _button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self.cog.send_test_card(interaction.channel, actor=interaction.user)
        except (discord.HTTPException, OSError):
            await interaction.edit_original_response(content="Could not send a test card in this channel.")
        else:
            await interaction.edit_original_response(content="Test card sent in this channel.")

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, row=2)
    async def reload_settings(self, interaction, _button):
        await interaction.response.defer()
        await self.refresh(interaction)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder="Set logging channel", row=3,
    )
    async def select_log_channel(self, interaction, select):
        await interaction.response.defer()
        feedback = await self.cog.configure_log_channel(interaction.guild, select.values[0].id)
        await self.refresh(interaction, feedback)

    @discord.ui.button(label="Disable Logging", style=discord.ButtonStyle.secondary, row=4)
    async def clear_log_channel(self, interaction, _button):
        await interaction.response.defer()
        feedback = await self.cog.configure_log_channel(interaction.guild, 0)
        await self.refresh(interaction, feedback)


class HolidayCardsTiming(discord.ui.Modal, title="Holiday Card Timing"):
    """Edit the broadcast interval and card lifespan in minutes."""

    def __init__(self, panel, settings):
        super().__init__(timeout=300)
        self.panel = panel
        self.minimum = discord.ui.TextInput(
            label="Minimum interval (minutes)", default=str(settings["minimum"]),
        )
        self.maximum = discord.ui.TextInput(
            label="Maximum interval (minutes)", default=str(settings["maximum"]),
        )
        self.lifespan = discord.ui.TextInput(
            label="Card lifespan (minutes)", default=str(settings["lifespan"] // 60),
        )
        self.add_item(self.minimum)
        self.add_item(self.maximum)
        self.add_item(self.lifespan)

    async def interaction_check(self, interaction):
        return await self.panel.interaction_check(interaction)

    async def on_submit(self, interaction):
        try:
            minimum = int(self.minimum.value)
            maximum = int(self.maximum.value)
            lifespan = int(self.lifespan.value)
        except ValueError:
            await interaction.response.send_message("Enter whole numbers in minutes.", ephemeral=True)
            return

        await interaction.response.defer()
        try:
            await self.panel.cog.set_timing(interaction.guild, interval=(minimum, maximum), lifespan=lifespan)
        except ValueError as error:
            await interaction.followup.send(str(error), ephemeral=True)
            return
        await self.panel.refresh(interaction, "Broadcast timing updated.")


class HolidayCards(commands.Cog):
    """Christmas Greetings from City Hall."""
    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=7284916033, force_registration=True)
        self.config.register_guild(enabled=False, channels=[], minimum=60, maximum=120, lifespan=600, next_drop=0, remaining=[], last='', log_channel=0)
        self.config.register_global(pending_cards={})
        self.lock = asyncio.Lock()
        self.task = None
        self.panels = set()

    async def cog_load(self):
        self.task = asyncio.create_task(self.loop())

    def cog_unload(self):
        if self.task:
            self.task.cancel()
        for panel in self.panels:
            panel.stop()
        self.panels.clear()

    async def schedule(self, guild):
        c = self.config.guild(guild)
        s = await c.all()
        await c.next_drop.set(time.time() + random.randint(s['minimum'], s['maximum']) * 60)

    @staticmethod
    def can_send_card(channel, member):
        permissions = channel.permissions_for(member)
        return (
            permissions.view_channel and permissions.send_messages
            and permissions.embed_links and permissions.attach_files
        )

    async def send_card(self, channel, name, lifespan, *, actor=None, is_test=False):
        name = name or random.choice(list(CARDS))
        title, body = CARDS[name]
        filename = name + '.jpeg'
        embed = discord.Embed(title=title, description=body, color=0xB22222)
        embed.set_image(url='attachment://' + filename)
        embed.set_footer(text='With Love, The Gayborhood Staff')
        attachment = discord.File(ASSETS / filename, filename=filename)
        message = await channel.send(
            embed=embed, file=attachment, allowed_mentions=discord.AllowedMentions.none(),
        )
        record = {
            'channel_id': channel.id,
            'expires_at': message.created_at.timestamp() + lifespan,
        }
        try:
            entry = await self.log_card(message, name, actor=actor, is_test=is_test)
            if entry is not None:
                record['log_entry'] = entry
        finally:
            async with self.config.pending_cards() as pending:
                pending[str(message.id)] = record

    async def configure_log_channel(self, guild, channel_id):
        if channel_id:
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel) or guild.me is None:
                return 'Select an accessible text channel for HolidayCards logs.'
            permissions = channel.permissions_for(guild.me)
            if not (permissions.view_channel and permissions.send_messages):
                return f'I need permission to view and send messages in <#{channel_id}>.'
        async with self.lock:
            await self.config.guild(guild).log_channel.set(channel_id)
        if channel_id:
            return f'HolidayCards logs will go to <#{channel_id}>.'
        return 'HolidayCards logging is off.'

    async def log_card(self, message, name, *, actor=None, is_test=False):
        guild = message.guild
        try:
            channel_id = await self.config.guild(guild).log_channel()
            if not channel_id:
                return
            channel = self.bot.get_partial_messageable(channel_id)
            event = '**Holiday card broadcast**'
            if actor is not None:
                action = 'Test card sent' if is_test else 'Manual card drop'
                event = f'**{action}** by {actor.mention}'
            content = f'💌 {event} in <#{message.channel.id}> · {CARDS[name][0]}'
            entry = await channel.send(
                f'{content} · [View card]({message.jump_url})',
                allowed_mentions=discord.AllowedMentions.none(),
                suppress_embeds=True,
            )
            return {'channel_id': channel_id, 'message_id': entry.id, 'content': content}
        except Exception:
            log.warning('Could not send a HolidayCards log in guild %s.', guild.id, exc_info=True)

    async def cleanup_expired_cards(self):
        now = time.time()
        pending = await self.config.pending_cards()
        for message_id, record in pending.items():
            if now < record['expires_at']:
                continue
            try:
                channel = self.bot.get_partial_messageable(record['channel_id'])
                try:
                    await channel.get_partial_message(int(message_id)).delete()
                except discord.NotFound:
                    pass

                entry = record.get('log_entry')
                if entry is not None:
                    log_channel = self.bot.get_partial_messageable(entry['channel_id'])
                    try:
                        await log_channel.get_partial_message(entry['message_id']).edit(
                            content=f'{entry["content"]} · **Expired (deleted)**',
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                    except discord.NotFound:
                        pass
                    except discord.Forbidden:
                        log.warning('Could not edit the expiration log for HolidayCards message %s.', message_id)

                async with self.config.pending_cards() as pending_cards:
                    pending_cards.pop(message_id, None)
            except (discord.HTTPException, OSError):
                log.warning('Could not finish expiration for HolidayCards message %s. Will retry.', message_id, exc_info=True)

    async def loop(self):
        await self.bot.wait_until_red_ready()
        while True:
            try:
                await self.cleanup_expired_cards()
            except Exception:
                log.exception('Could not process expired HolidayCards messages.')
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
                        channels = [
                            channel for channel in channels
                            if isinstance(channel, discord.TextChannel) and self.can_send_card(channel, guild.me)
                        ]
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

    @holidaycards.command(aliases=['settingspanel'])
    async def panel(self, ctx):
        """Open the interactive HolidayCards settings panel."""
        embed = await self.settings_embed(ctx.guild)
        view = HolidayCardsPanel(self)
        view.message = await ctx.send(
            embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none(),
        )
        self.panels.add(view)

    async def update_channels(self, guild, channel_ids, *, add):
        async with self.lock, self.config.guild(guild).channels() as channels:
            if add:
                channels[:] = list(dict.fromkeys([*channels, *channel_ids]))
            else:
                channels[:] = [channel_id for channel_id in channels if channel_id not in channel_ids]

    @holidaycards.command()
    async def addchannel(self, ctx, channel: discord.TextChannel):
        await self.update_channels(ctx.guild, [channel.id], add=True)
        await ctx.send(f'🎄 Added {channel.mention}.')

    @holidaycards.command()
    async def removechannel(self, ctx, channel: discord.TextChannel):
        await self.update_channels(ctx.guild, [channel.id], add=False)
        await ctx.send(f'🎄 Removed {channel.mention}.')

    async def set_timing(self, guild, *, interval=None, lifespan=None):
        if interval is not None:
            minimum, maximum = interval
            if not 1 <= minimum <= maximum <= 10080:
                raise ValueError('Enter a valid interval in minutes (1–10080).')
        if lifespan is not None and not 1 <= lifespan <= 60:
            raise ValueError('Enter a lifespan of 1–60 minutes.')

        async with self.lock, self.config.guild(guild).all() as settings:
            if interval is not None:
                settings['minimum'], settings['maximum'] = interval
                settings['next_drop'] = time.time() + random.randint(minimum, maximum) * 60
            if lifespan is not None:
                settings['lifespan'] = lifespan * 60

    @holidaycards.command()
    async def interval(self, ctx, minimum: int, maximum: int):
        try:
            await self.set_timing(ctx.guild, interval=(minimum, maximum))
        except ValueError as error:
            return await ctx.send(str(error))
        await ctx.send(f'🎅🏻 Cards will appear every {minimum}–{maximum} minutes.')

    @holidaycards.command()
    async def lifespan(self, ctx, minutes: int):
        try:
            await self.set_timing(ctx.guild, lifespan=minutes)
        except ValueError as error:
            return await ctx.send(str(error))
        await ctx.send(f'Cards will disappear after {minutes} minute(s).')

    async def set_broadcasts(self, guild, *, enabled):
        async with self.lock, self.config.guild(guild).all() as settings:
            if enabled:
                if not settings['channels']:
                    return 'Add a broadcast channel first.'
                settings['next_drop'] = time.time() + random.randint(
                    settings['minimum'], settings['maximum'],
                ) * 60
            settings['enabled'] = enabled

        if enabled:
            return '🎄 **Christmas Greetings from City Hall Are Live!**'
        return '🎅🏻 Holiday card broadcasts are disabled.'

    @holidaycards.command()
    async def start(self, ctx):
        await ctx.send(await self.set_broadcasts(ctx.guild, enabled=True))

    @holidaycards.command()
    async def stop(self, ctx):
        await ctx.send(await self.set_broadcasts(ctx.guild, enabled=False))

    async def send_test_card(self, channel, name=None, *, actor):
        lifespan = await self.config.guild(channel.guild).lifespan()
        await self.send_card(channel, name, lifespan, actor=actor, is_test=True)

    @holidaycards.command()
    async def test(self, ctx, moderator: str = ''):
        name = moderator.lower()
        if name and name not in CARDS:
            return await ctx.send('Choose: ' + ', '.join(CARDS))
        await self.send_test_card(ctx.channel, name, actor=ctx.author)

    @holidaycards.command()
    @commands.admin_or_permissions(administrator=True)
    async def drop(self, ctx, channel: discord.TextChannel, moderator: str = ''):
        """Drop a moderator's holiday card, or a random card, in a text channel."""
        name = moderator.lower()
        if name and name not in CARDS:
            return await ctx.send('Choose: ' + ', '.join(CARDS))
        if not self.can_send_card(channel, ctx.me):
            return await ctx.send(f'I need permission to view {channel.mention} and send embeds and attachments there.')

        lifespan = await self.config.guild(ctx.guild).lifespan()
        await self.send_card(channel, name, lifespan, actor=ctx.author)

    @holidaycards.command()
    async def logchannel(self, ctx, channel: discord.TextChannel):
        """Set the channel for HolidayCards logs."""
        await ctx.send(await self.configure_log_channel(ctx.guild, channel.id))

    @holidaycards.command()
    async def nologchannel(self, ctx):
        """Disable HolidayCards logging."""
        await ctx.send(await self.configure_log_channel(ctx.guild, 0))

    @holidaycards.command()
    async def status(self, ctx):
        await ctx.send(
            embed=await self.settings_embed(ctx.guild), allowed_mentions=discord.AllowedMentions.none(),
        )

    async def settings_embed(self, guild):
        s = await self.config.guild(guild).all()
        embed = discord.Embed(title='🎄 Holiday Card Settings', color=0xB22222)
        embed.add_field(name='Broadcast Status', value='Enabled' if s['enabled'] else 'Disabled')
        embed.add_field(name='Broadcast Frequency', value=f"{s['minimum']}–{s['maximum']} minutes")
        embed.add_field(name='Message Lifespan', value=f"{s['lifespan']//60} minutes")
        embed.add_field(
            name='Logging Channel', value=f'<#{s["log_channel"]}>' if s['log_channel'] else 'Off',
        )
        embed.add_field(name='Designated Channels', value=' '.join(f'<#{i}>' for i in s['channels'])[:1024] or 'None', inline=False)
        if s['enabled']:
            embed.add_field(name='Next Scheduled Broadcast', value=f"<t:{int(s['next_drop'])}:R>")
        return embed
