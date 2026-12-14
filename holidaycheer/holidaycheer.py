
import asyncio
import logging
import random
import time

import discord
from redbot.core import commands, Config


log = logging.getLogger("red.holidaycheer")


# ==========================================
# HOLIDAY BROADCAST MESSAGES
# ==========================================

MESSAGES = [
    (
        "🎅🏻 Santa's Little Reminder!",
        "Spread some holiday cheer and send your favorite "
        "Gaybors a little love via Sleigh Mail. "
        "Use `/secretsanta` to send an anonymous letter!"
    ),
    (
        "💌 You've Got Love to Give!",
        "Make someone's Christmas a little brighter with "
        "a heartfelt message from their Secret Santa. "
        "Use `/secretsanta`!"
    ),
    (
        "🎄 'Tis the Season to Be Gayborly!",
        "Send a little appreciation to someone who's made "
        "your year special. Sleigh Mail is just a "
        "`/secretsanta` away!"
    ),
    (
        "🦌 The Reindeer Are Getting Restless!",
        "Give them something to deliver. Send your favorite "
        "Gaybors some anonymous holiday love using "
        "`/secretsanta`."
    ),
    (
        "💋 Make the Yuletide Gay!",
        "A little compliment, a heartfelt confession or "
        "a sweet Christmas wish could make someone's day. "
        "Use `/secretsanta`!"
    ),
    (
        "📮 Special Delivery from the North Pole!",
        "Santa's mailbox is open, and there's plenty of "
        "room for a little love. Send yours using "
        "`/secretsanta`!"
    )
]


class HolidayCheerPanel(discord.ui.View):
    """Interactive server settings for holiday reminders."""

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
            "Only staff with access to HolidayCheer settings can use this panel.",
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
        await interaction.response.send_modal(HolidayCheerTiming(self, settings))

    @discord.ui.button(label="Test", style=discord.ButtonStyle.secondary, row=2)
    async def test_broadcast(self, interaction, _button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self.cog.send_test_reminder(interaction.channel)
        except discord.HTTPException:
            await interaction.edit_original_response(content="Could not send a test reminder in this channel.")
        else:
            await interaction.edit_original_response(content="Test reminder sent in this channel.")

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, row=2)
    async def reload_settings(self, interaction, _button):
        await interaction.response.defer()
        await self.refresh(interaction)


