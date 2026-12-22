import asyncio
import csv
import io
import logging
import random
import re
import time
import unicodedata
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

import discord
from redbot.core import commands, Config
from redbot.core.data_manager import cog_data_path
from redbot.core.utils.chat_formatting import pagify

ASSETS = Path(__file__).parent / 'assets'
log = logging.getLogger(__name__)
GIFTS = [('Common',10,60), ('Rare',25,25), ('Epic',50,12), ('Legendary',100,3)]
DEFAULT_GIFT_NAME = 'Present'
DEFAULT_GIFT_EMOJI = '🎁'
DEFAULT_GIFT_SENDER = 'Santa'
DEFAULT_GIFT_MESSAGE = 'Oh deer! Be the first to unwrap it!'
GIFT_NAME_LIMIT = 50
GIFT_EMOJI_LIMIT = 64
GIFT_SENDER_LIMIT = 50
GIFT_MESSAGE_LIMIT = 1000
GIFT_LIFETIME = 180
CLAIMED_LIFETIME = 60
THUMBNAIL_LIMIT = 512 * 1024
GIFT_THUMBNAIL_NAME = 'gift-thumbnail'
GIFT_CLEANUP_RETRY = 300
DROP_CHANNEL_TYPES = [
    discord.ChannelType.text,
    discord.ChannelType.news,
    discord.ChannelType.public_thread,
    discord.ChannelType.private_thread,
    discord.ChannelType.news_thread,
]


def thumbnail_extension(data: bytes) -> str | None:
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'webp'
    return None


