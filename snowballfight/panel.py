"""Interactive SnowballFight settings."""

import discord

DROP_CHANNEL_TYPES = [
    discord.ChannelType.text,
    discord.ChannelType.news,
    discord.ChannelType.public_thread,
    discord.ChannelType.private_thread,
    discord.ChannelType.news_thread,
]


class SnowballFightPanel(discord.ui.View):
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
        guild, user = interaction.guild, interaction.user
        bot = self.cog.bot
        if (
            not self.is_finished()
            and guild is not None
            and isinstance(user, discord.Member)
            and not await bot.cog_disabled_in_guild(self.cog, guild)
            and (user.guild_permissions.administrator or await bot.is_owner(user) or await bot.is_admin(user))
        ):
            return True
        await interaction.response.send_message(
            'This panel is available to server admins while SnowballFight is enabled and the panel is open.',
            ephemeral=True,
        )
        return False

    async def refresh(self, interaction: discord.Interaction, feedback=None):
        settings = await self.cog.config.guild(interaction.guild).all()
        if self.message and not self.is_finished():
            try:
                await self.message.edit(
                    content=self.cog.settings_text(settings),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                feedback = (
                    f'{feedback}\nThe panel message could not be refreshed.' if feedback
                    else 'The panel message could not be refreshed.'
                )
        if feedback:
            await interaction.followup.send(
                feedback, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            )

    @staticmethod
    def selected_ids(interaction: discord.Interaction):
        return [int(value) for value in (interaction.data or {}).get('values', [])]

    @discord.ui.select(
        cls=discord.ui.ChannelSelect, placeholder='Add drop channels',
        channel_types=DROP_CHANNEL_TYPES, max_values=25, row=0,
    )
    async def add_channels(self, interaction: discord.Interaction, _select: discord.ui.ChannelSelect):
        await interaction.response.defer(ephemeral=True, thinking=True)
        feedback = await self.cog.add_drop_channels(interaction.guild, self.selected_ids(interaction))
        await self.refresh(interaction, feedback)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect, placeholder='Remove drop channels',
        channel_types=DROP_CHANNEL_TYPES, max_values=25, row=1,
    )
    async def remove_channels(self, interaction: discord.Interaction, _select: discord.ui.ChannelSelect):
        await interaction.response.defer(ephemeral=True, thinking=True)
        feedback = await self.cog.remove_drop_channels(interaction.guild, set(self.selected_ids(interaction)))
        await self.refresh(interaction, feedback)

    @discord.ui.button(label='Start', style=discord.ButtonStyle.success, row=2)
    async def start(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.refresh(interaction, await self.cog.start_event(interaction.guild))

    @discord.ui.button(label='Stop', style=discord.ButtonStyle.danger, row=2)
    async def stop_event(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.refresh(interaction, await self.cog.stop_event(interaction.guild))

    @discord.ui.button(label='Interval', style=discord.ButtonStyle.secondary, row=2)
    async def interval(self, interaction: discord.Interaction, _button: discord.ui.Button):
        settings = await self.cog.config.guild(interaction.guild).all()
        await interaction.response.send_modal(SnowballInterval(self, settings))

    @discord.ui.button(label='Inventory Limit', style=discord.ButtonStyle.secondary, row=2)
    async def inventory_limit(self, interaction: discord.Interaction, _button: discord.ui.Button):
        limit = await self.cog.config.guild(interaction.guild).inventory_limit()
        await interaction.response.send_modal(SnowballInventoryLimit(self, limit))

    @discord.ui.button(label='Refresh', style=discord.ButtonStyle.secondary, row=2)
    async def reload_settings(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.refresh(interaction, 'Settings refreshed.')

    @discord.ui.select(
        cls=discord.ui.ChannelSelect, placeholder='Set audit channel',
        channel_types=[discord.ChannelType.text, discord.ChannelType.news], row=3,
    )
    async def select_audit(self, interaction: discord.Interaction, _select: discord.ui.ChannelSelect):
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel_ids = self.selected_ids(interaction)
        channel = interaction.guild.get_channel(channel_ids[0]) if channel_ids else None
        if channel is None:
            feedback = 'Select an accessible text channel for audit logs.'
        else:
            feedback = await self.cog.configure_audit(interaction.guild, channel)
        await self.refresh(interaction, feedback)

    @discord.ui.button(label='Disable Audit Logging', style=discord.ButtonStyle.secondary, row=4)
    async def clear_audit(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        feedback = await self.cog.configure_audit(interaction.guild)
        await self.refresh(interaction, feedback)

    @discord.ui.button(label='Toggle Join Requirement', style=discord.ButtonStyle.secondary, row=4)
    async def toggle_join_requirement(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        feedback = await self.cog.set_join_required(interaction.guild)
        await self.refresh(interaction, feedback)

    @discord.ui.button(label='Throw Cooldown', style=discord.ButtonStyle.secondary, row=4)
    async def throw_cooldown(self, interaction: discord.Interaction, _button: discord.ui.Button):
        seconds = await self.cog.config.guild(interaction.guild).throw_cooldown_seconds()
        await interaction.response.send_modal(SnowballThrowCooldown(self, seconds))

    @discord.ui.button(label='Snow Daddy Immunity', style=discord.ButtonStyle.secondary, row=4)
    async def shield_immunity(self, interaction: discord.Interaction, _button: discord.ui.Button):
        minutes = await self.cog.config.guild(interaction.guild).shield_immunity_minutes()
        await interaction.response.send_modal(SnowballShieldImmunity(self, minutes))

    @discord.ui.button(label='Toggle Test Mode', style=discord.ButtonStyle.secondary, row=4)
    async def toggle_test_mode(self, interaction: discord.Interaction, _button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        feedback = await self.cog.set_test_mode(interaction.guild)
        await self.refresh(interaction, feedback)


class SnowballInterval(discord.ui.Modal, title='Snowball drop interval'):
    def __init__(self, panel, settings):
        super().__init__(timeout=300)
        self.panel = panel
        self.minimum = discord.ui.TextInput(
            label='Minimum seconds', default=str(settings['minimum']), max_length=5,
        )
        self.maximum = discord.ui.TextInput(
            label='Maximum seconds', default=str(settings['maximum']), max_length=5,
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
        await interaction.response.defer(ephemeral=True, thinking=True)
        feedback = await self.panel.cog.set_interval(interaction.guild, minimum, maximum)
        await self.panel.refresh(interaction, feedback)


class SnowballInventoryLimit(discord.ui.Modal, title='SnowballFight inventory limit'):
    def __init__(self, panel, limit):
        super().__init__(timeout=300)
        self.panel = panel
        self.limit = discord.ui.TextInput(label='Maximum per item type', default=str(limit))
        self.add_item(self.limit)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.panel.interaction_check(interaction)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            limit = int(self.limit.value)
        except ValueError:
            await interaction.response.send_message('Enter a whole number for the inventory limit.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        feedback = await self.panel.cog.set_inventory_limit(interaction.guild, limit)
        await self.panel.refresh(interaction, feedback)


class SnowballShieldImmunity(discord.ui.Modal, title='Snow Daddy immunity'):
    def __init__(self, panel, minutes):
        super().__init__(timeout=300)
        self.panel = panel
        self.minutes = discord.ui.TextInput(
            label='Minutes after a shield block', default=str(minutes), placeholder='720 minutes = 12 hours',
        )
        self.add_item(self.minutes)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.panel.interaction_check(interaction)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            minutes = int(self.minutes.value)
        except ValueError:
            await interaction.response.send_message('Enter a whole number of minutes.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        feedback = await self.panel.cog.set_shield_immunity(interaction.guild, minutes)
        await self.panel.refresh(interaction, feedback)


class SnowballThrowCooldown(discord.ui.Modal, title='Throw cooldown'):
    def __init__(self, panel, seconds):
        super().__init__(timeout=300)
        self.panel = panel
        self.seconds = discord.ui.TextInput(
            label='Seconds between throws', default=str(seconds), placeholder='0 disables the cooldown',
        )
        self.add_item(self.seconds)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.panel.interaction_check(interaction)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            seconds = int(self.seconds.value)
        except ValueError:
            await interaction.response.send_message('Enter a whole number of seconds.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        feedback = await self.panel.cog.set_throw_cooldown(interaction.guild, seconds)
        await self.panel.refresh(interaction, feedback)
