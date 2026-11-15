"""/config: server-wide settings (audit log channel, extra admin role, stats channel)."""
from __future__ import annotations

from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from ..common import BotError, audit, require_admin


@app_commands.guild_only()
class ConfigCog(commands.GroupCog, group_name="config", group_description="Server-wide bot settings"):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="auditlog", description="Set the channel where every bot action is logged")
    async def auditlog(self, interaction: discord.Interaction, channel: discord.TextChannel):
        await require_admin(self.bot, interaction)
        perms = channel.permissions_for(interaction.guild.me)
        if not (perms.view_channel and perms.send_messages and perms.embed_links):
            raise BotError(f"I can't post in {channel.mention}. I need View Channel, Send Messages and Embed Links there.")
        await self.bot.db.set_setting(interaction.guild_id, "audit_channel_id", channel.id)
        await audit(self.bot, interaction.guild, interaction.user, "Audit log channel set", channel.mention)
        await interaction.response.send_message(f"Audit log will be posted in {channel.mention}.", ephemeral=True)

    @app_commands.command(name="statschannel", description="Limit /player stats to one channel (empty to allow anywhere)")
    async def statschannel(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
        await require_admin(self.bot, interaction)
        if channel is not None:
            perms = channel.permissions_for(interaction.guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                raise BotError(f"I can't post in {channel.mention}. I need View Channel, Send Messages and Embed Links there.")
        await self.bot.db.set_setting(interaction.guild_id, "stats_channel_id", channel.id if channel else None)
        await audit(
            self.bot, interaction.guild, interaction.user, "Stats channel set", channel.mention if channel else "cleared"
        )
        text = (
            f"`/player stats` can now only be used in {channel.mention}."
            if channel
            else "`/player stats` can be used in any channel again."
        )
        await interaction.response.send_message(text, ephemeral=True)

    @app_commands.command(name="adminrole", description="Set an extra role that counts as bot admin (empty to clear)")
    async def adminrole(self, interaction: discord.Interaction, role: Optional[discord.Role] = None):
        # Only real Manage Server holders may change who counts as admin.
        if not interaction.user.guild_permissions.manage_guild:
            raise BotError("Only members with Manage Server can change the admin role.")
        if role is not None and role.is_default():
            raise BotError("@everyone can't be the admin role.")
        await self.bot.db.set_setting(interaction.guild_id, "admin_role_id", role.id if role else None)
        await audit(
            self.bot, interaction.guild, interaction.user, "Admin role set", role.mention if role else "cleared"
        )
        text = f"{role.mention} now counts as bot admin." if role else "Extra admin role cleared."
        await interaction.response.send_message(
            text + " Members with Manage Server are always admins.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="show", description="Show the current server-wide settings")
    async def show(self, interaction: discord.Interaction):
        await require_admin(self.bot, interaction)
        s = await self.bot.db.get_settings(interaction.guild_id)
        embed = discord.Embed(title="Bot settings", colour=discord.Colour.blurple())
        embed.add_field(
            name="Audit log", value=f"<#{s['audit_channel_id']}>" if s["audit_channel_id"] else "not set"
        )
        embed.add_field(
            name="Stats channel", value=f"<#{s['stats_channel_id']}>" if s["stats_channel_id"] else "any channel"
        )
        embed.add_field(name="Admin role", value=f"<@&{s['admin_role_id']}>" if s["admin_role_id"] else "not set")
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot):
    await bot.add_cog(ConfigCog(bot))