class HolidayCheerTiming(discord.ui.Modal, title="Holiday Cheer timing"):
    """Edit the broadcast interval and reminder lifespan in minutes."""

    def __init__(self, panel, settings):
        super().__init__(timeout=300)
        self.panel = panel
        self.minimum = discord.ui.TextInput(
            label="Minimum interval (minutes)", default=str(settings["min_minutes"]),
        )
        self.maximum = discord.ui.TextInput(
            label="Maximum interval (minutes)", default=str(settings["max_minutes"]),
        )
        self.lifespan = discord.ui.TextInput(
            label="Reminder lifespan (minutes)", default=str(settings["lifespan"] // 60),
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


class HolidayCheer(commands.Cog):
    """Festive randomized reminders for Sleigh Mail."""

    def __init__(self, bot):
        self.bot = bot

        self.config = Config.get_conf(
            self,
            identifier=7284916032,
            force_registration=True
        )

        self.config.register_guild(
            enabled=False,
            channels=[],
            min_minutes=30,
            max_minutes=60,
            lifespan=180,
            next_drop=0,
            last_message=-1,
            pending_reminders={}
        )

        self.task = None
        self.lock = asyncio.Lock()
        self.panels = set()

    # ==========================================
    # COG LIFECYCLE
    # ==========================================

    async def cog_load(self):
        self.task = asyncio.create_task(
            self.broadcast_loop()
        )

    def cog_unload(self):
        if self.task:
            self.task.cancel()
        for panel in self.panels:
            panel.stop()
        self.panels.clear()

    # ==========================================
    # RANDOMIZED SCHEDULING
    # ==========================================

    async def schedule_next(self, guild):
        settings = await self.config.guild(guild).all()

        delay = random.randint(
            settings["min_minutes"],
            settings["max_minutes"]
        ) * 60

        await self.config.guild(guild).next_drop.set(
            time.time() + delay
        )

    # ==========================================
    # SEND HOLIDAY BROADCAST
    # ==========================================

    async def send_reminder(self, channel):
        config = self.config.guild(channel.guild)

        last = await config.last_message()
        lifespan = await config.lifespan()

        choices = [
            i for i in range(len(MESSAGES))
            if i != last
        ]

        index = random.choice(choices)
        title, description = MESSAGES[index]

        embed = discord.Embed(
            title=title,
            description=description,
            color=0xB22222
        )

        embed.set_footer(
            text="Sleigh Mail • The North Pole"
        )

        message = await channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )

        async with config.pending_reminders() as pending:
            pending[str(message.id)] = {
                "channel_id": channel.id,
                "expires_at": time.time() + lifespan,
            }
        await config.last_message.set(index)

    async def delete_expired_reminders(self, guild, pending):
        now = time.time()
        for message_id, reminder in pending.items():
            if reminder["expires_at"] > now:
                continue

            channel = self.bot.get_partial_messageable(reminder["channel_id"])
            message = channel.get_partial_message(int(message_id))
            try:
                await message.delete()
            except discord.NotFound:
                # The message or its channel was already deleted.
                pass
            except discord.HTTPException:
                # Keep the record so a later pass can retry.
                continue

            async with self.config.guild(guild).pending_reminders() as stored:
                stored.pop(message_id, None)

    @staticmethod
    def broadcast_channels(guild, channel_ids):
        channels = []
        member = guild.me
        if member is None:
            return channels

        for channel_id in channel_ids:
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                continue
            permissions = channel.permissions_for(member)
            if permissions.view_channel and permissions.send_messages and permissions.embed_links:
                channels.append(channel)

        return channels

    # ==========================================
    # AUTOMATIC BROADCAST LOOP
    # ==========================================

    async def broadcast_loop(self):
        await self.bot.wait_until_red_ready()

        while True:

            for guild in self.bot.guilds:

                try:
                    async with self.lock:

                        settings = await self.config.guild(
                            guild
                        ).all()

                        await self.delete_expired_reminders(
                            guild, settings["pending_reminders"]
                        )

                        if not settings["enabled"] or time.time() < settings["next_drop"]:
                            continue

                        channels = self.broadcast_channels(guild, settings["channels"])
                        if not channels:
                            continue

                        await self.schedule_next(guild)

                        channel = random.choice(channels)

                        await self.send_reminder(channel)

                except asyncio.CancelledError:
                    raise

                except Exception:
                    log.exception(
                        "Holiday broadcast failed in guild %s",
                        guild.id
                    )

            await asyncio.sleep(15)

    # ==========================================
    # ADMINISTRATIVE COMMANDS
    # ==========================================

    @commands.group()
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def holidaycheer(self, ctx):
        """Manage festive Sleigh Mail broadcasts."""
        pass

    @holidaycheer.command(name="panel", aliases=["settingspanel"])
    async def panel(self, ctx):
        """Open the interactive HolidayCheer settings panel."""
        embed = await self.settings_embed(ctx.guild)
        view = HolidayCheerPanel(self)
        self.panels.add(view)
        try:
            view.message = await ctx.send(
                embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            view.stop()
            self.panels.discard(view)
            raise

    async def update_channels(self, guild, channel_ids, *, add):
        async with self.lock, self.config.guild(guild).channels() as channels:
            if add:
                channels[:] = list(dict.fromkeys([*channels, *channel_ids]))
            else:
                channels[:] = [channel_id for channel_id in channels if channel_id not in channel_ids]

    @holidaycheer.command(name="addchannel")
    async def add_channel(self, ctx, channel: discord.TextChannel):
        """Add a channel to the broadcast rotation."""
        await self.update_channels(ctx.guild, [channel.id], add=True)
        await ctx.send(f"🎄 Added {channel.mention} to the broadcast rotation.")

    @holidaycheer.command(name="removechannel")
    async def remove_channel(self, ctx, channel: discord.TextChannel):
        """Remove a channel from the broadcast rotation."""
        await self.update_channels(ctx.guild, [channel.id], add=False)
        await ctx.send(f"🎄 {channel.mention} has been removed from the broadcast rotation.")

    async def set_timing(self, guild, *, interval=None, lifespan=None):
        if interval is not None:
            minimum, maximum = interval
            if minimum < 1 or maximum < minimum:
                raise ValueError("Enter an interval with 1 <= minimum <= maximum.")
        if lifespan is not None and not 1 <= lifespan <= 60:
            raise ValueError("Please enter a lifespan between 1 and 60 minutes.")

        async with self.lock, self.config.guild(guild).all() as settings:
            if interval is not None:
                settings["min_minutes"], settings["max_minutes"] = interval
                settings["next_drop"] = time.time() + random.randint(minimum, maximum) * 60
            if lifespan is not None:
                settings["lifespan"] = lifespan * 60

    @holidaycheer.command(name="interval")
    async def interval(self, ctx, minimum: int, maximum: int):
        """Set randomized broadcast intervals in minutes."""
        try:
            await self.set_timing(ctx.guild, interval=(minimum, maximum))
        except ValueError as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"🎅🏻 Holiday broadcasts will appear every {minimum}–{maximum} minutes.")

    @holidaycheer.command(name="lifespan")
    async def lifespan(self, ctx, minutes: int):
        """Set how long broadcasts remain visible."""
        try:
            await self.set_timing(ctx.guild, lifespan=minutes)
        except ValueError as error:
            await ctx.send(str(error))
            return
        await ctx.send(f"⏳ Holiday broadcasts will automatically disappear after {minutes} minute(s).")

    async def set_broadcasts(self, guild, *, enabled):
        async with self.lock:
            config = self.config.guild(guild)
            if enabled:
                if not self.broadcast_channels(guild, await config.channels()):
                    return (
                        "Add a broadcast text channel where I can view the channel, "
                        "send messages, and embed links."
                    )
                await self.schedule_next(guild)
            await config.enabled.set(enabled)

        if enabled:
            return "🎄 **Let the Holiday Cheer Begin!**\nRandom Sleigh Mail broadcasts are now enabled."
        return "🎅🏻 **Santa's Taking a Break!**\nHoliday broadcasts have been disabled."

    @holidaycheer.command(name="start")
    async def start(self, ctx):
        """Enable automatic holiday broadcasts."""
        await ctx.send(await self.set_broadcasts(ctx.guild, enabled=True))

    @holidaycheer.command(name="stop")
    async def stop(self, ctx):
        """Disable automatic holiday broadcasts."""
        await ctx.send(await self.set_broadcasts(ctx.guild, enabled=False))

    async def send_test_reminder(self, channel):
        async with self.lock:
            await self.send_reminder(channel)

    @holidaycheer.command(name="test")
    async def test(self, ctx):
        """Immediately send a sample broadcast."""
        await self.send_test_reminder(ctx.channel)

    @holidaycheer.command(name="drop")
    @commands.admin_or_permissions(administrator=True)
    async def drop(self, ctx, channel: discord.TextChannel):
        """Immediately drop a Sleigh Mail reminder in the specified text channel."""
        if not self.broadcast_channels(ctx.guild, [channel.id]):
            await ctx.send(
                f"I need permission to view {channel.mention}, send messages, and embed links there."
            )
            return
        async with self.lock:
            await self.send_reminder(channel)

    @holidaycheer.command(name="status")
    async def status(self, ctx):
        """Display current broadcast settings."""
        await ctx.send(
            embed=await self.settings_embed(ctx.guild),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def settings_embed(self, guild):
        settings = await self.config.guild(guild).all()
        eligible_ids = {
            channel.id
            for channel in self.broadcast_channels(guild, settings["channels"])
        }
        channels = [
            f"<#{channel_id}>" if channel_id in eligible_ids else f"<#{channel_id}> (unavailable)"
            for channel_id in settings["channels"]
        ]

        enabled = "Disabled"
        if settings["enabled"]:
            enabled = "Enabled" if eligible_ids else "Enabled (no usable channels)"

        embed = discord.Embed(
            title="🎄 Holiday Cheer Settings",
            color=0xB22222
        )

        embed.add_field(
            name="Broadcast Status",
            value=enabled,
            inline=True
        )

        embed.add_field(
            name="Broadcast Frequency",
            value=(
                f'{settings["min_minutes"]}–'
                f'{settings["max_minutes"]} minutes'
            ),
            inline=True
        )

        embed.add_field(
            name="Message Lifespan",
            value=(
                f'{settings["lifespan"] // 60} minute(s)'
            ),
            inline=True
        )

        embed.add_field(
            name="Designated Channels",
            value=(
                "\n".join(channels)[:1024]
                if channels else "None configured"
            ),
            inline=False
        )

        if settings["enabled"] and eligible_ids and settings["next_drop"]:
            embed.add_field(
                name="Next Scheduled Broadcast",
                value=f'<t:{int(settings["next_drop"])}:R>',
                inline=False
            )

        embed.set_footer(
            text="Sleigh Mail • The North Pole"
        )

        return embed
