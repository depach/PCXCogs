import asyncio
import csv
import io
import logging
import random
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from zipfile import BadZipFile, ZipFile

import discord
from redbot.core import commands, Config
from redbot.core.data_manager import cog_data_path
from redbot.core.utils.chat_formatting import pagify

from .panel import SnowballFightPanel

log = logging.getLogger(__name__)

ARTWORK_LIMIT = 512 * 1024
SNOW_EMBED_COLOR = 0x91C9EF
DROP_LIFETIME = 180
CLAIMED_LIFETIME = 60
DROP_CLEANUP_RETRY = 300
TEST_IMMUNITY_SECONDS = 120
SHIELD_TITLE = '🛡️ Not on Daddy’s watch!'
ITEMS = [('snowball', 75), ('stash', 0), ('cocoa', 20), ('shield', 0), ('coal', 5)]
TITLES = {
    'snowball': '❄️ Snowball!',
    'stash': '☃️ Snowball stash!',
    'cocoa': "☕ Baby, It's Cold Outside!",
    'shield': "🛡️ Who's Your Snow Daddy?",
    'coal': '🪨 Lump of coal!',
}


def artwork_extension(data: bytes) -> str | None:
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'webp'
    return None


class Drop(discord.ui.View):
    def __init__(self, cog, item):
        super().__init__(timeout=DROP_LIFETIME)
        self.cog, self.item = cog, item
        self.claimed = False
        self.claim_finished = asyncio.Event()
        self.collect.label = 'Protect Me, Daddy!' if item == 'shield' else 'Collect'

    @discord.ui.button(label='Collect', style=discord.ButtonStyle.primary)
    async def collect(self, interaction, button):
        await interaction.response.defer(ephemeral=True)
        async with self.cog.lock(interaction.guild.id):
            settings = await self.cog.config.guild(interaction.guild).all()
            if self.claimed or self.is_finished() or self.cog.hunt() is None or not settings['enabled']:
                return await interaction.followup.send('This drop is unavailable.', ephemeral=True)
            if settings['require_join'] and not await self.cog.config.member(interaction.user).joined():
                return await interaction.followup.send('Join the snowball fight first using the snow join command.', ephemeral=True)
            before, after = await self.cog.award(interaction.user, self.item)
            amount = after - before
            if not amount:
                return await interaction.followup.send('Your inventory is full for this item.', ephemeral=True)
            self.claimed = True
            self.stop()
            button.disabled = True
        item_name = (
            'snowballs' if self.item in ('snowball', 'stash')
            else 'Snow Daddy shields' if self.item == 'shield'
            else self.item
        )
        await self.cog.audit(
            interaction.guild,
            f'**Collectible claimed** in <#{interaction.channel_id}> by {interaction.user.mention}. '
            f'{TITLES[self.item]} · **+{amount} {item_name}** · **{before} → {after}** · '
            f'Message `{interaction.message.id}`',
        )
        try:
            await interaction.message.edit(
                content=f'{interaction.user.mention} collected {TITLES[self.item]}',
                view=self, allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.NotFound:
            pass
        except discord.HTTPException:
            log.warning('Could not update claimed snowball drop %s.', interaction.message.id, exc_info=True)
        finally:
            self.claim_finished.set()
        await interaction.followup.send('Added to your inventory!', ephemeral=True)



class SnowballFight(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.artwork_dir = cog_data_path(self)
        self.config = Config.get_conf(self, identifier=763920184652, force_registration=True)
        self.config.register_guild(enabled=False, channels=[], minimum=300, maximum=900, audit=0, damage=15, critical=30, recovery=25, shield_immunity_minutes=720, bonus=20, require_join=False, test_mode_since=0)
        self.config.register_guild(inventory_limit=100, throw_cooldown_seconds=10)
        self.config.register_member(joined=False, snowballs=0, coal=0, cocoa=0, shield=0, lost=0, last_throw=0, protected_until=0)
        self.config.register_global(pending_drops={})
        self.locks = {}
        self.views = set()
        self.drop_cleanup_tasks = {}
        self.drop_record_tasks = set()
        self.task = asyncio.create_task(self.loop())

    def lock(self, guild_id):
        return self.locks.setdefault(guild_id, asyncio.Lock())

    async def cog_unload(self):
        tasks = [self.task, *self.drop_cleanup_tasks.values()]
        for task in tasks:
            task.cancel()
        for view in self.views:
            view.stop()
        await asyncio.gather(*tasks, *self.drop_record_tasks, return_exceptions=True)

    def hunt(self):
        return self.bot.get_cog('HolidayHunt')

    async def red_delete_data_for_user(self, *, requester: str, user_id: int) -> None:
        """Remove the user's saved SnowballFight member data from all guilds."""
        for guild_id, members in (await self.config.all_members()).items():
            if user_id in members:
                async with self.lock(guild_id):
                    await self.config.member_from_ids(guild_id, user_id).clear()

    @staticmethod
    def combat_state(score, legacy):
        """Copy the original combat fields once, alongside the first score update."""
        return score.setdefault(
            'snowballfight',
            {key: legacy[key] for key in ('cocoa', 'shield', 'lost', 'protected_until')},
        )

    @staticmethod
    def immunity_expiry(state, test_mode_since):
        expiry = state['protected_until']
        if test_mode_since:
            started = max(test_mode_since, state.get('protection_started_at', 0))
            expiry = min(expiry, started + TEST_IMMUNITY_SECONDS)
        return expiry

    async def award(self, member, item):
        """Award an item and return the inventory count before and after."""
        limit = await self.config.guild(member.guild).inventory_limit()
        if item in ('snowball', 'stash', 'coal'):
            key = 'coal' if item == 'coal' else 'snowballs'
            count = 3 if item == 'stash' else 1
            async with self.config.member(member).all() as data:
                before = data[key]
                after = before + min(count, max(0, limit - before))
                data[key] = after
            return before, after

        hunt = self.hunt()
        if hunt is None:
            return 0, 0
        legacy = await self.config.member(member).all()
        async with hunt.config.member(member).score() as score:
            state = self.combat_state(score, legacy)
            before = state[item]
            after = before + int(before < limit)
            state[item] = after
        return before, after

    async def bonus_for_present(self, member):
        """Call once after a successful HolidayHunt gift award."""
        async with self.lock(member.guild.id):
            settings = await self.config.guild(member.guild).all()
            if not settings['enabled']:
                return 0
            if settings['require_join'] and not await self.config.member(member).joined():
                return 0
            if random.randrange(100) < settings['bonus']:
                before, after = await self.award(member, 'snowball')
                return after - before
        return 0

    def artwork_path(self, guild, *, kind=None):
        filename = f'snowball-{kind}-artwork' if kind else 'snowball-artwork'
        return self.artwork_dir / f'{filename}-{guild.id}.image'

    @staticmethod
    def read_artwork(path):
        with path.open('rb') as source:
            prefix = source.read(4)
            source.seek(0)
            if prefix != b'PK\x03\x04':
                # Older uploads are stored as a single image.
                return source.read(ARTWORK_LIMIT + 1)
            with ZipFile(source) as archive:
                images = archive.infolist()
                if images:
                    image = random.choice(images)
                    if image.file_size <= ARTWORK_LIMIT:
                        return archive.read(image)
            return b''

    @staticmethod
    def shield_message(target, until):
        return f'{target.mention} is immune until <t:{until}:t> (<t:{until}:R>).'

    async def send_art(self, ctx, title, description, *, kind=None, thumbnail=False):
        embed = discord.Embed(title=title, description=description, color=SNOW_EMBED_COLOR)
        guild = ctx.guild
        attachment = {}
        if ctx.channel.permissions_for(guild.me).attach_files:
            paths = [self.artwork_path(guild)]
            if kind:
                paths.insert(0, self.artwork_path(guild, kind=kind))
            for path in paths:
                try:
                    data = self.read_artwork(path)
                except FileNotFoundError:
                    continue
                except (BadZipFile, OSError):
                    log.warning('Could not read SnowballFight artwork %s.', path.name, exc_info=True)
                    continue
                extension = artwork_extension(data)
                if extension is not None and len(data) <= ARTWORK_LIMIT:
                    filename = f'snowball-artwork.{extension}'
                    set_art = embed.set_thumbnail if thumbnail else embed.set_image
                    set_art(url=f'attachment://{filename}')
                    attachment['file'] = discord.File(io.BytesIO(data), filename=filename)
                    break
        return await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(), **attachment)

    async def drop(self, channel, item=None, *, actor=None):
        item = item or random.choices([i[0] for i in ITEMS], weights=[i[1] for i in ITEMS])[0]
        self.views = {v for v in self.views if not v.is_finished()}
        view = Drop(self, item)
        description = 'First eligible player to claim wins!'
        if item == 'coal':
            description += '\nChoose coal in `/snow throw` to bypass Snow Daddy’s protection.'
        embed = discord.Embed(title=TITLES[item], description=description, color=SNOW_EMBED_COLOR)
        message = await channel.send(
            embed=embed, view=view, silent=True, allowed_mentions=discord.AllowedMentions.none(),
        )
        self.views.add(view)
        expires_at = message.created_at.timestamp() + DROP_LIFETIME
        source = f'Manual drop by {actor.mention}' if actor is not None else 'Automatic drop'
        audit_content = f'**Collectible dropped** in <#{channel.id}>. {TITLES[item]} · {source}'
        record_task = asyncio.create_task(self.record_drop(message, channel.guild, expires_at, audit_content))
        self.drop_record_tasks.add(record_task)
        record_task.add_done_callback(self.drop_record_tasks.discard)
        self.schedule_drop_cleanup(message, expires_at, view=view, record_task=record_task)
        await asyncio.shield(record_task)

    async def record_drop(self, message, guild, expires_at, audit_content):
        key = str(message.id)
        try:
            async with self.config.pending_drops() as pending:
                pending[key] = {'channel_id': message.channel.id, 'expires_at': expires_at}
            entry = await self.audit(guild, f'{audit_content} · [View drop]({message.jump_url})')
            if entry is not None:
                async with self.config.pending_drops() as pending:
                    pending[key]['audit_entry'] = {
                        'channel_id': entry.channel.id, 'message_id': entry.id, 'content': audit_content,
                    }
        except Exception:
            log.exception('Could not save cleanup record for snowball drop %s.', message.id)

    def schedule_drop_cleanup(self, message, expires_at, *, view=None, record_task=None):
        if message.id not in self.drop_cleanup_tasks:
            self.drop_cleanup_tasks[message.id] = asyncio.create_task(
                self.cleanup_drop(message, expires_at, view=view, record_task=record_task)
            )

    async def cleanup_drop(self, message, expires_at, *, view=None, record_task=None):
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
                    async with self.config.pending_drops() as pending:
                        record = pending.get(str(message.id))
                        if record is not None:
                            record['expires_at'] = expires_at
                    await asyncio.sleep(max(0, expires_at - time.time()))
                async with self.lock(message.guild.id):
                    view.stop()
                    self.views.discard(view)
            while True:
                try:
                    await message.delete()
                except discord.NotFound:
                    break
                except (discord.HTTPException, OSError):
                    log.warning('Could not delete expired snowball drop %s. Will retry.', message.id, exc_info=True)
                    await asyncio.sleep(DROP_CLEANUP_RETRY)
                else:
                    break

            if record_task is not None:
                await asyncio.shield(record_task)
            key = str(message.id)
            record = (await self.config.pending_drops()).get(key, {})
            entry = record.get('audit_entry')
            if entry is not None:
                channel = self.bot.get_partial_messageable(entry['channel_id'])
                log_message = channel.get_partial_message(entry['message_id'])
                try:
                    await log_message.edit(
                        content=f'🧊 {entry["content"]} · **Expired (deleted)**',
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.NotFound:
                    pass
                except discord.HTTPException:
                    log.warning('Could not update expired snowball drop log %s.', entry['message_id'], exc_info=True)
            async with self.config.pending_drops() as pending:
                pending.pop(key, None)
        finally:
            self.drop_cleanup_tasks.pop(message.id, None)

    async def loop(self):
        await self.bot.wait_until_red_ready()
        try:
            for message_id, record in (await self.config.pending_drops()).items():
                channel = self.bot.get_partial_messageable(record['channel_id'])
                message = channel.get_partial_message(int(message_id))
                self.schedule_drop_cleanup(message, record['expires_at'])
        except Exception:
            log.exception('Could not restore snowball drop cleanup.')
        due = {}
        while True:
            guilds = self.bot.guilds
            for guild_id in due.keys() - {guild.id for guild in guilds}:
                del due[guild_id]
            for guild in guilds:
                try:
                    await self.drop_if_due(guild, due)
                except Exception:
                    log.exception('Snowball drop scheduling failed in guild %s.', guild.id)
            await asyncio.sleep(5)

    async def drop_if_due(self, guild, due):
        settings = await self.config.guild(guild).all()
        hunt = self.hunt()
        if not settings['enabled'] or hunt is None:
            due.pop(guild.id, None)
            return

        now = time.monotonic()
        if guild.id not in due or now >= due[guild.id]:
            was_scheduled = guild.id in due
            due[guild.id] = now + random.randint(settings['minimum'], settings['maximum'])
            if not was_scheduled:
                return

            channel_ids = list(settings['channels'])
            random.shuffle(channel_ids)
            for channel_id in channel_ids:
                try:
                    channel = await hunt.resolve_drop_channel(guild, channel_id)
                    if not self.can_drop_in(hunt, channel, guild.me):
                        log.warning('Snowball drop channel %s is unavailable in guild %s.', channel_id, guild.id)
                        continue
                    await self.drop(channel)
                    return
                except (discord.HTTPException, discord.InvalidData, OSError):
                    log.warning('Could not send snowball drop in channel %s.', channel_id, exc_info=True)

    @staticmethod
    def can_drop_in(hunt, channel, bot_member):
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return False
        permissions = channel.permissions_for(bot_member)
        return hunt.can_send_in(channel, permissions) and permissions.embed_links

    @commands.hybrid_group(name='snow')
    @commands.guild_only()
    @discord.app_commands.guild_only()
    async def snow(self, ctx: commands.Context):
        """Snowball fight commands."""

    @snow.command(name='join', with_app_command=False)
    async def join(self, ctx: commands.Context):
        """Join the snowball fight."""
        await ctx.defer()
        async with self.lock(ctx.guild.id):
            if not await self.config.guild(ctx.guild).require_join():
                return await ctx.send('This server allows everyone to participate without joining.')
            await self.config.member(ctx.author).joined.set(True)
        await ctx.send('❄️ You joined the snowball fight!')

    @snow.command(name='leave', with_app_command=False)
    async def leave(self, ctx: commands.Context):
        """Leave the snowball fight and keep your inventory."""
        await ctx.defer()
        async with self.lock(ctx.guild.id):
            if not await self.config.guild(ctx.guild).require_join():
                return await ctx.send('This server allows everyone to participate without joining.')
            await self.config.member(ctx.author).joined.set(False)
        await ctx.send('You left the snowball fight. Your inventory is retained.')

    @snow.command(name='inventory')
    async def inventory(self, ctx: commands.Context):
        """Check your items and recoverable points."""
        private = ctx.interaction is not None
        if private:
            await ctx.defer(ephemeral=True)
        hunt = self.hunt()
        if hunt is None:
            return await ctx.send('Load HolidayHunt to view your inventory.', ephemeral=private)
        async with self.lock(ctx.guild.id):
            data = await self.config.member(ctx.author).all()
            score = await hunt.config.member(ctx.author).score()
            state = self.combat_state(score, data)
        await ctx.send(
            f"❄️ Snowballs: {data['snowballs']} | 🪨 Coal: {data['coal']} | ☕ Cocoa: {state['cocoa']} | "
            f"🛡️ Snow Daddy: {state['shield']} | Recoverable points: {state['lost']}",
            ephemeral=private,
        )

    @snow.command(name='add', with_app_command=False)
    @commands.mod()
    async def add_items(self, ctx, member: discord.Member, item: str, amount: int = 1):
        """Give a member snowballs, coal, cocoa, shields, or stashes (3 snowballs each)."""
        await self.adjust_inventory(ctx, member, item, amount, remove=False)

    @snow.command(name='remove', with_app_command=False)
    @commands.mod()
    async def remove_items(self, ctx, member: discord.Member, item: str, amount: int = 1):
        """Remove snowballs, coal, cocoa, shields, or stashes (3 snowballs each)."""
        await self.adjust_inventory(ctx, member, item, amount, remove=True)

    async def adjust_inventory(self, ctx, member, item, amount, *, remove):
        if amount <= 0:
            return await ctx.send('Enter a positive quantity.')
        item = item.casefold()
        aliases = {'snowball': 'snowballs', 'shields': 'shield', 'snowdaddy': 'shield', 'stashes': 'stash'}
        item = aliases.get(item, item)
        if item == 'stash':
            item, amount = 'snowballs', amount * 3
        if item not in ('snowballs', 'coal', 'cocoa', 'shield'):
            return await ctx.send('Choose snowballs, stash, coal, cocoa, or shield.')
        change = -amount if remove else amount
        async with self.lock(ctx.guild.id):
            limit = await self.config.guild(ctx.guild).inventory_limit()
            inventory = self.config.member(member).all
            if item in ('cocoa', 'shield'):
                hunt = self.hunt()
                if hunt is None:
                    return await ctx.send('Load HolidayHunt to adjust cocoa or shields.')
                legacy = await inventory()
                inventory = hunt.config.member(member).score
            else:
                legacy = None
            async with inventory() as data:
                state = self.combat_state(data, legacy) if legacy is not None else data
                before = state[item]
                after = before + change
                if after < 0:
                    error = f'Only {before} available. Nothing removed.'
                elif not remove and after > limit:
                    error = f'This would exceed the limit of {limit}. Current count is {before}. Nothing added.'
                else:
                    error = None
                    state[item] = after
        if error:
            return await ctx.send(error)
        message = f'{member.mention} · **{change:+d} {item}** · {before} → {after}'
        await self.audit(ctx.guild, f'**Inventory adjusted** by {ctx.author.mention} · {message}')
        await ctx.send(message, allowed_mentions=discord.AllowedMentions.none())

    async def inventory_rows(self, guild, hunt):
        """Combine member inventories and HolidayHunt combat data for this server."""
        async with self.lock(guild.id):
            inventories = await self.config.all_members(guild)
            scores = await hunt.config.all_members(guild)

        combat_states = {
            user_id: member['score']['snowballfight']
            for user_id, member in scores.items() if 'snowballfight' in member['score']
        }
        rows = {}
        for user_id in sorted(inventories.keys() | combat_states.keys()):
            inventory = inventories.get(user_id, {})
            state = combat_states.get(user_id, inventory)
            rows[user_id] = {
                'snowballs': inventory.get('snowballs', 0), 'coal': inventory.get('coal', 0),
                'cocoa': state.get('cocoa', 0), 'shields': state.get('shield', 0),
                'recoverable': state.get('lost', 0),
            }
        return rows

    @snow.command(name='leaderboard', with_app_command=False)
    @commands.mod()
    async def leaderboard(self, ctx: commands.Context, sort_by: str = 'snowballs', count: int = 10):
        """Rank 1–100 players by snowballs (default), coal, cocoa, shields, or recoverable points.

        Example: [p]snow leaderboard coal 25
        """
        if not 1 <= count <= 100:
            return await ctx.send('Choose between 1 and 100 entries.')
        labels = {
            'snowballs': '❄️ Snowballs', 'coal': '🪨 Coal', 'cocoa': '☕ Cocoa',
            'shields': '🛡️ Snow Daddy shields', 'recoverable': '❤️ Recoverable points',
        }
        sort_by = sort_by.casefold()
        sort_by = {'snowball': 'snowballs', 'shield': 'shields', 'lost': 'recoverable'}.get(sort_by, sort_by)
        if sort_by not in labels:
            return await ctx.send(f'Choose a ranking category: {", ".join(labels)}.')
        hunt = self.hunt()
        if hunt is None:
            return await ctx.send('Load HolidayHunt to view the SnowballFight leaderboard.')
        rows = await self.inventory_rows(ctx.guild, hunt)
        ranked = sorted(
            ((uid, row[sort_by]) for uid, row in rows.items() if row[sort_by] > 0),
            key=lambda entry: entry[1], reverse=True,
        )
        lines = [f'{rank}. <@{uid}> — **{amount}**' for rank, (uid, amount) in enumerate(ranked[:count], 1)]
        for page in pagify('\n'.join(lines) or 'No entries yet!', page_length=4000):
            embed = discord.Embed(
                title=f'{labels[sort_by]} leaderboard', description=page, color=SNOW_EMBED_COLOR,
            )
            await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @snow.command(name='exportinventory', aliases=['export'], with_app_command=False)
    @commands.guild_only()
    @commands.admin_or_permissions(administrator=True)
    async def export_inventory(self, ctx):
        """Download this server's SnowballFight inventories as a CSV."""
        hunt = self.hunt()
        if hunt is None:
            return await ctx.send('Load HolidayHunt to export SnowballFight inventories.')
        rows = await self.inventory_rows(ctx.guild, hunt)
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow(('user_id', 'snowballs', 'cocoa', 'snow_daddy_shields', 'recoverable_points', 'coal'))
        for uid, row in rows.items():
            writer.writerow((uid, row['snowballs'], row['cocoa'], row['shields'], row['recoverable'], row['coal']))
        await ctx.send(file=discord.File(
            io.BytesIO(output.getvalue().encode('utf-8')), filename='snowballfight-inventory.csv',
        ))

    @snow.command(name='throw')
    async def throw(self, ctx: commands.Context, target: discord.Member, item: Literal['snowball', 'coal'] = 'snowball'):
        """Throw a snowball or choose coal for 5× damage through Snow Daddy shields and immunity."""
        await ctx.defer()
        coal = item == 'coal'
        key = 'coal' if coal else 'snowballs'
        projectile = 'a lump of coal' if coal else 'a snowball'
        hunt = self.hunt()
        if not hunt or target.bot or target == ctx.author:
            return await ctx.send('Invalid target or HolidayHunt is not loaded.')
        async with self.lock(ctx.guild.id):
            s = await self.config.guild(ctx.guild).all()
            a = await self.config.member(ctx.author).all()
            t = await self.config.member(target).all()
            now = int(time.time())
            if not s['enabled'] or ctx.channel.id not in s['channels']:
                return await ctx.send('Snowball fights are not enabled here.')
            if s['require_join'] and not (a['joined'] and t['joined']):
                return await ctx.send('Both players must join the snowball fight first.')
            if not a[key]:
                return await ctx.send(f'You need {projectile} to throw.')
            target_score = hunt.config.member(target).score
            score = await target_score()
            state = self.combat_state(score, t)
            protected_until = self.immunity_expiry(state, s['test_mode_since'])
            if not coal and now < protected_until:
                return await self.send_art(
                    ctx, SHIELD_TITLE, self.shield_message(target, protected_until),
                    kind='shield', thumbnail=True,
                )
            ready_at = a['last_throw'] + s['throw_cooldown_seconds']
            if now < ready_at:
                return await ctx.send(f'You can throw again <t:{ready_at}:R>.')
            if score['points'] <= 0:
                return await ctx.send('That player has no points to lose.')

            roll = random.randrange(100)
            damage = s['damage'] if roll < 85 else (0 if roll < 90 else s['critical'])
            if coal:
                damage *= 5
            attacker = self.config.member(ctx.author)
            async with attacker.all() as data:
                data[key] -= 1
                data['last_throw'] = now

            loss = 0
            shield_blocked = False
            if not damage:
                title = '💨 Swing and a miss!'
            else:
                try:
                    async with target_score() as score:
                        state = self.combat_state(score, t)
                        if not coal and state['shield']:
                            shield_blocked = True
                            state['shield'] -= 1
                            immunity = s['shield_immunity_minutes'] * 60
                            if s['test_mode_since']:
                                immunity = TEST_IMMUNITY_SECONDS
                            state['protection_started_at'] = now
                            protected_until = now + immunity
                            state['protected_until'] = protected_until
                            title = SHIELD_TITLE
                        else:
                            points_before = score['points']
                            loss = min(max(0, points_before), damage)
                            points_after = points_before - loss
                            score['points'] = points_after
                            state['lost'] += loss
                            title = '💥 Critical hit!' if roll >= 90 else '🎯 Direct hit!'
                except Exception:
                    async with attacker.all() as data:
                        data[key] += 1
                        data['last_throw'] = a['last_throw']
                    raise
        desc = f'{ctx.author.mention} threw {projectile} at {target.mention}. **{loss} points lost.**'
        if shield_blocked and protected_until > now:
            desc += '\n' + self.shield_message(target, protected_until)
        audit_message = f'{ctx.author.mention} → {target.mention} · {item} · {title} · {loss} points lost'
        if loss:
            audit_message += f' · {points_before} → {points_after} points'
        await self.audit(ctx.guild, audit_message)
        artwork_kind = 'coal' if coal else None
        await self.send_art(ctx, title, desc, kind='shield' if shield_blocked else artwork_kind)

    @snow.command(name='cocoa')
    async def cocoa(self, ctx: commands.Context):
        """Use hot cocoa to recover points lost in the snowball fight."""
        await ctx.defer()
        hunt = self.hunt()
        if not hunt:
            return await ctx.send('HolidayHunt is not loaded.')
        async with self.lock(ctx.guild.id):
            s = await self.config.guild(ctx.guild).all()
            d = await self.config.member(ctx.author).all()
            if not s['enabled']:
                return await ctx.send('Cocoa recovery is disabled.')
            if s['require_join'] and not d['joined']:
                return await ctx.send('Join the snowball fight before using cocoa.')
            amount = 0
            async with hunt.config.member(ctx.author).score() as score:
                state = self.combat_state(score, d)
                if state['cocoa'] and state['lost']:
                    amount = min(s['recovery'], state['lost'])
                    points_before = score['points']
                    points_after = points_before + amount
                    score['points'] = points_after
                    state['cocoa'] -= 1
                    state['lost'] -= amount
            if not amount:
                return await ctx.send('You need an active event, cocoa and previously lost points.')
        await self.audit(
            ctx.guild, f'{ctx.author.mention} restored {amount} points with cocoa · {points_before} → {points_after} points',
        )
        await self.send_art(ctx, '☕ Warm and toasty!', f'Restored **{amount} points**.', kind='cocoa')

    async def audit(self, guild, text):
        try:
            channel = guild.get_channel(await self.config.guild(guild).audit())
            if channel:
                return await channel.send(
                    f'🧊 {text}', allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True,
                )
        except Exception:
            log.warning('Could not send a SnowballFight audit log in guild %s.', guild.id, exc_info=True)

    @staticmethod
    def settings_text(settings, *, channel_limit=30):
        status = 'on' if settings['enabled'] else 'off'
        audit = f'<#{settings["audit"]}>' if settings['audit'] else 'Off'
        participation = 'Join required' if settings['require_join'] else 'Open to everyone'
        test_mode = 'On (2-minute shield immunity)' if settings['test_mode_since'] else 'Off'
        channels = settings['channels']
        channel_list = '\n'.join(f'- <#{channel_id}>' for channel_id in channels[:channel_limit])
        if not channel_list:
            channel_list = 'No drop channels configured.'
        if channel_limit is not None and len(channels) > channel_limit:
            channel_list += f'\n…and {len(channels) - channel_limit} more. Use `snow settings` for the full list.'
        return (
            '**SnowballFight settings**\n'
            f'Snowball fights are **{status}**. '
            f'The drop interval is **{settings["minimum"]}–{settings["maximum"]} seconds**.\n'
            f'**Audit channel** {audit}\n'
            f'**Participation** {participation}\n'
            f'**Inventory limit** {settings["inventory_limit"]} per item\n'
            f'**Throw cooldown** {settings["throw_cooldown_seconds"]} seconds\n'
            f'**Snow Daddy immunity** {settings["shield_immunity_minutes"]} minutes\n'
            f'**Test mode** {test_mode}\n\n'
            f'**Drop and combat channels**\n{channel_list}'
        )

    @snow.command(name='panel', with_app_command=False, aliases=['settingspanel'])
    @commands.guild_only()
    @commands.admin_or_permissions(administrator=True)
    async def panel(self, ctx):
        """Open the interactive SnowballFight settings panel."""
        settings = await self.config.guild(ctx.guild).all()
        view = SnowballFightPanel(self)
        self.views = {active for active in self.views if not active.is_finished()}
        self.views.add(view)
        try:
            view.message = await ctx.send(
                self.settings_text(settings), view=view, allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            view.stop()
            self.views.discard(view)
            raise

    @snow.command(name='settings', with_app_command=False)
    @commands.guild_only()
    @commands.admin_or_permissions(administrator=True)
    async def show_settings(self, ctx):
        """Show event status, drop channels, interval, and audit channel."""
        settings = await self.config.guild(ctx.guild).all()
        for page in pagify(self.settings_text(settings, channel_limit=None)):
            await ctx.send(page, allowed_mentions=discord.AllowedMentions.none())

    async def add_drop_channels(self, guild, channel_ids):
        hunt = self.hunt()
        if hunt is None:
            return 'Load HolidayHunt first.'
        candidates = []
        unavailable = []
        for channel_id in channel_ids:
            try:
                channel = await hunt.resolve_drop_channel(guild, channel_id)
            except (discord.HTTPException, discord.InvalidData):
                unavailable.append(channel_id)
                continue
            if self.can_drop_in(hunt, channel, guild.me):
                candidates.append(channel_id)
            else:
                unavailable.append(channel_id)

        async with self.lock(guild.id), self.config.guild(guild).all() as settings:
            channels = settings['channels']
            added = list(dict.fromkeys(channel_id for channel_id in candidates if channel_id not in channels))
            settings['channels'] = [*channels, *added]

        mentions = ', '.join(f'<#{channel_id}>' for channel_id in added)
        message = f'Added {mentions}.' if added else 'No new drop channels added.'
        if unavailable:
            mentions = ', '.join(f'<#{channel_id}>' for channel_id in unavailable)
            message += f' I could not access or send snowball drops in {mentions}.'
        return message

    async def remove_drop_channels(self, guild, channel_ids):
        async with self.lock(guild.id), self.config.guild(guild).all() as settings:
            channels = settings['channels']
            remaining = [channel_id for channel_id in channels if channel_id not in channel_ids]
            removed = len(channels) - len(remaining)
            if not removed:
                return 'None of those channels are on the drop list.'
            settings['channels'] = remaining
            stopped = settings['enabled'] and not remaining
            if stopped:
                settings['enabled'] = False

        message = f'Removed {removed} drop channel(s).'
        if stopped:
            message += ' Snowball fights are now off.'
        return message

    async def start_event(self, guild, channels=None):
        hunt = self.hunt()
        if hunt is None:
            return 'Load HolidayHunt first.'
        if channels is not None:
            for channel in channels:
                if not self.can_drop_in(hunt, channel, guild.me):
                    return f'I need permission to view {channel.mention} and send snowball embeds there.'
        async with self.lock(guild.id), self.config.guild(guild).all() as settings:
            if channels is not None:
                settings['channels'] = list(dict.fromkeys(channel.id for channel in channels))
            if not settings['channels']:
                return 'Add a drop channel first.'
            settings['enabled'] = True
        return 'Snowball fights enabled.'

    async def stop_event(self, guild):
        async with self.lock(guild.id):
            await self.config.guild(guild).enabled.set(False)
        return 'Snowball fights and cocoa recovery disabled.'

    async def set_join_required(self, guild, required=None):
        async with self.lock(guild.id), self.config.guild(guild).all() as settings:
            if required is None:
                required = not settings['require_join']
            settings['require_join'] = required
        if required:
            return 'Players must now join before participating in SnowballFight.'
        return 'Everyone can now participate in SnowballFight without joining.'

    @snow.command(name='requirejoin', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def require_join(self, ctx, required: bool):
        """Set whether players must join before participating."""
        await ctx.send(await self.set_join_required(ctx.guild, required))

    async def set_inventory_limit(self, guild, limit):
        if limit < 1:
            return 'Enter an inventory limit of at least 1.'
        async with self.lock(guild.id):
            await self.config.guild(guild).inventory_limit.set(limit)
        return f'Inventory limit set to {limit} per item.'

    @snow.command(name='inventorylimit', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def inventory_limit(self, ctx, limit: int):
        """Set the maximum held per item type."""
        await ctx.send(await self.set_inventory_limit(ctx.guild, limit))

    async def set_throw_cooldown(self, guild, seconds):
        if seconds < 0:
            return 'Enter zero or more seconds for the throw cooldown.'
        async with self.lock(guild.id):
            await self.config.guild(guild).throw_cooldown_seconds.set(seconds)
        return f'Throw cooldown set to {seconds} seconds.' if seconds else 'Throw cooldown disabled.'

    @snow.command(name='cooldown', aliases=['throwcooldown'], with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def throw_cooldown(self, ctx, seconds: int):
        """Set seconds between throws per player. Use 0 to disable."""
        await ctx.send(await self.set_throw_cooldown(ctx.guild, seconds))

    async def set_shield_immunity(self, guild, minutes):
        if minutes < 0:
            return 'Enter zero or more minutes for Snow Daddy immunity.'
        async with self.lock(guild.id), self.config.guild(guild).all() as settings:
            settings['shield_immunity_minutes'] = minutes
        return f'Snow Daddy immunity set to {minutes} minute(s) after a shield block.'

    @snow.command(name='shieldimmunity', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def shield_immunity(self, ctx, minutes: int):
        """Set immunity after a Snow Daddy shield block, in minutes."""
        await ctx.send(await self.set_shield_immunity(ctx.guild, minutes))

    async def set_test_mode(self, guild, enabled=None):
        async with self.lock(guild.id), self.config.guild(guild).all() as settings:
            active_since = settings['test_mode_since']
            if enabled is None:
                enabled = not active_since
            settings['test_mode_since'] = (active_since or int(time.time())) if enabled else 0
        if enabled:
            return 'SnowballFight test mode is on. Shield immunity lasts 2 minutes.'
        return 'SnowballFight test mode is off. The configured shield duration applies.'

    @snow.command(name='testmode', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def test_mode(self, ctx, enabled: bool):
        """Turn the two-minute shield immunity test mode on or off."""
        await ctx.send(await self.set_test_mode(ctx.guild, enabled))

    @snow.command(name='start', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def start(self, ctx, *channels: discord.TextChannel | discord.Thread):
        """Enable snowball fights in the specified channels or the current channel."""
        await ctx.send(await self.start_event(ctx.guild, channels or (ctx.channel,)))

    @snow.command(name='stop', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def stop(self, ctx):
        """Disable snowball fights and cocoa recovery."""
        await ctx.send(await self.stop_event(ctx.guild))

    @snow.command(name='drop', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def manual(self, ctx, item: str = 'snowball', channel: discord.TextChannel | discord.Thread | None = None):
        """Drop a snowball, stash, cocoa, shield, or coal here or in a selected channel."""
        item = item.casefold()
        if item not in TITLES:
            return await ctx.send(f'Choose a drop item: {", ".join(TITLES)}.')
        hunt = self.hunt()
        if hunt is None or not await self.config.guild(ctx.guild).enabled():
            return await ctx.send('Load HolidayHunt and enable the snowball fight first.')
        channel = channel or ctx.channel
        if not self.can_drop_in(hunt, channel, ctx.me):
            return await ctx.send(f'I need permission to send snowball embeds in {channel.mention}.')
        await self.drop(channel, item, actor=ctx.author)

    async def configure_audit(self, guild, channel=None):
        if channel is not None:
            if not isinstance(channel, discord.TextChannel):
                return 'Select an accessible text channel for audit logs.'
            permissions = channel.permissions_for(guild.me)
            if not (permissions.view_channel and permissions.send_messages):
                return 'I need permission to view that channel and send audit messages there.'
        async with self.lock(guild.id):
            await self.config.guild(guild).audit.set(channel.id if channel else 0)
        return 'Audit channel configured.' if channel else 'Audit logging disabled.'

    @snow.command(name='artwork', aliases=['thumbnail'], with_app_command=False)
    @commands.guild_only()
    @commands.admin_or_permissions(administrator=True)
    async def artwork(self, ctx, action: str = ''):
        """Attach images to replace the random artwork selection, or use clear."""
        await self.configure_artwork(ctx, action)

    @snow.command(name='shieldartwork', with_app_command=False)
    @commands.guild_only()
    @commands.admin_or_permissions(administrator=True)
    async def shield_artwork(self, ctx, action: str = ''):
        """Attach images for Snow Daddy shield blocks, or use clear."""
        await self.configure_artwork(ctx, action, kind='shield')

    @snow.command(name='coalartwork', with_app_command=False)
    @commands.guild_only()
    @commands.admin_or_permissions(administrator=True)
    async def coal_artwork(self, ctx, action: str = ''):
        """Attach images to replace the random coal throw artwork, or use clear."""
        await self.configure_artwork(ctx, action, kind='coal')

    @snow.command(name='cocoaartwork', with_app_command=False)
    @commands.guild_only()
    @commands.admin_or_permissions(administrator=True)
    async def cocoa_artwork(self, ctx, action: str = ''):
        """Attach images for cocoa recovery, or use clear."""
        await self.configure_artwork(ctx, action, kind='cocoa')

    async def configure_artwork(self, ctx, action, *, kind=None):
        path = self.artwork_path(ctx.guild, kind=kind)
        attachments = ctx.message.attachments
        command_name = f'{kind}artwork' if kind else 'artwork'
        command = f'{ctx.clean_prefix}snow {command_name}'
        title = {
            None: 'SnowballFight artwork',
            'shield': 'Snow Daddy shield artwork',
            'coal': 'Coal throw artwork',
            'cocoa': 'Cocoa recovery artwork',
        }[kind]
        if action.casefold() == 'clear' and not attachments:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                await ctx.send('I could not remove the saved artwork.')
                return
            await ctx.send(f'{title} cleared.')
            return
        if action:
            await ctx.send(f'Attach images to `{command}` or use `{command} clear`.')
            return
        if not attachments:
            status = 'set' if path.is_file() else 'not set'
            await ctx.send(f'{title} is {status}. Attach images to `{command}` to replace the current set.')
            return

        images = []
        for index, attachment in enumerate(attachments, 1):
            if attachment.size > ARTWORK_LIMIT:
                await ctx.send(f'Image {index} is too large. Use images no larger than 512 KiB each.')
                return
            try:
                data = await attachment.read()
            except (discord.HTTPException, OSError):
                await ctx.send(f'I could not download image {index}. Try uploading the batch again.')
                return
            extension = artwork_extension(data)
            if len(data) > ARTWORK_LIMIT or extension is None:
                await ctx.send(f'Image {index} must be a PNG, JPEG, GIF, or WebP no larger than 512 KiB.')
                return
            images.append((f'{index}.{extension}', data))

        try:
            with TemporaryDirectory(dir=self.artwork_dir) as directory:
                temporary_path = Path(directory) / path.name
                with ZipFile(temporary_path, 'w') as archive:
                    for filename, data in images:
                        archive.writestr(filename, data)
                temporary_path.replace(path)
        except OSError:
            await ctx.send('I could not save the artwork. Try again later.')
            return
        await ctx.send(f'{title} saved with {len(images)} image(s).')

    @snow.command(name='audit', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def audit_channel(self, ctx, channel: discord.TextChannel):
        """Set the channel that receives combat and recovery logs."""
        await ctx.send(await self.configure_audit(ctx.guild, channel))

    async def set_interval(self, guild, minimum, maximum):
        if not 60 <= minimum <= maximum <= 86400:
            return 'Use 60 <= minimum <= maximum <= 86400 seconds.'
        async with self.lock(guild.id), self.config.guild(guild).all() as settings:
            settings['minimum'], settings['maximum'] = minimum, maximum
        return 'Interval updated for the next scheduling cycle.'

    @snow.command(name='storm', with_app_command=False)
    @commands.guild_only()
    @commands.admin_or_permissions(administrator=True)
    async def storm(
        self, ctx, channel: discord.TextChannel | discord.Thread, number: int = 10, item: str | None = None,
    ):
        """Drop multiple collectibles. Optionally specify snowball, stash, cocoa, shield, or coal."""
        if item is not None:
            item = item.casefold()
            if item not in TITLES:
                return await ctx.send(f'Choose a drop item: {", ".join(TITLES)}.')
        if number < 1:
            await ctx.send('Enter a positive number of drops.')
            return
        hunt = self.hunt()
        if hunt is None or not await self.config.guild(ctx.guild).enabled():
            await ctx.send('Load HolidayHunt and enable the snowball fight first.')
            return
        if not self.can_drop_in(hunt, channel, ctx.me):
            await ctx.send(f'I need permission to view {channel.mention} and send snowball embeds there.')
            return

        for posted in range(number):
            try:
                await self.drop(channel, item, actor=ctx.author)
            except (discord.HTTPException, OSError):
                log.warning('Could not finish storm in channel %s.', channel.id, exc_info=True)
                await ctx.send(f'The storm stopped after {posted} of {number} drops in {channel.mention}.')
                return

        await ctx.send(f'Posted {number} collectible drop(s) in {channel.mention}.', silent=True)

    @snow.command(name='interval', with_app_command=False)
    @commands.admin_or_permissions(administrator=True)
    async def interval(self, ctx, minimum: int, maximum: int):
        """Set the minimum and maximum drop interval in seconds."""
        await ctx.send(await self.set_interval(ctx.guild, minimum, maximum))