def attach_thumbnail(embed, thumbnail):
    if thumbnail is None:
        return None
    filename, data = thumbnail
    embed.set_thumbnail(url=f'attachment://{filename}')
    return discord.File(io.BytesIO(data), filename=filename)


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
        await interaction.edit_original_response(
            content=self.cog.settings_text(settings), allowed_mentions=discord.AllowedMentions.none()
        )
        await interaction.followup.send(message, ephemeral=True)

    @staticmethod
    def selected_channel_ids(interaction: discord.Interaction):
        # The submitted IDs are present even when Discord omits a resolved channel.
        return list(dict.fromkeys(int(value) for value in (interaction.data or {}).get('values', [])))

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder='Add drop channels',
        channel_types=DROP_CHANNEL_TYPES,
        max_values=25,
        row=0,
    )
    async def add_channels(self, interaction: discord.Interaction, _select: discord.ui.ChannelSelect):
        channel_ids = self.selected_channel_ids(interaction)
        if not channel_ids:
            await interaction.response.send_message('Select at least one channel to add.', ephemeral=True)
            return
        await interaction.response.defer()
        candidates = []
        unavailable = []
        missing_permissions = []
        guild = interaction.guild
        for channel_id in channel_ids:
            try:
                channel = await self.cog.resolve_drop_channel(guild, channel_id)
            except (discord.HTTPException, discord.InvalidData):
                unavailable.append(channel_id)
                continue
            if not isinstance(channel, discord.abc.Messageable):
                unavailable.append(channel_id)
            elif self.cog.can_drop_in(channel, guild.me):
                candidates.append(channel_id)
            else:
                missing_permissions.append(channel_id)
        added = set(await self.cog.add_drop_channels(guild, candidates))
        messages = []
        if added:
            mentions = ', '.join(f'<#{channel_id}>' for channel_id in candidates if channel_id in added)
            messages.append(f'Added to the drop list: {mentions}.')
        if len(added) < len(candidates):
            mentions = ', '.join(f'<#{channel_id}>' for channel_id in candidates if channel_id not in added)
            messages.append(f'Already on the drop list: {mentions}.')
        if unavailable:
            mentions = ', '.join(f'<#{channel_id}>' for channel_id in unavailable)
            messages.append(f'I could not access these channels: {mentions}.')
        if missing_permissions:
            mentions = ', '.join(f'<#{channel_id}>' for channel_id in missing_permissions)
            messages.append(
                f'I need permission to view and send messages in {mentions}, plus Embed Links '
                'and Attach Files if gift artwork is configured.'
            )
        await self.refresh(interaction, '\n'.join(messages))

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder='Remove drop channels',
        channel_types=DROP_CHANNEL_TYPES,
        max_values=25,
        row=1,
    )
    async def remove_channels(self, interaction: discord.Interaction, _select: discord.ui.ChannelSelect):
        channel_ids = set(self.selected_channel_ids(interaction))
        if not channel_ids:
            await interaction.response.send_message('Select at least one channel to remove.', ephemeral=True)
            return
        await interaction.response.defer()
        count, stopped = await self.cog.remove_drop_channels(
            interaction.guild, channel_ids, actor=interaction.user
        )
        message = f'Removed {count} drop channel(s).' if count else 'None of those channels are on the drop list.'
        if stopped:
            message += ' Automatic drops are now off.'
        await self.refresh(interaction, message)

    @discord.ui.button(label='Start', style=discord.ButtonStyle.success, row=2)
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        started = await self.cog.start_drops(interaction.guild, actor=interaction.user)
        await self.refresh(interaction, 'Automatic drops are on.' if started else 'Add a drop channel first.')

    @discord.ui.button(label='Stop', style=discord.ButtonStyle.danger, row=2)
    async def stop_drops(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await self.cog.stop_drops(interaction.guild, actor=interaction.user)
        await self.refresh(interaction, 'Automatic drops are off. Existing gifts can still be claimed until expiry.')

    @discord.ui.button(label='Interval', style=discord.ButtonStyle.secondary, row=2)
    async def interval(self, interaction: discord.Interaction, button: discord.ui.Button):
        settings = await self.cog.config.guild(interaction.guild).all()
        await interaction.response.send_modal(HolidayHuntInterval(self, settings))

    @discord.ui.button(label='Gift Appearance', style=discord.ButtonStyle.secondary, row=2)
    async def appearance(self, interaction: discord.Interaction, button: discord.ui.Button):
        settings = await self.cog.config.guild(interaction.guild).all()
        await interaction.response.send_modal(HolidayHuntAppearance(self, settings))

    @discord.ui.button(label='Refresh', style=discord.ButtonStyle.secondary, row=2)
    async def reload_settings(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        settings = await self.cog.config.guild(interaction.guild).all()
        await interaction.edit_original_response(
            content=self.cog.settings_text(settings), allowed_mentions=discord.AllowedMentions.none()
        )

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder='Set logging channel',
        channel_types=DROP_CHANNEL_TYPES,
        row=3,
    )
    async def select_log_channel(self, interaction: discord.Interaction, _select: discord.ui.ChannelSelect):
        channel_ids = self.selected_channel_ids(interaction)
        if not channel_ids:
            await interaction.response.send_message('Select a channel for HolidayHunt logs.', ephemeral=True)
            return
        await interaction.response.defer()
        message = await self.cog.configure_log_channel(interaction.guild, channel_ids[0])
        await self.refresh(interaction, message)

    @discord.ui.button(label='Disable Logging', style=discord.ButtonStyle.secondary, row=4)
    async def clear_log_channel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        message = await self.cog.configure_log_channel(interaction.guild, 0)
        await self.refresh(interaction, message)

    @discord.ui.button(label='Toggle Point Gifting', style=discord.ButtonStyle.secondary, row=4)
    async def toggle_gifting(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        message = await self.cog.configure_gifting(interaction.guild)
        await self.refresh(interaction, message)

    @discord.ui.button(label='Point Gift Limit', style=discord.ButtonStyle.secondary, row=4)
    async def gift_limit(self, interaction: discord.Interaction, button: discord.ui.Button):
        limit = await self.cog.config.guild(interaction.guild).gifting.limit()
        await interaction.response.send_modal(PointGiftLimit(self, limit))


class PointGiftLimit(discord.ui.Modal, title='Point gift limit'):
    def __init__(self, panel, limit):
        super().__init__(timeout=300)
        self.panel = panel
        self.limit = discord.ui.TextInput(label='Total points each member can send', default=str(limit))
        self.add_item(self.limit)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.panel.interaction_check(interaction)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            limit = int(self.limit.value)
        except ValueError:
            return await interaction.response.send_message('Enter a whole number.', ephemeral=True)
        await interaction.response.defer()
        message = await self.panel.cog.configure_gifting(interaction.guild, limit=limit)
        await self.panel.refresh(interaction, message)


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


class HolidayHuntAppearance(discord.ui.Modal, title='Gift appearance'):
    def __init__(self, panel, settings):
        super().__init__(timeout=300)
        self.panel = panel
        self.gift_name = discord.ui.TextInput(
            label='Gift name', default=settings['gift_name'], max_length=GIFT_NAME_LIMIT,
            placeholder=f'Leave blank for {DEFAULT_GIFT_NAME}', required=False,
        )
        self.emoji = discord.ui.TextInput(
            label='Gift emoji', default=settings['gift_emoji'], max_length=GIFT_EMOJI_LIMIT,
            placeholder=f'Leave blank for {DEFAULT_GIFT_EMOJI}', required=False,
        )
        self.sender = discord.ui.TextInput(
            label='Sender name', default=settings['gift_sender'], max_length=GIFT_SENDER_LIMIT,
            placeholder=f'Leave blank for {DEFAULT_GIFT_SENDER}', required=False,
        )
        self.message = discord.ui.TextInput(
            label='Drop message', default=settings['gift_message'], max_length=GIFT_MESSAGE_LIMIT,
            style=discord.TextStyle.paragraph, placeholder=f'Leave blank for "{DEFAULT_GIFT_MESSAGE}"',
            required=False,
        )
        self.add_item(self.gift_name)
        self.add_item(self.emoji)
        self.add_item(self.sender)
        self.add_item(self.message)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.panel.interaction_check(interaction)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer()
        error = await self.panel.cog.set_appearance(
            interaction.guild, name=self.gift_name.value, emoji=self.emoji.value,
            sender=self.sender.value, message=self.message.value,
        )
        await self.panel.refresh(interaction, error or 'Gift appearance updated for new drops.')


class Gift(discord.ui.View):
    def __init__(self, cog, name, emoji):
        # Use a fixed lifetime because Discord's view timeout resets on interactions.
        super().__init__(timeout=None)
        self.cog = cog
        self.name = name
        self.emoji_text = str(emoji)
        # Unicode can go directly in the label. Custom emoji need the emoji field.
        self.label_prefix = f'{emoji} ' if isinstance(emoji, str) else ''
        self.claim.label = f'{self.label_prefix}Unwrap {name}'
        if not isinstance(emoji, str):
            self.claim.emoji = emoji
        self.claimed = False
        self.claim_finished = asyncio.Event()
        self.thumbnail = None
        self.expired = False
        self.claim_lock = asyncio.Lock()

    @discord.ui.button(label='Unwrap Present', style=discord.ButtonStyle.green)
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.claimed or self.expired or self.claim_lock.locked() or self.is_finished():
            await interaction.response.send_message(
                'This gift is already being unwrapped or is no longer available.',
                ephemeral=True,
            )
            return
        async with self.claim_lock:
            try:
                award = await self.award(interaction, button)
            finally:
                if self.claimed:
                    self.claim_finished.set()
        if award:
            rarity, points, points_before, points_after = award
            await self.cog.send_gift_log(
                interaction.guild.id,
                f'**Gift claimed** in <#{interaction.channel_id}> by {interaction.user.mention}. '
                f'**{rarity}** · **+{points} points** · **{points_before} → {points_after} points** · '
                f'Message `{interaction.message.id}`',
            )

    async def award(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await interaction.response.defer()
        except discord.HTTPException:
            log.warning('Could not acknowledge gift claim on message %s.', interaction.message.id, exc_info=True)
            return

        rarity, points, _ = random.choices(GIFTS, weights=[g[2] for g in GIFTS])[0]
        try:
            async with self.cog.config.member(interaction.user).score() as score:
                points_before = score['points']
                points_after = points_before + points
                score['points'] = points_after
                score['gifts'] += 1
        except Exception:
            log.exception('Could not save gift claim on message %s.', interaction.message.id)
            await interaction.followup.send(
                'Your score could not be saved. Try again if the gift is still available.',
                ephemeral=True,
            )
            return

        self.claimed = True
        button.disabled = True
        button.label = f'{self.label_prefix}{self.name} Claimed'
        embed = discord.Embed(title=f'{self.emoji_text} {rarity} {self.name}!', description=f'{interaction.user.mention} earned **{points} Christmas points!**', color=0x228B22)
        try:
            thumbnail = attach_thumbnail(embed, self.thumbnail)
            self.thumbnail = None
            file = self.cog.art(embed, f'gift_{rarity.lower()}.png')
            attachments = [attachment for attachment in (file, thumbnail) if attachment is not None]
            await interaction.edit_original_response(embed=embed, view=self, attachments=attachments)
        except (discord.HTTPException, OSError):
            log.warning('Could not update claimed gift on message %s.', interaction.message.id, exc_info=True)
            try:
                await interaction.followup.send(f'You earned **{points} Christmas points!**', ephemeral=True)
            except discord.HTTPException:
                log.warning('Could not confirm gift claim on message %s.', interaction.message.id, exc_info=True)

        snow = self.cog.bot.get_cog('SnowballFight')
        if snow is not None:
            try:
                bonus = await snow.bonus_for_present(interaction.user)
                if bonus:
                    await interaction.followup.send(
                        '❄️ Bonus snowball added to your inventory!', ephemeral=True,
                    )
            except Exception:
                log.exception('Could not process the snowball bonus on message %s.', interaction.message.id)
        return rarity, points, points_before, points_after

    async def close_for_expiry(self):
        self.expired = True
        async with self.claim_lock:
            self.stop()
            self.cog.views.discard(self)

class HolidayHunt(commands.Cog):
    """Christmas gift hunt for The Gayborhood."""
    def __init__(self, bot):
        self.bot = bot
        self.thumbnail_dir = cog_data_path(self)
        self.config = Config.get_conf(self, identifier=763920184651, force_registration=True)
        self.config.register_global(pending_gifts={})
        self.config.register_guild(
            channel=0, channels=[], enabled=False, minimum=300, maximum=900, log_channel=0,
            gift_name=DEFAULT_GIFT_NAME, gift_emoji=DEFAULT_GIFT_EMOJI,
            gift_sender=DEFAULT_GIFT_SENDER, gift_message=DEFAULT_GIFT_MESSAGE,
            gifting={'enabled': False, 'limit': 0},
        )
        self.config.register_member(score={'points':0, 'gifts':0})
        self.tasks = {}
        self.gift_cleanup_tasks = {}
        self.gift_record_tasks = set()
        self.views = set()
        self.restore = asyncio.create_task(self.resume())

    async def cog_unload(self):
        tasks = [self.restore, *self.tasks.values(), *self.gift_cleanup_tasks.values()]
        for task in tasks:
            task.cancel()
        for view in self.views:
            view.stop()
        # Finish recording gifts that were already posted before the cog reloads.
        await asyncio.gather(*tasks, *self.gift_record_tasks, return_exceptions=True)

    async def red_delete_data_for_user(self, *, requester: str, user_id: int) -> None:
        """Remove the user's saved gift scores from all guilds."""
        for guild_id, members in (await self.config.all_members()).items():
            if user_id in members:
                member = self.config.member_from_ids(guild_id, user_id)
                async with member.score.get_lock():
                    await member.clear()

    async def resume(self):
        await self.bot.wait_until_ready()
        for message_id, record in (await self.config.pending_gifts()).items():
            channel = self.bot.get_partial_messageable(record['channel_id'])
            message = channel.get_partial_message(int(message_id))
            self.schedule_gift_cleanup(message, record['expires_at'])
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

    def thumbnail_path(self, guild):
        return self.thumbnail_dir / f'gift-thumbnail-{guild.id}.zip'

    def gift_thumbnail(self, channel):
        guild = channel.guild
        if not channel.permissions_for(guild.me).attach_files:
            return None

        try:
            with ZipFile(self.thumbnail_path(guild)) as archive:
                images = archive.infolist()
                if not images:
                    return None
                image = random.choice(images)
                if image.file_size > THUMBNAIL_LIMIT:
                    return None
                data = archive.read(image)
        except FileNotFoundError:
            return None
        except (BadZipFile, OSError):
            log.warning('Could not read HolidayHunt thumbnails in guild %s.', guild.id, exc_info=True)
            return None

        extension = thumbnail_extension(data)
        if extension is None:
            return None
        return f'{GIFT_THUMBNAIL_NAME}.{extension}', data

    async def drop(self, channel, *, actor=None):
        settings = await self.config.guild(channel.guild).all()
        name = settings['gift_name']
        emoji = self.resolve_gift_emoji(channel.guild, settings['gift_emoji']) or DEFAULT_GIFT_EMOJI
        self.views = {v for v in self.views if not v.is_finished()}
        view = Gift(self, name, emoji)
        embed = discord.Embed(
            title=f'{emoji} {settings["gift_sender"]} Dropped a {name}!',
            description=settings['gift_message'],
            color=0xB22222,
        )
        embed.set_footer(text='Ho Ho Homo • The Gayborhood')
        art = self.art(embed, 'gift_drop.gif')
        view.thumbnail = self.gift_thumbnail(channel)
        thumbnail = attach_thumbnail(embed, view.thumbnail)
        files = [file for file in (art, thumbnail) if file is not None]
        kwargs = {'files': files} if files else {}
        message = await channel.send(embed=embed, view=view, silent=True, **kwargs)
        self.views.add(view)
        expires_at = message.created_at.timestamp() + GIFT_LIFETIME
        guild_id = channel.guild.id
        source = f'Manual drop by {actor.mention}' if actor is not None else 'Automatic drop'
        log_content = f'**Gift dropped** in <#{channel.id}>. {source}'
        record_task = asyncio.create_task(self.record_gift(message, guild_id, expires_at, log_content))
        self.gift_record_tasks.add(record_task)
        record_task.add_done_callback(self.gift_record_tasks.discard)
        self.schedule_gift_cleanup(message, expires_at, view=view, record_task=record_task)
        await asyncio.shield(record_task)

    async def record_gift(self, message, guild_id, expires_at, log_content):
        key = str(message.id)
        try:
            async with self.config.pending_gifts() as pending:
                pending[key] = {
                    'channel_id': message.channel.id, 'guild_id': guild_id, 'expires_at': expires_at,
                }
            entry = await self.send_gift_log(guild_id, f'{log_content} · [View gift]({message.jump_url})')
            if entry is not None:
                async with self.config.pending_gifts() as pending:
                    pending[key]['log_entry'] = {
                        'channel_id': entry.channel.id, 'message_id': entry.id, 'content': log_content,
                    }
        except Exception:
            log.exception('Could not save cleanup record for gift message %s.', message.id)

    def schedule_gift_cleanup(self, message, expires_at, *, view=None, record_task=None):
        if message.id not in self.gift_cleanup_tasks:
            self.gift_cleanup_tasks[message.id] = asyncio.create_task(
                self.cleanup_gift(message, expires_at, view=view, record_task=record_task)
            )

    async def cleanup_gift(self, message, expires_at, *, view, record_task):
        try:
            if view is None:
                await asyncio.sleep(max(0, expires_at - time.time()))
            else:
                remaining = max(0, expires_at - time.time())
                try:
                    await asyncio.wait_for(view.claim_finished.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    pass
                else:
                    expires_at = message.created_at.timestamp() + CLAIMED_LIFETIME
                    if record_task is not None:
                        await asyncio.shield(record_task)
                    async with self.config.pending_gifts() as pending:
                        record = pending.get(str(message.id))
                        if record is not None:
                            record['expires_at'] = expires_at
                    await asyncio.sleep(max(0, expires_at - time.time()))
                await view.close_for_expiry()
            while True:
                try:
                    await message.delete()
                except discord.NotFound:
                    break
                except (discord.HTTPException, OSError):
                    log.warning('Could not delete expired gift message %s. Will retry.', message.id, exc_info=True)
                    await asyncio.sleep(GIFT_CLEANUP_RETRY)
                else:
                    break

            if record_task is not None:
                await asyncio.shield(record_task)
            key = str(message.id)
            record = (await self.config.pending_gifts()).get(key, {})
            entry = record.get('log_entry')
            if entry is not None:
                channel = self.bot.get_partial_messageable(entry['channel_id'])
                log_message = channel.get_partial_message(entry['message_id'])
                try:
                    await log_message.edit(
                        content=f'🎁 {entry["content"]} · **Expired (deleted)**',
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.NotFound:
                    pass
                except discord.HTTPException:
                    log.warning('Could not update expired gift log for message %s.', message.id, exc_info=True)
            async with self.config.pending_gifts() as pending:
                pending.pop(key, None)
        finally:
            self.gift_cleanup_tasks.pop(message.id, None)

    @staticmethod
    def resolve_gift_emoji(guild, value):
        emoji = discord.PartialEmoji.from_str(value)
        if emoji.id is not None:
            available = discord.utils.get(guild.emojis, id=emoji.id)
            return available if available is not None and available.is_usable() else None
        # Keep Unicode short enough for a button label and accept joined emoji,
        # flags, skin tones, and keycaps alongside ordinary emoji symbols.
        if not 1 <= len(value.encode('utf-16-le')) // 2 <= 20:
            return None
        if re.fullmatch(r'[#*0-9]\ufe0f?\u20e3', value):
            return value
        categories = [unicodedata.category(char) for char in value]
        if categories[0] == 'So' and all(
            category in {'So', 'Sk'}
            or char in '\ufe0f\ufe0e\u200d'
            or '\U000e0020' <= char <= '\U000e007f'
            for char, category in zip(value, categories)
        ):
            return value
        return None

    async def set_appearance(self, guild, *, name=None, emoji=None, sender=None, message=None):
        changes = {}
        for key, label, value, default, limit in (
            ('gift_name', 'gift name', name, DEFAULT_GIFT_NAME, GIFT_NAME_LIMIT),
            ('gift_sender', 'sender name', sender, DEFAULT_GIFT_SENDER, GIFT_SENDER_LIMIT),
        ):
            if value is not None:
                value = value.strip() or default
                if not value.isprintable() or len(value.encode('utf-16-le')) // 2 > limit:
                    return f'Use a single-line {label} of at most {limit} characters.'
                changes[key] = value
        if emoji is not None:
            emoji = emoji.strip() or DEFAULT_GIFT_EMOJI
            resolved = self.resolve_gift_emoji(guild, emoji) if len(emoji) <= GIFT_EMOJI_LIMIT else None
            if resolved is None:
                return 'Use a Unicode emoji or a custom emoji from this server that the bot can use.'
            changes['gift_emoji'] = str(resolved)
        if message is not None:
            message = message.strip() or DEFAULT_GIFT_MESSAGE
            if len(message.encode('utf-16-le')) // 2 > GIFT_MESSAGE_LIMIT:
                return f'Use a drop message of at most {GIFT_MESSAGE_LIMIT} characters.'
            changes['gift_message'] = message
        async with self.config.guild(guild).all() as settings:
            settings.update(changes)
        return None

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
    def can_send_in(channel, permissions):
        can_send = (
            permissions.send_messages_in_threads
            if isinstance(channel, discord.Thread)
            else permissions.send_messages
        )
        return permissions.view_channel and can_send

    def can_drop_in(self, channel, bot_member):
        if not isinstance(channel, discord.abc.Messageable):
            return False
        permissions = channel.permissions_for(bot_member)
        return (
            self.can_send_in(channel, permissions)
            and permissions.embed_links
            and (permissions.attach_files or not (ASSETS / 'gift_drop.gif').is_file())
        )

    async def configure_log_channel(self, guild, channel_id):
        if channel_id:
            try:
                channel = await self.resolve_drop_channel(guild, channel_id)
            except (discord.HTTPException, discord.InvalidData):
                return f'I could not access <#{channel_id}>.'
            if not isinstance(channel, discord.abc.Messageable) or not self.can_send_in(
                channel, channel.permissions_for(guild.me)
            ):
                return f'I need permission to view and send messages in <#{channel_id}>.'
        async with self.config.guild(guild).all() as settings:
            settings['log_channel'] = channel_id
        return f'HolidayHunt logs will go to <#{channel_id}>.' if channel_id else 'HolidayHunt logging is off.'

    async def send_gift_log(self, guild_id, content):
        try:
            channel_id = await self.config.guild_from_id(guild_id).log_channel()
            if channel_id:
                channel = self.bot.get_partial_messageable(channel_id)
                return await channel.send(
                    f'🎁 {content}', allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True,
                )
        except Exception:
            log.warning('Could not send a HolidayHunt log in guild %s.', guild_id, exc_info=True)

    @commands.hybrid_group(name='holiday')
    @commands.guild_only()
    @discord.app_commands.guild_only()
    async def holiday(self, ctx: commands.Context):
        """Holiday gift hunt commands."""

    @holiday.command(name='addchannel', with_app_command=False)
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
        return added

    @holiday.command(name='removechannel', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def remove_channel(self, ctx, channel: str):
        """Remove a drop channel by mention or channel ID."""
        match = re.fullmatch(r'(?:<#([0-9]{1,20})>|([0-9]{1,20}))', channel)
        if match is None:
            await ctx.send('Provide a channel mention or channel ID.')
            return
        channel_id = int(match[1] or match[2])
        count, stopped = await self.remove_drop_channels(ctx.guild, {channel_id}, actor=ctx.author)
        if count:
            message = f'Removed <#{channel_id}> from the automatic drop list.'
            if stopped:
                message += ' Automatic drops are now off.'
        else:
            message = 'That channel is not on the automatic drop list.'
        await ctx.send(message)

    async def remove_drop_channels(self, guild, to_remove, *, actor):
        async with self.config.guild(guild).all() as settings:
            channel_ids = self.drop_channel_ids(settings)
            remaining = [channel_id for channel_id in channel_ids if channel_id not in to_remove]
            removed = len(channel_ids) - len(remaining)
            stopped = bool(removed and not remaining)
            was_enabled = settings['enabled']
            if removed:
                settings['channels'] = remaining
                settings['channel'] = 0
            if stopped:
                settings['enabled'] = False
        if stopped:
            self.cancel_loop(guild)
            if was_enabled:
                await self.send_gift_log(
                    guild.id, f'**Automatic drops stopped** when {actor.mention} removed the last drop channel.'
                )
        return removed, stopped

    @holiday.command(name='panel', with_app_command=False, aliases=['settingspanel'])
    @commands.admin_or_permissions(administrator=True)
    async def panel(self, ctx):
        """Open the interactive settings panel for HolidayHunt."""
        settings = await self.config.guild(ctx.guild).all()
        view = HolidayHuntPanel(self)
        self.views = {active for active in self.views if not active.is_finished()}
        self.views.add(view)
        try:
            view.message = await ctx.send(
                self.settings_text(settings), view=view, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            view.stop()
            self.views.discard(view)
            raise

    @holiday.command(name='settings', with_app_command=False, aliases=['channels'])
    @commands.admin_or_permissions(administrator=True)
    async def show_settings(self, ctx):
        """Show automatic drop channels, status, and interval."""
        settings = await self.config.guild(ctx.guild).all()
        for page in pagify(self.settings_text(settings, channel_limit=None)):
            await ctx.send(page, allowed_mentions=discord.AllowedMentions.none())

    def settings_text(self, settings, *, channel_limit=30):
        status = 'on' if settings['enabled'] else 'off'
        log_channel = f'<#{settings["log_channel"]}>' if settings['log_channel'] else 'Off'
        channel_ids = self.drop_channel_ids(settings)
        channels = '\n'.join(
            f'- <#{channel_id}> (`{channel_id}`)' for channel_id in channel_ids[:channel_limit]
        ) or 'No drop channels configured.'
        if channel_limit is not None and len(channel_ids) > channel_limit:
            channels += f'\n…and {len(channel_ids) - channel_limit} more. Use `holiday settings` for the full list.'
        gift_name = discord.utils.escape_markdown(settings['gift_name'])
        gifting = settings['gifting']
        return (
            '**HolidayHunt settings**\n'
            f'Automatic drops are **{status}**. '
            f'The interval is **{settings["minimum"]}–{settings["maximum"]} seconds**.\n'
            f'Logging channel: {log_channel}\n'
            f'Point gifting: **{"on" if gifting["enabled"] else "off"}** · {gifting["limit"]} points total per sender\n'
            f'Gift appearance: {settings["gift_emoji"]} {gift_name}\n\n'
            f'**Drop channels**\n{channels}'
        )

    @holiday.command(name='logchannel', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def set_log_channel(self, ctx, channel: discord.TextChannel | discord.Thread):
        """Set the channel that receives HolidayHunt logs."""
        await ctx.send(await self.configure_log_channel(ctx.guild, channel.id))

    @holiday.command(name='nologchannel', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def disable_log_channel(self, ctx):
        """Turn off HolidayHunt logs for this server."""
        await ctx.send(await self.configure_log_channel(ctx.guild, 0))

    @holiday.command(name='thumbnail', with_app_command=False)
    @commands.guild_only()
    @commands.admin_or_permissions(administrator=True)
    async def thumbnail(self, ctx, action: str = ''):
        """Attach images for gift drop thumbnails, or use clear."""
        path = self.thumbnail_path(ctx.guild)
        attachments = ctx.message.attachments
        command = f'{ctx.clean_prefix}holiday thumbnail'
        if action.casefold() == 'clear' and not attachments:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                await ctx.send('I could not remove the saved thumbnails.')
                return
            await ctx.send('HolidayHunt drop thumbnails cleared.')
            return
        if action:
            await ctx.send(f'Attach images to `{command}` or use `{command} clear`.')
            return
        if not attachments:
            status = 'set' if path.is_file() else 'not set'
            await ctx.send(f'HolidayHunt drop thumbnails are {status}. Attach images to `{command}` to replace the current set.')
            return

        images = []
        for index, attachment in enumerate(attachments, 1):
            if attachment.size > THUMBNAIL_LIMIT:
                await ctx.send(f'Image {index} is too large. Use images no larger than 512 KiB each.')
                return
            try:
                data = await attachment.read()
            except (discord.HTTPException, OSError):
                await ctx.send(f'I could not download image {index}. Try uploading the batch again.')
                return
            extension = thumbnail_extension(data)
            if len(data) > THUMBNAIL_LIMIT or extension is None:
                await ctx.send(f'Image {index} must be a PNG, JPEG, GIF, or WebP no larger than 512 KiB.')
                return
            images.append((f'{index}.{extension}', data))

        try:
            with TemporaryDirectory(dir=self.thumbnail_dir) as directory:
                temporary_path = Path(directory) / path.name
                with ZipFile(temporary_path, 'w') as archive:
                    for filename, data in images:
                        archive.writestr(filename, data)
                temporary_path.replace(path)
        except OSError:
            await ctx.send('I could not save the thumbnails. Try again later.')
            return
        await ctx.send(f'Saved {len(images)} HolidayHunt drop thumbnail(s).')

    @holiday.command(name='appearance', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def set_gift_appearance(self, ctx, emoji: str, *, name: str):
        """Set the emoji and name used for new gifts."""
        error = await self.set_appearance(ctx.guild, name=name, emoji=emoji)
        await ctx.send(error or 'Gift appearance updated for new drops.')

    @holiday.command(name='droptext', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def set_drop_text(self, ctx, sender: str, *, message: str):
        """Set the sender name and message shown on new drops."""
        error = await self.set_appearance(ctx.guild, sender=sender, message=message)
        await ctx.send(error or 'Sender and message updated for new drops.')

    @holiday.command(name='resetappearance', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def reset_gift_appearance(self, ctx):
        """Restore the default gift name, emoji, sender, and drop message."""
        await self.set_appearance(ctx.guild, name='', emoji='', sender='', message='')
        await ctx.send('New gifts will use the default appearance.')

    @holiday.command(name='start', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def start(self, ctx):
        """Start automatic gifts using the configured channel list."""
        if not await self.start_drops(ctx.guild, actor=ctx.author):
            await ctx.send(f'Add a drop channel first with `{ctx.clean_prefix}holiday addchannel #channel`.')
            return
        await ctx.send('🎅 Ho Ho Homo is officially underway!')

    async def start_drops(self, guild, *, actor):
        async with self.config.guild(guild).all() as settings:
            if not self.drop_channel_ids(settings):
                return False
            was_enabled = settings['enabled']
            settings['enabled'] = True
        self.launch(guild)
        if not was_enabled:
            await self.send_gift_log(guild.id, f'**Automatic drops started** by {actor.mention}.')
        return True

    def cancel_loop(self, guild):
        task = self.tasks.pop(guild.id, None)
        if task:
            task.cancel()

    @holiday.command(name='stop', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def stop(self, ctx):
        """Stop automatic gifts in all configured channels."""
        await self.stop_drops(ctx.guild, actor=ctx.author)
        await ctx.send('Automatic gift drops stopped. Existing gifts may still be claimed until expiry.')

    async def stop_drops(self, guild, *, actor):
        async with self.config.guild(guild).all() as settings:
            was_enabled = settings['enabled']
            settings['enabled'] = False
        self.cancel_loop(guild)
        if was_enabled:
            await self.send_gift_log(guild.id, f'**Automatic drops stopped** by {actor.mention}.')

    @holiday.command(name='drop', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def manual_drop(self, ctx, channel: discord.TextChannel | discord.Thread | None = None):
        """Drop one gift here or in the specified channel or thread."""
        channel = channel or ctx.channel
        if not self.can_drop_in(channel, ctx.me):
            await ctx.send(f'I need permission to view {channel.mention} and send gift embeds and any configured artwork there.')
            return
        await self.drop(channel, actor=ctx.author)

    @holiday.command(name='storm', with_app_command=False)
    @commands.guild_only()
    @commands.admin_or_permissions(administrator=True)
    async def storm(self, ctx, channel: discord.TextChannel | discord.Thread, number: int = 10):
        """Drop multiple gifts in a channel or thread. Defaults to 10."""
        if number < 1:
            await ctx.send('Enter a positive number of drops.')
            return
        if not self.can_drop_in(channel, ctx.me):
            await ctx.send(f'I need permission to view {channel.mention} and send gift embeds and any configured artwork there.')
            return

        for posted in range(number):
            try:
                await self.drop(channel, actor=ctx.author)
            except (discord.HTTPException, OSError):
                log.warning('Could not finish storm in channel %s.', channel.id, exc_info=True)
                await ctx.send(f'The storm stopped after {posted} of {number} drops in {channel.mention}.')
                return

        await ctx.send(f'Posted {number} gift drop(s) in {channel.mention}.', silent=True)

    @holiday.command(name='interval', with_app_command=False)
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

    async def configure_gifting(self, guild, *, enabled=None, limit=None):
        async with self.config.guild(guild).gifting() as settings:
            if limit is not None:
                if limit < 1:
                    return 'Enter a positive total gift limit.'
                settings['limit'] = limit
                return f'Each member can gift up to {limit} points in total, including previous gifts.'
            if enabled is None:
                enabled = not settings['enabled']
            if enabled and not settings['limit']:
                return 'Set a positive point gift limit before enabling gifting.'
            settings['enabled'] = enabled
            return 'Point gifting enabled.' if enabled else 'Point gifting disabled.'

    @holiday.command(name='giftlimit', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def gift_limit(self, ctx, limit: int):
        """Set the cumulative number of points each member can send in this server."""
        await ctx.send(await self.configure_gifting(ctx.guild, limit=limit))

    @holiday.command(name='gifting', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def gifting(self, ctx, enabled: bool):
        """Turn point gifting on or off without resetting totals."""
        await ctx.send(await self.configure_gifting(ctx.guild, enabled=enabled))

    async def transfer_points(self, sender, recipient, amount):
        if amount <= 0:
            return 'Enter a positive number of points.'
        if recipient.bot or sender.id == recipient.id or sender.guild != recipient.guild:
            return 'Choose another player in this server.'
        gifting = self.config.guild(sender.guild).gifting
        source = self.config.member(sender).score
        destination = self.config.member(recipient).score
        # Serialize transfers and settings changes per guild. Claims and combat use these score locks.
        async with gifting.get_lock():
            settings = await gifting()
            if not settings['enabled']:
                return 'Point gifting is disabled in this server.'
            async with source.get_lock(), destination.get_lock():
                before = await source()
                sent = before.get('points_sent', 0)
                remaining = max(0, settings['limit'] - sent)
                if amount > remaining:
                    return f'You can gift up to {remaining} more points in this server.'
                if amount > before['points']:
                    return f'You only have {before["points"]} points.'
                received = await destination()
                await source.set({**before, 'points': before['points'] - amount, 'points_sent': sent + amount})
                try:
                    await destination.set({**received, 'points': received['points'] + amount})
                except (Exception, asyncio.CancelledError):
                    await source.set(before)
                    raise
        await self.send_gift_log(
            sender.guild.id, f'**Points gifted** · {sender.mention} → {recipient.mention} · {amount} points',
        )
        return remaining - amount

    @holiday.command(name='gift')
    async def gift(self, ctx: commands.Context, recipient: discord.Member, amount: int):
        """Give another member points from your HolidayHunt balance."""
        if ctx.interaction is not None:
            await ctx.defer(ephemeral=True)
        result = await self.transfer_points(ctx.author, recipient, amount)
        if isinstance(result, str):
            return await ctx.send(result, ephemeral=ctx.interaction is not None)
        if ctx.interaction is not None:
            # Complete the private deferred response before posting a public follow-up.
            await ctx.interaction.edit_original_response(content=f'Remaining gift allowance: **{result} points**.')
        await ctx.send(
            f'🎁 {ctx.author.mention} gifted **{amount} points** to {recipient.mention}!',
            ephemeral=False, allowed_mentions=discord.AllowedMentions.none(),
        )

    @holiday.command(name='pointsadd', with_app_command=False)
    @commands.mod()
    async def points_add(self, ctx, member: discord.Member, amount: int):
        """Add points to a member's HolidayHunt balance."""
        await self.adjust_points(ctx, member, amount, remove=False)

    @holiday.command(name='pointsremove', with_app_command=False)
    @commands.mod()
    async def points_remove(self, ctx, member: discord.Member, amount: int):
        """Remove points from a member without taking their balance below zero."""
        await self.adjust_points(ctx, member, amount, remove=True)

    async def adjust_points(self, ctx, member, amount, *, remove):
        if amount <= 0:
            return await ctx.send('Enter a positive number of points.')
        change = -amount if remove else amount
        async with self.config.member(member).score() as score:
            before = score['points']
            after = before + change
            if after >= 0:
                score['points'] = after
        if after < 0:
            return await ctx.send(f'No points removed. This member has only {before} points.')
        message = f'{member.mention} · **{change:+d} points** · {before} → {after}'
        await self.send_gift_log(ctx.guild.id, f'**Points adjusted** by {ctx.author.mention} · {message}')
        await ctx.send(message, allowed_mentions=discord.AllowedMentions.none())

    @holiday.command(name='points')
    async def points(self, ctx: commands.Context):
        """Show your HolidayHunt points and presents."""
        private = ctx.interaction is not None
        if private:
            await ctx.defer(ephemeral=True)
        score = await self.config.member(ctx.author).score()
        message = f"🎁 {ctx.author.mention}: **{score['points']} points**, {score['gifts']} presents."
        if private:
            settings = await self.config.guild(ctx.guild).gifting()
            if settings['enabled']:
                remaining = max(0, settings['limit'] - score.get('points_sent', 0))
                message += f'\nRemaining gift allowance: **{remaining} points**.'
        await ctx.send(message, ephemeral=private)

    @holiday.command(name='exportpoints', aliases=['export'], with_app_command=False)
    @commands.guild_only()
    @commands.admin_or_permissions(administrator=True)
    async def export_points(self, ctx):
        """Download this server's HolidayHunt scores as a CSV."""
        members = await self.config.all_members(ctx.guild)
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow(('user_id', 'points', 'presents'))
        for user_id, member in sorted(members.items()):
            score = member['score']
            writer.writerow((user_id, score['points'], score['gifts']))
        await ctx.send(file=discord.File(
            io.BytesIO(output.getvalue().encode('utf-8')), filename='holidayhunt-points.csv',
        ))

    @holiday.command(name='leaderboard')
    async def leaderboard(self, ctx: commands.Context, count: int = 10):
        """Show the top HolidayHunt players. Choose 1–100 entries (default 10)."""
        private = ctx.interaction is not None
        if not 1 <= count <= 100:
            return await ctx.send('Choose between 1 and 100 entries.', ephemeral=private)
        if private:
            await ctx.defer(ephemeral=True)
        members = await self.config.all_members(ctx.guild)
        rows = sorted(members.items(), key=lambda row: (row[1]['score']['points'], row[1]['score']['gifts']), reverse=True)
        lines = [
            f'{i}. <@{uid}> — **{data["score"]["points"]} points**'
            for i, (uid, data) in enumerate(rows[:count], 1) if data['score']['points'] > 0
        ]
        rankings = '\n'.join(lines) or 'No gifts collected yet!'
        for index, page in enumerate(pagify(rankings, page_length=4000)):
            embed = discord.Embed(title="🏆 Santa's Nice List", description=page, color=0xFFD700)
            file = self.art(embed, 'leaderboard.png') if index == 0 else None
            await ctx.send(
                embed=embed, ephemeral=private, allowed_mentions=discord.AllowedMentions.none(),
                **({'file': file} if file else {}),
            )
