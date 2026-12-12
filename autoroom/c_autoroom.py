"""The autoroom command."""

import datetime
from abc import ABC
from contextlib import suppress
from typing import Any

import discord
from redbot.core import commands
from redbot.core.utils.chat_formatting import error, humanize_timedelta

from .abc import MixinMeta
from .pcx_lib import Perms, SettingDisplay, delete

MAX_CHANNEL_NAME_LENGTH = 100
ROOM_MODES = {"allow": "Public", "lock": "Locked", "deny": "Private"}


class AutoRoomModePanel(discord.ui.View):
    """Persistent room-access control posted in owner-managed AutoRooms."""

    def __init__(self, cog: Any, access: str | None = None) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.access_select.options = [
            discord.SelectOption(label=label, value=value, default=value == access)
            for value, label in ROOM_MODES.items()
        ]

    @discord.ui.select(
        custom_id="autoroom:access",
        placeholder="Change room access",
    )
    async def access_select(
        self, interaction: discord.Interaction, select: discord.ui.Select
    ) -> None:
        await self.cog._panel_set_access(interaction, select.values[0])


class AutoRoomSettingsPanel(discord.ui.View):
    """Persistent additional controls posted in owner-managed AutoRooms."""

    def __init__(self, cog: Any) -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Allow",
        style=discord.ButtonStyle.success,
        custom_id="autoroom:allow",
    )
    async def allow_button(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        await self.cog._panel_start_target_selection(interaction, "allow")

    @discord.ui.button(
        label="Deny",
        style=discord.ButtonStyle.danger,
        custom_id="autoroom:deny",
    )
    async def deny_button(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        await self.cog._panel_start_target_selection(interaction, "deny")

    @discord.ui.button(
        label="Settings",
        style=discord.ButtonStyle.secondary,
        custom_id="autoroom:settings",
    )
    async def settings_button(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        await self.cog._panel_show_settings(interaction)

    @discord.ui.button(
        label="Commands",
        style=discord.ButtonStyle.secondary,
        custom_id="autoroom:commands",
    )
    async def commands_button(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        await self.cog._panel_show_commands(interaction)


class AutoRoomTargetView(discord.ui.View):
    """Ephemeral searchable user and role pickers for access changes."""

    def __init__(self, cog: Any, access: str) -> None:
        super().__init__(timeout=120)
        self.cog = cog
        self.access = access
        self.user_select = discord.ui.UserSelect(
            placeholder="Choose a member",
            min_values=1,
            max_values=1,
        )
        self.user_select.callback = self._select_user
        self.add_item(self.user_select)
        self.role_select = discord.ui.RoleSelect(
            placeholder="Or choose a role",
            min_values=1,
            max_values=1,
        )
        self.role_select.callback = self._select_role
        self.add_item(self.role_select)

    async def _select_user(self, interaction: discord.Interaction) -> None:
        await self.cog._panel_apply_target(
            interaction, self.access, self.user_select.values[0]
        )

    async def _select_role(self, interaction: discord.Interaction) -> None:
        await self.cog._panel_apply_target(
            interaction, self.access, self.role_select.values[0]
        )


class AutoRoomCommands(MixinMeta, ABC):
    """The autoroom command."""

    @commands.group(aliases=["vc"])
    @commands.guild_only()
    async def autoroom(self, ctx: commands.Context) -> None:
        """Manage your AutoRoom.

        For a quick rundown on how to manage your AutoRoom,
        check out [the readme](https://github.com/PhasecoreX/PCXCogs/tree/master/autoroom/README.md)
        """

    @autoroom.command(name="settings", aliases=["about", "info"])
    async def autoroom_settings(self, ctx: commands.Context) -> None:
        """Display current settings."""
        if not ctx.guild:
            return
        autoroom_channel, autoroom_info = await self._get_autoroom_channel_and_info(
            ctx, check_owner=False
        )
        if not autoroom_channel or not autoroom_info:
            return

        room_settings = SettingDisplay("Room Settings")
        if autoroom_info["owner"]:
            room_settings.add("Room Mode", ROOM_MODES.get(autoroom_info["room_mode"], "Unknown"))
        owner = ctx.guild.get_member(autoroom_info["owner"])
        if owner:
            room_settings.add(
                "Owner",
                owner.display_name,
            )
        else:
            room_settings.add(
                "Mode",
                "Server Managed",
            )

        source_channel = ctx.guild.get_channel(autoroom_info["source_channel"])
        if isinstance(source_channel, discord.VoiceChannel):
            member_roles = self.get_member_roles(source_channel)

            access_text = ""
            if member_roles:
                for role in member_roles:
                    autoroom_type = self._get_autoroom_type(autoroom_channel, role)
                    if not access_text:
                        access_text = autoroom_type
                    elif access_text != autoroom_type:
                        # Multiple member roles present, and we can't determine the autoroom type
                        access_text = "custom"
                        break
            else:
                access_text = self._get_autoroom_type(
                    autoroom_channel, autoroom_channel.guild.default_role
                )
            access_text = access_text.capitalize()
            if member_roles:
                access_text += ", only certain roles"
            room_settings.add("Access", access_text)
            if member_roles:
                room_settings.add(
                    "Member Roles", ", ".join(role.name for role in member_roles)
                )

        room_settings.add("Bitrate", f"{autoroom_channel.bitrate // 1000}kbps")
        room_settings.add(
            "Channel Age",
            humanize_timedelta(
                timedelta=datetime.datetime.now(datetime.UTC)
                - autoroom_channel.created_at
            ),
        )

        access_settings = SettingDisplay("Current Access Settings")
        allowed_members = []
        allowed_roles = []
        denied_members = []
        denied_roles = []
        for member_or_role in autoroom_channel.overwrites:
            if isinstance(member_or_role, discord.Role):
                if self.check_if_member_or_role_allowed(
                    autoroom_channel, member_or_role
                ):
                    allowed_roles.append(member_or_role)
                else:
                    denied_roles.append(member_or_role)
            elif isinstance(member_or_role, discord.Member):
                if self.check_if_member_or_role_allowed(
                    autoroom_channel, member_or_role
                ):
                    allowed_members.append(member_or_role)
                else:
                    denied_members.append(member_or_role)

        if allowed_members:
            access_settings.add(
                "Allowed Members",
                ", ".join(member.display_name for member in allowed_members),
            )
        if allowed_roles:
            access_settings.add(
                "Allowed Roles", ", ".join(role.name for role in allowed_roles)
            )
        if denied_members:
            access_settings.add(
                "Denied Members",
                ", ".join(member.display_name for member in denied_members),
            )
        if denied_roles:
            access_settings.add(
                "Denied Roles", ", ".join(role.name for role in denied_roles)
            )

        await ctx.send(str(room_settings.display(access_settings)))

    @autoroom.command(name="name")
    async def autoroom_name(self, ctx: commands.Context, *, name: str) -> None:
        """Change the name of your AutoRoom."""
        if not ctx.guild:
            return
        autoroom_channel, autoroom_info = await self._get_autoroom_channel_and_info(ctx)
        if not autoroom_channel or not autoroom_info:
            return

        if len(name) > MAX_CHANNEL_NAME_LENGTH:
            name = name[:MAX_CHANNEL_NAME_LENGTH]
        if name != autoroom_channel.name:
            bucket = self.bucket_autoroom_name.get_bucket(autoroom_channel)
            if bucket:
                retry_after = bucket.update_rate_limit()
                if retry_after:
                    per_display = bucket.per - self.extra_channel_name_change_delay
                    hint_text = error(
                        f"{ctx.message.author.mention}, you can only modify an AutoRoom name **{bucket.rate}** times "
                        f"every **{humanize_timedelta(seconds=per_display)}** with this command. "
                        f"You can try again in **{humanize_timedelta(seconds=max(1, int(min(per_display, retry_after))))}**."
                        "\n\n"
                        "Alternatively, you can modify the channel yourself by either right clicking the channel on "
                        "desktop or by long pressing it on mobile."
                    )
                    if ctx.guild.mfa_level:
                        hint_text += (
                            " Do note that since this server has 2FA enabled, you will need it enabled "
                            "on your account to modify the channel in this way."
                        )
                    hint = await ctx.send(hint_text)
                    await delete(ctx.message, delay=30)
                    await delete(hint, delay=30)
                    return
                await autoroom_channel.edit(
                    name=name, reason="AutoRoom: User edit room info"
                )
        await ctx.tick()
        await delete(ctx.message, delay=5)

    @autoroom.command(name="bitrate", aliases=["kbps"])
    async def autoroom_bitrate(self, ctx: commands.Context, kbps: int) -> None:
        """Change the bitrate of your AutoRoom."""
        if not ctx.guild:
            return
        autoroom_channel, autoroom_info = await self._get_autoroom_channel_and_info(ctx)
        if not autoroom_channel or not autoroom_info:
            return

        bps = max(8000, min(int(ctx.guild.bitrate_limit), kbps * 1000))
        if bps != autoroom_channel.bitrate:
            await autoroom_channel.edit(
                bitrate=bps, reason="AutoRoom: User edit room info"
            )
        await ctx.tick()
        await delete(ctx.message, delay=5)

    @autoroom.command(name="users", aliases=["userlimit"])
    async def autoroom_users(self, ctx: commands.Context, user_limit: int) -> None:
        """Change the user limit of your AutoRoom."""
        autoroom_channel, autoroom_info = await self._get_autoroom_channel_and_info(ctx)
        if not autoroom_channel or not autoroom_info:
            return

        limit = max(0, min(99, user_limit))
        if limit != autoroom_channel.user_limit:
            await autoroom_channel.edit(
                user_limit=limit, reason="AutoRoom: User edit room info"
            )
        await ctx.tick()
        await delete(ctx.message, delay=5)

    @autoroom.command()
    async def claim(self, ctx: commands.Context) -> None:
        """Claim ownership of this AutoRoom."""
        if not ctx.guild:
            return
        new_owner = ctx.message.author
        if not isinstance(new_owner, discord.Member):
            return
        autoroom_channel, autoroom_info = await self._get_autoroom_channel_and_info(
            ctx, check_owner=False
        )
        if not autoroom_channel or not autoroom_info:
            return
        bucket = self.bucket_autoroom_owner_claim.get_bucket(autoroom_channel)
        old_owner = ctx.guild.get_member(autoroom_info["owner"])
        denied_message = ""

        if (
            not await self.is_mod_or_mod_role(new_owner)
            and not await self.is_admin_or_admin_role(new_owner)
            and new_owner != ctx.guild.owner
        ):
            if old_owner and old_owner in autoroom_channel.members:
                denied_message = (
                    "you can only claim ownership once the AutoRoom Owner has left"
                )
            elif bucket:
                retry_after = bucket.update_rate_limit()
                if retry_after:
                    denied_message = f"you must wait **{humanize_timedelta(seconds=max(retry_after, 1))}** before claiming ownership, in case the previous AutoRoom Owner comes back"

        if denied_message:
            await self._send_temp_error_message(ctx, denied_message)
            return

        source_channel = ctx.guild.get_channel(autoroom_info["source_channel"])
        asc = await self.get_autoroom_source_config(source_channel)
        if not asc:
            await self._send_temp_error_message(
                ctx,
                "it seems like the AutoRoom Source this AutoRoom was made from "
                "no longer exists. Because of that, I can no longer modify this AutoRoom.",
            )
            return
        perms = Perms(autoroom_channel.overwrites)
        if old_owner:
            perms.overwrite(old_owner, asc["perms"]["allow"])
        perms.update(new_owner, asc["perms"]["owner"])
        if perms.modified:
            await autoroom_channel.edit(
                overwrites=perms.overwrites or {},
                reason="AutoRoom: Ownership claimed",
            )
        await self.config.channel(autoroom_channel).owner.set(new_owner.id)

        legacy_text_channel = await self.get_autoroom_legacy_text_channel(
            autoroom_channel
        )
        if legacy_text_channel:
            legacy_text_perms = Perms(legacy_text_channel.overwrites)
            if old_owner:
                if old_owner in autoroom_channel.members:
                    legacy_text_perms.overwrite(old_owner, self.perms_legacy_text_allow)
                else:
                    legacy_text_perms.overwrite(old_owner, self.perms_legacy_text_reset)
            legacy_text_perms.update(new_owner, self.perms_autoroom_owner_legacy_text)
            if legacy_text_perms.modified:
                await legacy_text_channel.edit(
                    overwrites=(legacy_text_perms.overwrites or {}),
                    reason="AutoRoom: Ownership claimed (legacy text channel)",
                )

        if bucket:
            bucket.reset()
        await ctx.tick()
        await delete(ctx.message, delay=5)

    @autoroom.command()
    async def public(self, ctx: commands.Context) -> None:
        """Make your AutoRoom public."""
        await self._process_allow_deny(ctx, "allow")

    @autoroom.command()
    async def locked(self, ctx: commands.Context) -> None:
        """Lock your AutoRoom (visible, but no one can join)."""
        await self._process_allow_deny(ctx, "lock")

    @autoroom.command()
    async def private(self, ctx: commands.Context) -> None:
        """Make your AutoRoom private."""
        await self._process_allow_deny(ctx, "deny")

    @autoroom.command(aliases=["add"])
    async def allow(
        self, ctx: commands.Context, member_or_role: discord.Role | discord.Member
    ) -> None:
        """Allow a user (or role) into your AutoRoom."""
        await self._process_allow_deny(ctx, "allow", member_or_role=member_or_role)

    @autoroom.command(aliases=["ban", "block"])
    async def deny(
        self, ctx: commands.Context, member_or_role: discord.Role | discord.Member
    ) -> None:
        """Deny a user (or role) from accessing your AutoRoom.

        If the user is already in your AutoRoom, they will be disconnected.

        If a user is no longer able to access the room due to denying a role,
        they too will be disconnected. Keep in mind that if the server is using
        member roles, denying roles will probably not work as expected.
        """
        await self._process_allow_deny(ctx, "deny", member_or_role=member_or_role)

    async def _process_allow_deny(
        self,
        ctx: commands.Context,
        access: str,
        *,
        member_or_role: discord.Role | discord.Member | None = None,
    ) -> bool:
        """Apply an allow/deny command and send command-specific feedback."""
        if not ctx.guild:
            return False
        autoroom_channel, autoroom_info = await self._get_autoroom_channel_and_info(ctx)
        if not autoroom_channel or not autoroom_info:
            return False
        if not isinstance(ctx.author, discord.Member):
            return False

        succeeded, denied_message = await self._apply_allow_deny(
            autoroom_channel,
            autoroom_info,
            ctx.author,
            access,
            member_or_role,
        )
        if not succeeded:
            await self._send_temp_error_message(
                ctx, denied_message or "I could not change this AutoRoom's access."
            )
            return False

        await ctx.tick()
        await delete(ctx.message, delay=5)
        return True

    async def _apply_allow_deny(
        self,
        autoroom_channel: discord.VoiceChannel,
        autoroom_info: dict[str, Any],
        actor: discord.Member,
        access: str,
        member_or_role: discord.Role | discord.Member | None = None,
    ) -> tuple[bool, str | None]:
        """Apply access overwrites and return a user-facing error when rejected."""
        guild = autoroom_channel.guild
        if not autoroom_channel.permissions_for(autoroom_channel.guild.me).manage_roles:
            return (
                False,
                "I do not have the required permissions to do this. "
                "Please let the staff know about this!",
            )

        source_channel = guild.get_channel(autoroom_info["source_channel"])
        if not isinstance(source_channel, discord.VoiceChannel):
            return (
                False,
                "it seems like the AutoRoom Source this AutoRoom was made from "
                "no longer exists. Because of that, I can no longer modify this AutoRoom.",
            )

        asc = await self.get_autoroom_source_config(source_channel)
        if not asc:
            return (
                False,
                "it seems like the AutoRoom Source this AutoRoom was made from "
                "no longer exists. Because of that, I can no longer modify this AutoRoom.",
            )

        roles_mode = asc["permission_mode"] == "roles"
        member_roles = [] if roles_mode else self.get_member_roles(source_channel)

        protected_roles = await self.get_bot_roles(guild)
        if await self.config.guild(guild).mod_access():
            protected_roles += await self.bot.get_mod_roles(guild)
        if await self.config.guild(guild).admin_access():
            protected_roles += await self.bot.get_admin_roles(guild)

        perms = Perms(autoroom_channel.overwrites)

        denied_message = ""
        to_modify = [member_or_role]
        update_role_access = member_or_role is None and roles_mode
        if not member_or_role:
            to_modify = [guild.default_role]
            if not update_role_access and member_roles:
                to_modify = member_roles
            if update_role_access and access != "allow":
                reset_allow = dict.fromkeys(asc["perms"]["allow"])
                for role_id in asc["role_access_allow"]:
                    role = guild.get_role(role_id)
                    if role and role not in protected_roles:
                        perms.update(role, reset_allow)
            if access != "allow":
                for member in autoroom_channel.members:
                    perms.update(member, asc["perms"]["allow"])
        elif access == "allow":
            if roles_mode:
                target_roles = (
                    member_or_role.roles
                    if isinstance(member_or_role, discord.Member)
                    else [member_or_role]
                )
                default_role_id = guild.default_role.id
                target_role_ids = {role.id for role in target_roles} - {default_role_id}
                allowed_roles = set(asc["role_access_allow"])
                allowed_roles.update(role.id for role in protected_roles)
                denied_roles = set(asc["role_access_deny"])

                # An explicit role allow takes precedence over the @everyone rule.
                if not target_role_ids.intersection(allowed_roles) and (
                    default_role_id in denied_roles
                    or target_role_ids.intersection(denied_roles)
                ):
                    denied_message = "the configured AutoRoom role rules don't allow this target."
            # In Clone mode, retain the source channel eligibility checks.
            elif isinstance(
                member_or_role, discord.Role
            ) and member_or_role in await self.get_bot_roles(guild):
                pass
            # Allow a specific user
            # - check if they have "connect" perm in the source channel
            # - works for both deny everyone with allowed roles/users, and allow everyone with denied roles/users
            # Allow a specific role
            # - Make sure that the role isn't specifically denied on the source channel
            elif not self.check_if_member_or_role_allowed(
                source_channel, member_or_role
            ):
                user_role = "user"
                them_it = "them"
                if isinstance(member_or_role, discord.Role):
                    user_role = "role"
                    them_it = "it"
                denied_message = (
                    f"since that {user_role} is not allowed to connect to the AutoRoom Source "
                    f"that this AutoRoom was made from, I can't allow {them_it} here either."
                )
            # Allow a specific role part 2
            # - Check that the role is equal to or above the lowest allowed (member) role on the source channel
            elif (
                isinstance(member_or_role, discord.Role)
                and member_roles
                and member_or_role.position < min(role.position for role in member_roles)
            ):
                denied_message = "this AutoRoom is using member roles, so I can't allow a lower hierarchy role."
        # Deny a specific user
        # - check that they aren't a mod/admin/owner/autoroom owner/bot itself, then deny user
        # Deny a specific role
        # - Check that it isn't a mod/admin role, then deny role
        elif member_or_role == guild.me:
            denied_message = "why would I deny myself from entering your AutoRoom?"
        elif member_or_role == actor:
            denied_message = "don't be so hard on yourself! This is your AutoRoom!"
        elif member_or_role == guild.owner:
            denied_message = (
                "I don't know if you know this, but that's the server owner... "
                "I can't deny them from entering your AutoRoom."
            )
        elif isinstance(member_or_role, discord.Role) and member_or_role in protected_roles:
            denied_message = "that's a server-wide access role, so I can't deny it from entering your AutoRoom."
        elif (
            isinstance(member_or_role, discord.Member)
            and member_or_role.bot
            and any(role in protected_roles for role in member_or_role.roles)
        ):
            denied_message = "that bot has a server-wide access role, so I can't deny it from entering your AutoRoom."
        elif await self.is_admin_or_admin_role(member_or_role):
            role_suffix = " role" if isinstance(member_or_role, discord.Role) else ""
            denied_message = f"that's an admin{role_suffix}, so I can't deny them from entering your AutoRoom."
        elif await self.is_mod_or_mod_role(member_or_role):
            role_suffix = " role" if isinstance(member_or_role, discord.Role) else ""
            denied_message = f"that's a moderator{role_suffix}, so I can't deny them from entering your AutoRoom."

        if denied_message:
            return False, denied_message

        for target in to_modify:
            if isinstance(target, discord.Member | discord.Role):
                if (
                    not member_or_role
                    and isinstance(target, discord.Role)
                    and target in protected_roles
                    and access in ("deny", "lock")
                ):
                    perms.update(target, asc["perms"]["allow"])
                else:
                    perms.update(target, asc["perms"][access])
            if isinstance(target, discord.Member):
                async with self.config.channel(
                    autoroom_channel
                ).denied() as denied_users:
                    if access == "deny" and target.id not in denied_users:
                        denied_users.append(target.id)
                    elif access == "allow" and target.id in denied_users:
                        denied_users.remove(target.id)
        if update_role_access and access == "allow":
            # Apply configured rules after the base access, including any @everyone rule.
            for rule in ("allow", "deny"):
                for role_id in asc[f"role_access_{rule}"]:
                    role = guild.get_role(role_id)
                    if role and role not in protected_roles:
                        perms.update(role, asc["perms"][rule])
        if perms.modified:
            await autoroom_channel.edit(
                overwrites=perms.overwrites or {},
                reason="AutoRoom: Permission change",
            )
        if member_or_role is None:
            await self.config.channel(autoroom_channel).room_mode.set(access)
        if access == "deny" and member_or_role is not None:
            if autoroom_channel.permissions_for(guild.me).move_members:
                for member in autoroom_channel.members:
                    if not autoroom_channel.permissions_for(member).connect:
                        await member.move_to(None, reason="AutoRoom: Deny user")
        return True, None

    async def _get_panel_autoroom(
        self, interaction: discord.Interaction
    ) -> tuple[discord.VoiceChannel | None, dict[str, Any] | None, str | None]:
        """Resolve and authorize the AutoRoom for a panel interaction."""
        guild = interaction.guild
        if not guild or not isinstance(interaction.user, discord.Member):
            return None, None, "this panel can only be used in a server."

        panel_channel = interaction.channel
        autoroom_channel = (
            panel_channel
            if isinstance(panel_channel, discord.VoiceChannel)
            else None
        )
        if isinstance(panel_channel, discord.TextChannel):
            all_channels = await self.config.all_channels()
            for voice_channel_id, settings in all_channels.items():
                if settings.get("associated_text_channel") == panel_channel.id:
                    voice_channel = guild.get_channel(int(voice_channel_id))
                    if isinstance(voice_channel, discord.VoiceChannel):
                        autoroom_channel = voice_channel
                        break

        autoroom_info = await self.get_autoroom_info(autoroom_channel)
        if not autoroom_channel or not autoroom_info:
            return None, None, "this channel is not an AutoRoom."
        if interaction.user.id != autoroom_info["owner"]:
            return None, None, "only the AutoRoom owner can use these controls."
        return autoroom_channel, autoroom_info, None

    async def _panel_set_access(
        self, interaction: discord.Interaction, access: str
    ) -> None:
        """Handle a room access selection."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        autoroom_channel, autoroom_info, message = await self._get_panel_autoroom(
            interaction
        )
        if message:
            await interaction.edit_original_response(content=message)
            return

        succeeded, message = await self._apply_allow_deny(
            autoroom_channel,
            autoroom_info,
            interaction.user,
            access,
        )
        if not succeeded:
            await interaction.edit_original_response(content=message)
            return

        if interaction.message:
            with suppress(discord.HTTPException):
                await interaction.message.edit(view=AutoRoomModePanel(self, access))

        access_name = ROOM_MODES[access].lower()
        await interaction.edit_original_response(
            content=f"Room access changed to **{access_name}**."
        )

    async def _panel_start_target_selection(
        self, interaction: discord.Interaction, access: str
    ) -> None:
        """Open ephemeral searchable user and role selectors."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        _autoroom_channel, _autoroom_info, message = await self._get_panel_autoroom(
            interaction
        )
        if message:
            await interaction.edit_original_response(content=message)
            return

        action = "allow" if access == "allow" else "deny"
        await interaction.edit_original_response(
            content=f"Choose a member or role to {action}.",
            view=AutoRoomTargetView(self, action),
        )

    async def _panel_apply_target(
        self,
        interaction: discord.Interaction,
        access: str,
        target: discord.Member | discord.Role,
    ) -> None:
        """Apply an allow/deny selection and respond privately."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        autoroom_channel, autoroom_info, message = await self._get_panel_autoroom(
            interaction
        )
        if message:
            await interaction.edit_original_response(content=message, view=None)
            return

        succeeded, message = await self._apply_allow_deny(
            autoroom_channel,
            autoroom_info,
            interaction.user,
            access,
            target,
        )
        if not succeeded:
            await interaction.edit_original_response(content=message, view=None)
            return

        action = "Allowed" if access == "allow" else "Denied"
        await interaction.edit_original_response(
            content=f"{action} {target.mention}.",
            view=None,
        )

    async def _panel_show_commands(self, interaction: discord.Interaction) -> None:
        """Show room-management commands privately."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        _autoroom_channel, _autoroom_info, message = await self._get_panel_autoroom(
            interaction
        )
        if message:
            await interaction.edit_original_response(content=message)
            return

        prefixes = await self.bot.get_valid_prefixes(interaction.guild)
        bot_id = self.bot.user.id
        mention_prefixes = (f"<@{bot_id}> ", f"<@!{bot_id}> ")
        prefix = next((value for value in prefixes if value not in mention_prefixes), prefixes[0])
        command = f"{prefix}autoroom"

        await interaction.edit_original_response(
            content=(
                "**AutoRoom commands**\n"
                f"`{command} settings` - View room access and settings.\n"
                f"`{command} name <name>` - Rename the room.\n"
                f"`{command} bitrate <kbps>` - Change the bitrate.\n"
                f"`{command} users <limit>` - Set the user limit (0 removes it).\n"
                f"`{command} public` / `{command} locked` / `{command} private` - Change room access.\n"
                f"`{command} allow <member or role>` - Allow someone into the room.\n"
                f"`{command} deny <member or role>` - Deny someone from the room."
            )
        )

    async def _panel_show_settings(self, interaction: discord.Interaction) -> None:
        """Show a concise private snapshot of the current room settings."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        autoroom_channel, autoroom_info, message = await self._get_panel_autoroom(
            interaction
        )
        if message:
            await interaction.edit_original_response(content=message)
            return

        settings = SettingDisplay("Room Settings")
        settings.add("Owner", interaction.user.display_name)
        settings.add("Name", autoroom_channel.name)
        settings.add("Room Mode", ROOM_MODES.get(autoroom_info["room_mode"], "Unknown"))
        settings.add(
            "Access",
            self._get_autoroom_type(
                autoroom_channel, interaction.guild.default_role
            ).capitalize(),
        )
        settings.add("Bitrate", f"{autoroom_channel.bitrate // 1000}kbps")
        settings.add(
            "User Limit",
            str(autoroom_channel.user_limit)
            if autoroom_channel.user_limit
            else "None",
        )

        allowed = []
        denied = []
        for target in autoroom_channel.overwrites:
            if isinstance(target, discord.Role | discord.Member):
                if self.check_if_member_or_role_allowed(autoroom_channel, target):
                    allowed.append(target)
                else:
                    denied.append(target)
        if allowed:
            settings.add(
                "Allowed",
                ", ".join(
                    target.display_name
                    if isinstance(target, discord.Member)
                    else target.name
                    for target in allowed
                ),
            )
        if denied:
            settings.add(
                "Denied",
                ", ".join(
                    target.display_name
                    if isinstance(target, discord.Member)
                    else target.name
                    for target in denied
                ),
            )

        await interaction.edit_original_response(
            content=str(settings.display())[:1900]
        )

    @staticmethod
    def _get_current_voice_channel(
        member: discord.Member | discord.User,
    ) -> discord.VoiceChannel | None:
        """Get the members current voice channel, or None if not in a voice channel."""
        if (
            isinstance(member, discord.Member)
            and member.voice
            and isinstance(member.voice.channel, discord.VoiceChannel)
        ):
            return member.voice.channel
        return None

    async def _get_autoroom_channel_and_info(
        self, ctx: commands.Context, *, check_owner: bool = True
    ) -> tuple[discord.VoiceChannel | None, dict[str, Any] | None]:
        autoroom_channel = self._get_current_voice_channel(ctx.message.author)
        autoroom_info = await self.get_autoroom_info(autoroom_channel)
        if not autoroom_info:
            await self._send_temp_error_message(ctx, "you are not in an AutoRoom.")
            return None, None
        if check_owner and ctx.message.author.id != autoroom_info["owner"]:
            reason_server = ""
            if not autoroom_info["owner"]:
                reason_server = " (it is a server AutoRoom)"
            await self._send_temp_error_message(
                ctx, f"you are not the owner of this AutoRoom{reason_server}."
            )
            return None, None
        return autoroom_channel, autoroom_info

    @staticmethod
    def _get_autoroom_type(autoroom: discord.VoiceChannel, role: discord.Role) -> str:
        """Get the type of access a role has in an AutoRoom (public, locked, private, etc)."""
        view_channel = role.permissions.view_channel
        connect = role.permissions.connect
        if role in autoroom.overwrites:
            overwrites_allow, overwrites_deny = autoroom.overwrites[role].pair()
            if overwrites_allow.view_channel:
                view_channel = True
            if overwrites_allow.connect:
                connect = True
            if overwrites_deny.view_channel:
                view_channel = False
            if overwrites_deny.connect:
                connect = False
        if not view_channel and not connect:
            return "private"
        if view_channel and not connect:
            return "locked"
        return "public"

    async def _send_temp_error_message(
        self, ctx: commands.Context, message: str
    ) -> None:
        """Send an error message that deletes itself along with the context message."""
        hint = await ctx.send(error(f"{ctx.message.author.mention}, {message}"))
        await delete(ctx.message, delay=10)
        await delete(hint, delay=10)
