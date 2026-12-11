import asyncio
import time
import secrets
import discord
from redbot.core import commands, Config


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

    @sleighmail.command(name='setup')
    async def configure(self, ctx, inbox: discord.TextChannel, review: discord.TextChannel):
        if inbox == review or not self.private_channel(review, ctx.guild):
            await ctx.send('Use a separate private review channel visible only to administrators or Manage Server staff.')
            return
        settings = self.config.guild(ctx.guild)
        await settings.inbox.set(inbox.id)
        await settings.review.set(review.id)
        await ctx.send('Channels configured. Use sleighmail open to enable submissions.')

    @sleighmail.command(name='open')
    async def open_mail(self, ctx):
        await self.config.guild(ctx.guild).enabled.set(True)
        await ctx.send('Sleigh Mail is open!')

    @sleighmail.command(name='close')
    async def close_mail(self, ctx):
        await self.config.guild(ctx.guild).enabled.set(False)
        await ctx.send('New submissions are closed.')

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
