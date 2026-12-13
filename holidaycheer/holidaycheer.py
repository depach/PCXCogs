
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

    # ADD CHANNEL

    @holidaycheer.command(name="addchannel")
    async def add_channel(
        self, ctx, channel: discord.TextChannel
    ):
        """Add a channel to the broadcast rotation."""

        async with self.lock:
            async with self.config.guild(
                ctx.guild
            ).channels() as channels:

                if channel.id not in channels:
                    channels.append(channel.id)

        await ctx.send(
            f"🎄 Added {channel.mention} to the broadcast rotation."
        )

    # REMOVE CHANNEL

    @holidaycheer.command(name="removechannel")
    async def remove_channel(
        self, ctx, channel: discord.TextChannel
    ):
        """Remove a channel from the broadcast rotation."""

        async with self.lock:
            async with self.config.guild(
                ctx.guild
            ).channels() as channels:

                if channel.id in channels:
                    channels.remove(channel.id)

        await ctx.send(
            f"🎄 {channel.mention} has been removed "
            "from the broadcast rotation."
        )

    # SET BROADCAST INTERVAL

    @holidaycheer.command(name="interval")
    async def interval(
        self, ctx, minimum: int, maximum: int
    ):
        """Set randomized broadcast intervals in minutes."""

        if minimum < 1 or maximum < minimum:
            await ctx.send(
                "Please provide a valid interval."
            )
            return

        async with self.lock:
            config = self.config.guild(ctx.guild)

            await config.min_minutes.set(minimum)
            await config.max_minutes.set(maximum)

            await self.schedule_next(ctx.guild)

        await ctx.send(
            f"🎅🏻 Holiday broadcasts will appear every "
            f"{minimum}–{maximum} minutes."
        )

    # SET MESSAGE LIFESPAN

    @holidaycheer.command(name="lifespan")
    async def lifespan(self, ctx, minutes: int):
        """Set how long broadcasts remain visible."""

        if minutes < 1 or minutes > 60:
            await ctx.send(
                "Please enter a lifespan between "
                "1 and 60 minutes."
            )
            return

        async with self.lock:
            await self.config.guild(
                ctx.guild
            ).lifespan.set(minutes * 60)

        await ctx.send(
            f"⏳ Holiday broadcasts will automatically "
            f"disappear after {minutes} minute(s)."
        )

    # START BROADCASTS

    @holidaycheer.command(name="start")
    async def start(self, ctx):
        """Enable automatic holiday broadcasts."""

        async with self.lock:
            config = self.config.guild(ctx.guild)

            channels = self.broadcast_channels(ctx.guild, await config.channels())
            if channels:
                await self.schedule_next(ctx.guild)
                await config.enabled.set(True)

        if not channels:
            await ctx.send(
                "Add a broadcast text channel where I can view the channel, "
                "send messages, and embed links."
            )
            return

        await ctx.send(
            "🎄 **Let the Holiday Cheer Begin!**\n"
            "Random Sleigh Mail broadcasts are now enabled."
        )

    # STOP BROADCASTS

    @holidaycheer.command(name="stop")
    async def stop(self, ctx):
        """Disable automatic holiday broadcasts."""

        async with self.lock:
            await self.config.guild(
                ctx.guild
            ).enabled.set(False)

        await ctx.send(
            "🎅🏻 **Santa's Taking a Break!**\n"
            "Holiday broadcasts have been disabled."
        )

    # TEST BROADCAST

    @holidaycheer.command(name="test")
    async def test(self, ctx):
        """Immediately send a sample broadcast."""

        async with self.lock:
            await self.send_reminder(ctx.channel)

    # VIEW SETTINGS

    @holidaycheer.command(name="status")
    async def status(self, ctx):
        """Display current broadcast settings."""

        settings = await self.config.guild(ctx.guild).all()

        eligible_ids = {
            channel.id
            for channel in self.broadcast_channels(ctx.guild, settings["channels"])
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

        await ctx.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none()
        )
