import asyncio
import io
import logging
import time
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
import discord
from redbot.core import commands, Config
from redbot.core.data_manager import cog_data_path
from redbot.core.utils.chat_formatting import pagify


THUMBNAIL_LIMIT = 512 * 1024
log = logging.getLogger(__name__)


def thumbnail_extension(data):
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'webp'
    return None


class SleighMailPanel(discord.ui.View):
    """Server settings for letter delivery and staff review."""

    def __init__(self, cog):
        super().__init__(timeout=300)
        self.cog = cog
        self.message = None

    async def interaction_check(self, interaction):
        if await self.cog.can_manage(interaction):
            return True
        await interaction.response.send_message(
            'Only staff with access to Sleigh Mail settings can use this panel.', ephemeral=True,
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
        await interaction.edit_original_response(content=await self.cog.settings_text(interaction.guild))
        if feedback:
            await interaction.followup.send(feedback, ephemeral=True)

    async def set_channel(self, interaction, setting):
        values = (interaction.data or {}).get('values', [])
        channel = interaction.guild.get_channel(int(values[0])) if values else None
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message('Select an available text channel.', ephemeral=True)
            return
        await interaction.response.defer()
        await self.cog.set_channels(interaction.guild, **{setting: channel})
        label = 'Inbox' if setting == 'inbox' else 'Staff review'
        await self.refresh(interaction, f'{label} channel set to {channel.mention}.')

    @discord.ui.select(
        cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder='Set delivery inbox', row=0,
    )
    async def select_inbox(self, interaction, _select):
        await self.set_channel(interaction, 'inbox')

    @discord.ui.select(
        cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder='Set staff review channel', row=1,
    )
    async def select_review(self, interaction, _select):
        await self.set_channel(interaction, 'review')

    @discord.ui.button(label='Open Submissions', style=discord.ButtonStyle.success, row=2)
    async def open_mail(self, interaction, _button):
        await interaction.response.defer()
        await self.refresh(interaction, await self.cog.set_submissions(interaction.guild, enabled=True))

    @discord.ui.button(label='Close Submissions', style=discord.ButtonStyle.danger, row=2)
    async def close_mail(self, interaction, _button):
        await interaction.response.defer()
        await self.refresh(interaction, await self.cog.set_submissions(interaction.guild, enabled=False))

    @discord.ui.button(label='Refresh', style=discord.ButtonStyle.secondary, row=2)
    async def reload_settings(self, interaction, _button):
        await interaction.response.defer()
        await self.refresh(interaction)

    @discord.ui.button(label='Toggle Staff Approval', style=discord.ButtonStyle.secondary, row=2)
    async def toggle_approval(self, interaction, _button):
        await interaction.response.defer()
        required = await self.cog.set_approval(interaction.guild)
        await self.refresh(interaction, self.cog.approval_text(required))

    @discord.ui.button(label='Toggle Logging', style=discord.ButtonStyle.secondary, row=2)
    async def toggle_logging(self, interaction, _button):
        await interaction.response.defer()
        enabled = await self.cog.set_logging(interaction.guild)
        await self.refresh(interaction, self.cog.logging_text(enabled))


class LetterActions(discord.ui.View):
    """Persistent recipient controls for delivered letters."""

    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label='Report Message', custom_id='sleighmail:report', style=discord.ButtonStyle.success)
    async def report(self, interaction, _button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await self.cog.handle_letter_action(interaction, block=False)
        await interaction.edit_original_response(content=result)

    @discord.ui.button(label='Block Sender', custom_id='sleighmail:block', style=discord.ButtonStyle.danger)
    async def block(self, interaction, _button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await self.cog.handle_letter_action(interaction, block=True)
        await interaction.edit_original_response(content=result)


class StaffReviewActions(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    async def interaction_check(self, interaction):
        if await self.cog.can_manage(interaction):
            return True
        await interaction.response.send_message('Only Sleigh Mail staff can use this control.', ephemeral=True)
        return False

    @discord.ui.button(label='View Letter', custom_id='sleighmail:review', style=discord.ButtonStyle.secondary)
    async def review_letter(self, interaction, _button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.show_review_letter(interaction)

    @discord.ui.button(label='View Reports', custom_id='sleighmail:reports', style=discord.ButtonStyle.secondary)
    async def view_reports(self, interaction, _button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        settings = self.cog.config.guild(interaction.guild)
        if interaction.channel_id != await settings.review():
            await interaction.edit_original_response(content='Use the configured review channel.')
            return
        first, *rest = await self.cog.report_pages(settings)
        await interaction.edit_original_response(content=first)
        for page in rest:
            await interaction.followup.send(page, ephemeral=True)


class LetterModal(discord.ui.Modal, title='Write a Secret Santa letter'):
    letter = discord.ui.TextInput(label='Your holiday message', style=discord.TextStyle.paragraph, max_length=1500)

    def __init__(self, cog, recipient):
        super().__init__(timeout=300)
        self.cog = cog
        self.recipient = recipient

    async def on_submit(self, interaction):
        await self.cog.submit_letter(interaction, self.recipient, str(self.letter))


class SleighMail(commands.Cog):
    """Anonymous holiday letters with private staff approval."""

    def __init__(self, bot):
        self.bot = bot
        self.thumbnail_dir = cog_data_path(self)
        self.config = Config.get_conf(self, identifier=726381940125, force_registration=True)
        self.config.register_guild(
            inbox=None, review=None, enabled=False, require_approval=True, logging_enabled=False,
            pending={}, cooldowns={}, delivered={}, blocked={},
        )
        self.lock = asyncio.Lock()
        self.panels = set()
        self.letter_actions = LetterActions(self)
        # Render the buttons without registering a separate view for every letter.
        self.letter_buttons = LetterActions(self)
        self.letter_buttons.stop()
        self.staff_actions = StaffReviewActions(self)
        self.review_button = StaffReviewActions(self)
        self.review_button.remove_item(self.review_button.view_reports)
        self.review_button.stop()
        self.reports_button = StaffReviewActions(self)
        self.reports_button.remove_item(self.reports_button.review_letter)
        self.reports_button.stop()

    async def cog_load(self):
        self.bot.add_view(self.letter_actions)
        self.bot.add_view(self.staff_actions)

    def cog_unload(self):
        self.letter_actions.stop()
        self.staff_actions.stop()
        for panel in self.panels:
            panel.stop()

    async def can_manage(self, interaction):
        guild, user = interaction.guild, interaction.user
        return (
            guild is not None
            and isinstance(user, discord.Member)
            and not await self.bot.cog_disabled_in_guild(self, guild)
            and (
                user.guild_permissions.manage_guild
                or user.guild_permissions.administrator
                or await self.bot.is_owner(user)
                or await self.bot.is_admin(user)
            )
        )

    @commands.hybrid_command(name='secretsanta')
    @commands.guild_only()
    async def secretsanta(self, ctx: commands.Context, recipient: discord.Member):
        """Send a holiday letter using the slash command."""
        if not ctx.interaction:
            await ctx.send('Use /secretsanta to write privately.')
            return
        if recipient.bot or recipient.id == ctx.author.id:
            await ctx.interaction.response.send_message('Choose another human member.', ephemeral=True)
            return
        if not await self.config.guild(ctx.guild).enabled():
            await ctx.interaction.response.send_message('Sleigh Mail is closed.', ephemeral=True)
            return
        await ctx.interaction.response.send_modal(LetterModal(self, recipient))

    async def submit_letter(self, interaction, recipient, message):
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        if not guild or not message.strip():
            await interaction.followup.send('Invalid letter.', ephemeral=True)
            return
        async with self.lock:
            settings = self.config.guild(guild)
            data = await settings.all()
            review = guild.get_channel(data['review'] or 0)
            inbox = guild.get_channel(data['inbox'] or 0)
            if not data['enabled'] or not isinstance(review, discord.TextChannel) or not isinstance(inbox, discord.TextChannel):
                await interaction.followup.send('Mail is unavailable. Contact staff.', ephemeral=True)
                return
            now = time.time()
            sender = str(interaction.user.id)
            if now - data['cooldowns'].get(sender, 0) < 120:
                await interaction.followup.send('Please wait two minutes between letters.', ephemeral=True)
                return
            if self.sender_blocked(data, recipient.id, interaction.user.id):
                await interaction.followup.send('This letter could not be delivered.', ephemeral=True)
                return
            if not data['require_approval']:
                try:
                    await self.deliver_letter(guild, settings, inbox, recipient, interaction.user.id, message)
                except discord.HTTPException:
                    await interaction.followup.send('Delivery failed. Please try later.', ephemeral=True)
                    return
                async with settings.cooldowns() as cooldowns:
                    cooldowns[sender] = now
                await self.log_activity(
                    guild, 'A letter was delivered directly.', sender_id=interaction.user.id, letter=message,
                )
                await interaction.followup.send('Your letter was delivered anonymously.', ephemeral=True)
                return
            if len(data['pending']) >= 200:
                await interaction.followup.send('The mail queue is full.', ephemeral=True)
                return
            key = secrets.token_hex(6)
            record = dict(sender=interaction.user.id, recipient=recipient.id, message=message, created=now)
            async with settings.pending() as pending:
                pending[key] = record
            try:
                notice = await review.send(
                    f'Sleigh Mail letter `{key}` is awaiting staff review.',
                    view=self.review_button, allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                async with settings.pending() as pending:
                    pending.pop(key, None)
                await interaction.followup.send('Delivery failed. Please try later.', ephemeral=True)
                return
            async with settings.pending() as pending:
                pending[key]['review_message'] = notice.id
            async with settings.cooldowns() as cooldowns:
                cooldowns[sender] = now
            await interaction.followup.send('Your letter is awaiting staff approval. Your identity is visible to authorized staff only.', ephemeral=True)

    async def show_review_letter(self, interaction):
        settings = self.config.guild(interaction.guild)
        if interaction.channel_id != await settings.review():
            await interaction.edit_original_response(content='Use the configured review channel.')
            return
        for key, record in (await settings.pending()).items():
            if record.get('review_message') == interaction.message.id:
                embed = discord.Embed(
                    title=f'Letter {key} — staff review', description=record['message'], color=0xA83246,
                )
                embed.add_field(name='Sender', value=f'<@{record["sender"]}>', inline=False)
                embed.add_field(name='Recipient', value=f'<@{record["recipient"]}>', inline=False)
                embed.set_footer(text=f'Use sleighmail approve {key} or sleighmail reject {key} with your bot prefix.')
                await interaction.edit_original_response(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                return
        await interaction.edit_original_response(content='This letter is no longer pending.')

    @commands.group(name='sleighmail')
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def sleighmail(self, ctx):
        """Configure and moderate Sleigh Mail."""

    @sleighmail.command(name='panel', aliases=['settingspanel'])
    async def panel(self, ctx):
        """Open the interactive Sleigh Mail settings panel."""
        content = await self.settings_text(ctx.guild)
        view = SleighMailPanel(self)
        self.panels.add(view)
        try:
            view.message = await ctx.send(content, view=view)
        except discord.HTTPException:
            view.stop()
            self.panels.discard(view)
            raise

    async def settings_text(self, guild):
        settings = self.config.guild(guild)
        enabled, inbox, review, require_approval, logging_enabled = await asyncio.gather(
            settings.enabled(), settings.inbox(), settings.review(), settings.require_approval(),
            settings.logging_enabled(),
        )
        status = 'Open' if enabled else 'Closed'
        inbox_text = f'<#{inbox}>' if inbox else 'Not configured'
        review_text = f'<#{review}>' if review else 'Not configured'
        return (
            '**Sleigh Mail settings**\n'
            f'**Submissions** {status}\n'
            f'**Staff approval** {"Required" if require_approval else "Off"}\n'
            f'**Activity logging** {"On" if logging_enabled else "Off"}\n'
            f'**Delivery inbox** {inbox_text}\n'
            f'**Staff review** {review_text}'
        )

    @sleighmail.command(name='approval')
    async def approval(self, ctx, enabled: bool):
        """Turn staff approval for new letters on or off."""
        required = await self.set_approval(ctx.guild, enabled)
        await ctx.send(self.approval_text(required))

    async def set_approval(self, guild, enabled=None):
        async with self.lock, self.config.guild(guild).all() as settings:
            previous = settings['require_approval']
            required = not previous if enabled is None else enabled
            settings['require_approval'] = required
        if required != previous:
            status = 'required' if required else 'off'
            await self.log_activity(guild, f'Staff approval is now {status}.')
        return required

    @staticmethod
    def approval_text(required):
        if required:
            return 'Staff approval is required for new letters.'
        return 'New letters will be delivered directly. Letters already pending still need review.'

    @sleighmail.command(name='logging')
    async def activity_logging(self, ctx, enabled: bool):
        """Turn activity logging in the staff review channel on or off."""
        enabled = await self.set_logging(ctx.guild, enabled)
        await ctx.send(self.logging_text(enabled))

    async def set_logging(self, guild, enabled=None):
        async with self.lock, self.config.guild(guild).all() as settings:
            active = not settings['logging_enabled'] if enabled is None else enabled
            settings['logging_enabled'] = active
        return active

    @staticmethod
    def logging_text(enabled):
        if enabled:
            return 'Activity logging is on. Sender and letter details are included in staff-only review channels.'
        return 'Activity logging is off.'

    async def can_log_letter_details(self, guild, review):
        if not guild.chunked or review.permissions_for(guild.default_role).view_channel:
            return False
        mod_roles, admin_roles = await asyncio.gather(
            self.bot.get_mod_role_ids(guild.id), self.bot.get_admin_role_ids(guild.id),
        )
        staff_roles = set(mod_roles).union(admin_roles)
        return all(
            member.id == guild.me.id
            or member.guild_permissions.administrator
            or member.guild_permissions.manage_guild
            or any(role.id in staff_roles for role in member.roles)
            for member in review.members
        )

    async def log_activity(self, guild, event, *, sender_id=None, letter=None):
        settings = self.config.guild(guild)
        try:
            if not await settings.logging_enabled():
                return
            review = guild.get_channel((await settings.review()) or 0)
            if not isinstance(review, discord.TextChannel):
                return
            content = f'**Sleigh Mail activity** · {event}'
            if sender_id is not None and letter is not None and await self.can_log_letter_details(guild, review):
                content += f'\n**Sender** <@{sender_id}> (`{sender_id}`)\n**Letter**\n>>> {letter}'
            await review.send(content, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
        except Exception:
            log.warning('Could not send a Sleigh Mail activity log in guild %s.', guild.id, exc_info=True)

    @sleighmail.command(name='setup')
    async def configure(self, ctx, inbox: discord.TextChannel, review: discord.TextChannel):
        """Set the delivery inbox and staff review channel."""
        await self.set_channels(ctx.guild, inbox=inbox, review=review)
        await ctx.send('Channels configured. Use sleighmail open to enable submissions.')

    async def set_channels(self, guild, *, inbox=None, review=None):
        async with self.lock, self.config.guild(guild).all() as settings:
            if inbox is not None:
                settings['inbox'] = inbox.id
            if review is not None:
                settings['review'] = review.id

    @sleighmail.command(name='open')
    async def open_mail(self, ctx):
        """Open submissions once both channels are configured."""
        await ctx.send(await self.set_submissions(ctx.guild, enabled=True))

    @sleighmail.command(name='close')
    async def close_mail(self, ctx):
        """Close new submissions."""
        await ctx.send(await self.set_submissions(ctx.guild, enabled=False))

    async def set_submissions(self, guild, *, enabled):
        async with self.lock, self.config.guild(guild).all() as settings:
            if enabled:
                inbox = guild.get_channel(settings['inbox'] or 0)
                review = guild.get_channel(settings['review'] or 0)
                if not isinstance(inbox, discord.TextChannel) or not isinstance(review, discord.TextChannel):
                    return 'Set the delivery inbox and staff review channel before opening submissions.'
            previous = settings['enabled']
            settings['enabled'] = enabled
        if enabled != previous:
            await self.log_activity(guild, 'Submissions opened.' if enabled else 'Submissions closed.')
        return 'Sleigh Mail is open!' if enabled else 'New submissions are closed.'

    def thumbnail_path(self, guild):
        return self.thumbnail_dir / f'delivery-thumbnail-{guild.id}.image'

    @sleighmail.command(name='thumbnail')
    async def thumbnail(self, ctx, action: str = ''):
        """Attach an image to set the delivery thumbnail, or use clear to remove it."""
        path = self.thumbnail_path(ctx.guild)
        attachments = ctx.message.attachments
        if action.casefold() == 'clear' and not attachments:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                await ctx.send('I could not remove the saved thumbnail.')
                return
            await ctx.send('Delivery thumbnail cleared.')
            return
        if action or len(attachments) > 1:
            await ctx.send(f'Attach one image to `{ctx.clean_prefix}sleighmail thumbnail` or use `{ctx.clean_prefix}sleighmail thumbnail clear`.')
            return
        if not attachments:
            status = 'set' if path.is_file() else 'not set'
            await ctx.send(f'The delivery thumbnail is {status}. Attach an image to this command to set it.')
            return

        attachment = attachments[0]
        if attachment.size > THUMBNAIL_LIMIT:
            await ctx.send('Use an image no larger than 512 KiB.')
            return
        try:
            data = await attachment.read()
        except (discord.HTTPException, OSError):
            await ctx.send('I could not download that attachment. Try uploading it again.')
            return
        if len(data) > THUMBNAIL_LIMIT or thumbnail_extension(data) is None:
            await ctx.send('Upload a PNG, JPEG, GIF, or WebP image no larger than 512 KiB.')
            return

        try:
            with TemporaryDirectory(dir=self.thumbnail_dir) as directory:
                temporary_path = Path(directory) / path.name
                temporary_path.write_bytes(data)
                temporary_path.replace(path)
        except OSError:
            await ctx.send('I could not save the thumbnail. Try again later.')
            return
        await ctx.send('Delivery thumbnail saved for this server.')

    @sleighmail.command(name='approve')
    async def approve(self, ctx, key: str):
        async with self.lock:
            settings = self.config.guild(ctx.guild)
            data = await settings.all()
            if ctx.channel.id != data['review']:
                return await ctx.send('Use the configured review channel.')
            record = data['pending'].get(key)
            inbox = ctx.guild.get_channel(data['inbox'] or 0)
            if not record or not isinstance(inbox, discord.TextChannel):
                return await ctx.send('Unknown letter or invalid inbox.')
            recipient = ctx.guild.get_member(record['recipient'])
            if not recipient:
                return await ctx.send('Recipient is no longer available.')
            if self.sender_blocked(data, recipient.id, record['sender']):
                async with settings.pending() as pending:
                    pending.pop(key, None)
                return await ctx.send('Letter removed from the queue because the recipient blocked this sender.')
            try:
                warning = await self.deliver_letter(ctx.guild, settings, inbox, recipient, record['sender'], record['message'])
            except discord.HTTPException:
                return await ctx.send('Posting failed; letter remains pending.')
            async with settings.pending() as pending:
                pending.pop(key, None)
        await self.log_activity(
            ctx.guild, 'A letter was approved and delivered.', sender_id=record['sender'], letter=record['message'],
        )
        await ctx.send(f'Letter {key} delivered.{warning}')

    @staticmethod
    def sender_blocked(settings, recipient_id, sender_id):
        return sender_id in settings['blocked'].get(str(recipient_id), [])

    async def deliver_letter(self, guild, settings, inbox, recipient, sender_id, message):
        embed = discord.Embed(title='💌 From the North Pole', description=message, color=0xA83246)
        embed.set_footer(text='With Love,\nYour Secret Santa')
        path = self.thumbnail_path(guild)
        attachment = {}
        warning = ''
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            pass
        except OSError:
            warning = ' The saved thumbnail could not be read.'
        else:
            extension = thumbnail_extension(data)
            if extension is None:
                warning = ' The saved thumbnail is invalid.'
            elif not inbox.permissions_for(guild.me).attach_files:
                warning = ' I need Attach Files permission in the inbox to include the thumbnail.'
            else:
                filename = f'sleighmail-thumbnail.{extension}'
                embed.set_thumbnail(url=f'attachment://{filename}')
                attachment['file'] = discord.File(io.BytesIO(data), filename=filename)
        delivery = await inbox.send(
            content=(
                f'Merry Christmas {recipient.mention}! 🎄\n\n'
                'Special delivery! Now, who’s Santa’s favorite little ho ho ho?'
            ),
            embed=embed, view=self.letter_buttons,
            allowed_mentions=discord.AllowedMentions(users=[recipient], roles=False, everyone=False, replied_user=False),
            **attachment,
        )
        try:
            async with settings.delivered() as delivered:
                delivered[str(delivery.id)] = {
                    'sender': sender_id, 'recipient': recipient.id, 'channel_id': inbox.id, 'reported_at': None,
                }
        except Exception:
            log.exception('Could not save recipient controls for Sleigh Mail delivery %s.', delivery.id)
            warning += ' The report and block controls could not be saved.'
            try:
                await delivery.edit(view=None)
            except discord.HTTPException:
                pass
        return warning

    async def handle_letter_action(self, interaction, *, block):
        guild, message = interaction.guild, interaction.message
        if guild is None or message is None or await self.bot.cog_disabled_in_guild(self, guild):
            return 'Sleigh Mail controls are unavailable here.'
        async with self.lock:
            settings = self.config.guild(guild)
            message_id = str(message.id)
            record = (await settings.delivered()).get(message_id)
            if record is None or record['recipient'] != interaction.user.id:
                return 'Only the recipient can use these controls on a tracked letter.'
            if block:
                async with settings.blocked() as blocked:
                    senders = blocked.setdefault(str(record['recipient']), [])
                    if record['sender'] not in senders:
                        senders.append(record['sender'])
                return 'This sender can no longer send you Sleigh Mail in this server.'
            if record['reported_at'] is not None:
                return 'You have already reported this letter.'
            async with settings.delivered() as delivered:
                delivered[message_id]['reported_at'] = time.time()
            review = guild.get_channel((await settings.review()) or 0)
            if isinstance(review, discord.TextChannel):
                try:
                    await review.send('A Sleigh Mail letter was reported.', view=self.reports_button)
                except discord.HTTPException:
                    log.warning('Could not notify staff of a Sleigh Mail report in guild %s.', guild.id)
            return 'Your report was saved for staff review.'

    @sleighmail.command(name='reports')
    async def reports(self, ctx):
        """Open the staff report list from the configured review channel."""
        settings = self.config.guild(ctx.guild)
        if ctx.channel.id != await settings.review():
            return await ctx.send('Use the configured review channel.')
        await ctx.send('Use the button to open the staff report list.', view=self.reports_button)

    async def report_pages(self, settings):
        records = await settings.delivered()
        reports = sorted(
            ((message_id, record) for message_id, record in records.items() if record['reported_at'] is not None),
            key=lambda item: item[1]['reported_at'], reverse=True,
        )
        rows = [
            f'- Message `{message_id}` in <#{record["channel_id"]}>'
            for message_id, record in reports
        ]
        if not rows:
            return ['No letters have been reported.']
        return list(pagify('**Sleigh Mail reports**\n' + '\n'.join(rows)))

    @sleighmail.command(name='reject')
    async def reject(self, ctx, key: str):
        async with self.lock:
            settings = self.config.guild(ctx.guild)
            if ctx.channel.id != await settings.review():
                return await ctx.send('Use the configured review channel.')
            async with settings.pending() as pending:
                found = pending.pop(key, None)
        if found:
            await self.log_activity(
                ctx.guild, 'A letter was rejected.', sender_id=found['sender'], letter=found['message'],
            )
        await ctx.send('Letter rejected.' if found else 'Unknown letter.')

    async def red_delete_data_for_user(self, *, requester, user_id):
        async with self.lock:
            for guild_id in await self.config.all_guilds():
                settings = self.config.guild_from_id(guild_id)
                async with settings.pending() as pending:
                    for key in list(pending):
                        if user_id in (pending[key]['sender'], pending[key]['recipient']):
                            del pending[key]
                async with settings.cooldowns() as cooldowns:
                    cooldowns.pop(str(user_id), None)
                async with settings.delivered() as delivered:
                    for key, record in list(delivered.items()):
                        if user_id in (record['sender'], record['recipient']):
                            del delivered[key]
                async with settings.blocked() as blocked:
                    blocked.pop(str(user_id), None)
                    for recipient, senders in list(blocked.items()):
                        if user_id in senders:
                            senders.remove(user_id)
                            if not senders:
                                del blocked[recipient]
