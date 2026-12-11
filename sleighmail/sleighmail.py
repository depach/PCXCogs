import asyncio
import time
import secrets
import discord
from redbot.core import commands, Config


class SleighMailPanel(discord.ui.View):
    """Server settings for letter delivery and private review."""

    def __init__(self, cog):
        super().__init__(timeout=300)
        self.cog = cog
        self.message = None

    async def interaction_check(self, interaction):
        guild = interaction.guild
        user = interaction.user
        if (
            guild is not None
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
        error = await self.cog.set_channels(interaction.guild, **{setting: channel})
        label = 'Inbox' if setting == 'inbox' else 'Staff review'
        await self.refresh(interaction, error or f'{label} channel set to {channel.mention}.')

    @discord.ui.select(
        cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder='Set delivery inbox', row=0,
    )
    async def select_inbox(self, interaction, _select):
        await self.set_channel(interaction, 'inbox')

    @discord.ui.select(
        cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        placeholder='Set private staff review channel', row=1,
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
        self.config = Config.get_conf(self, identifier=726381940125, force_registration=True)
        self.config.register_guild(inbox=None, review=None, enabled=False, pending={}, cooldowns={})
        self.lock = asyncio.Lock()
        self.panels = set()

    def cog_unload(self):
        for panel in self.panels:
            panel.stop()

    def private_channel(self, channel, guild):
        return isinstance(channel, discord.TextChannel) and not channel.permissions_for(guild.default_role).view_channel and all(not channel.permissions_for(m).view_channel or m.bot or m.guild_permissions.administrator or m.guild_permissions.manage_guild for m in channel.members)

    @commands.hybrid_command(name='secretletter')
    @commands.guild_only()
    async def secretletter(self, ctx: commands.Context, recipient: discord.Member):
        """Send a holiday letter using the slash command."""
        if not ctx.interaction:
            await ctx.send('Use /secretletter to write privately.')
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
            if not data['enabled'] or not self.private_channel(review, guild) or not isinstance(inbox, discord.TextChannel) or review == inbox:
                await interaction.followup.send('Mail is unavailable. Contact staff.', ephemeral=True)
                return
            now = time.time()
            sender = str(interaction.user.id)
            if now - data['cooldowns'].get(sender, 0) < 120:
                await interaction.followup.send('Please wait two minutes between letters.', ephemeral=True)
                return
            if len(data['pending']) >= 200:
                await interaction.followup.send('The mail queue is full.', ephemeral=True)
                return
            key = secrets.token_hex(6)
            record = dict(sender=interaction.user.id, recipient=recipient.id, message=message, created=now)
            embed = discord.Embed(title=f'Letter {key} — staff review', description=message, color=0xA83246)
            embed.add_field(name='Sender (private)', value=f'<@{sender}> ({sender})', inline=False)
            embed.add_field(name='Recipient', value=f'<@{recipient.id}>', inline=False)
            embed.set_footer(text=f'Use sleighmail approve {key} or sleighmail reject {key} with your bot prefix.')
            async with settings.pending() as pending:
                pending[key] = record
            try:
                await review.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                async with settings.pending() as pending:
                    pending.pop(key, None)
                await interaction.followup.send('Delivery failed. Please try later.', ephemeral=True)
                return
            async with settings.cooldowns() as cooldowns:
                cooldowns[sender] = now
            await interaction.followup.send('Your letter is awaiting staff approval. Your identity is visible to authorized staff only.', ephemeral=True)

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
        enabled, inbox, review = await asyncio.gather(
            settings.enabled(), settings.inbox(), settings.review(),
        )
        status = 'Open' if enabled else 'Closed'
        inbox_text = f'<#{inbox}>' if inbox else 'Not configured'
        review_text = f'<#{review}>' if review else 'Not configured'
        return (
            '**Sleigh Mail settings**\n'
            f'**Submissions** {status}\n'
            f'**Delivery inbox** {inbox_text}\n'
            f'**Private staff review** {review_text}'
        )

    @sleighmail.command(name='setup')
    async def configure(self, ctx, inbox: discord.TextChannel, review: discord.TextChannel):
        """Set the delivery inbox and private staff review channel."""
        error = await self.set_channels(ctx.guild, inbox=inbox, review=review)
        await ctx.send(error or 'Channels configured. Use sleighmail open to enable submissions.')

    async def set_channels(self, guild, *, inbox=None, review=None):
        async with self.lock, self.config.guild(guild).all() as settings:
            inbox_id = inbox.id if inbox is not None else settings['inbox']
            review_id = review.id if review is not None else settings['review']
            if inbox_id is not None and inbox_id == review_id:
                return 'Use separate channels for delivery and staff review.'
            if review is not None and not self.private_channel(review, guild):
                return 'Use a private review channel visible only to administrators or Manage Server staff.'
            settings['inbox'] = inbox_id
            settings['review'] = review_id
        return None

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
                if not isinstance(inbox, discord.TextChannel) or not self.private_channel(review, guild) or inbox == review:
                    return 'Set a delivery inbox and a separate private staff review channel before opening submissions.'
            settings['enabled'] = enabled
        return 'Sleigh Mail is open!' if enabled else 'New submissions are closed.'

    @sleighmail.command(name='approve')
    async def approve(self, ctx, key: str):
        async with self.lock:
            settings = self.config.guild(ctx.guild)
            data = await settings.all()
            if ctx.channel.id != data['review'] or not self.private_channel(ctx.channel, ctx.guild):
                return await ctx.send('Use the private review channel.')
            record = data['pending'].get(key)
            inbox = ctx.guild.get_channel(data['inbox'] or 0)
            if not record or not isinstance(inbox, discord.TextChannel) or inbox == ctx.channel:
                return await ctx.send('Unknown letter or invalid inbox.')
            recipient = ctx.guild.get_member(record['recipient'])
            if not recipient:
                return await ctx.send('Recipient is no longer available.')
            embed = discord.Embed(title='💌 You have Sleigh Mail!', description=record['message'], color=0xA83246)
            embed.add_field(name='To', value=recipient.mention)
            embed.set_footer(text='With love, your Secret Santa • The Gayborhood')
            try:
                await inbox.send(content=recipient.mention, embed=embed, allowed_mentions=discord.AllowedMentions(users=[recipient], roles=False, everyone=False, replied_user=False))
            except discord.HTTPException:
                return await ctx.send('Posting failed; letter remains pending.')
            async with settings.pending() as pending:
                pending.pop(key, None)
            await ctx.send(f'Letter {key} delivered.')

    @sleighmail.command(name='reject')
    async def reject(self, ctx, key: str):
        async with self.lock:
            settings = self.config.guild(ctx.guild)
            if ctx.channel.id != await settings.review() or not self.private_channel(ctx.channel, ctx.guild):
                return await ctx.send('Use the private review channel.')
            async with settings.pending() as pending:
                found = pending.pop(key, None)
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
