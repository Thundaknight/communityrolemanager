"""/officer: assign officers, remove them, and raise or lower them to Officer+."""
from __future__ import annotations

from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands

from ..common import (
    LEVEL_LABEL,
    BotError,
    audit,
    change_roles,
    describe_officers,
    guild_autocomplete,
    guild_display,
    is_admin,
    officer_level,
    require_admin,
    require_guild,
    require_officer_plus,
    with_warnings,
)
from ..db import OFFICER, OFFICER_PLUS


@app_commands.guild_only()
class Officers(commands.GroupCog, group_name="officer", group_description="Manage guild officers"):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="add", description="Assign an officer to a guild")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def add(self, interaction: discord.Interaction, guild: str, member: discord.Member):
        row = await require_guild(self.bot, interaction, guild)
        await require_officer_plus(self.bot, interaction, row)
        if member.bot:
            raise BotError("Bots can't be officers.")
        existing = await self.bot.db.get_officer(row["id"], member.id)
        if existing is not None:
            raise BotError(f"{member.mention} is already an {LEVEL_LABEL[existing['level']]} of **{row['name']}**.")
        await self.bot.db.set_officer(interaction.guild_id, row["id"], member.id, OFFICER, interaction.user.id)
        warnings = await change_roles(
            member, add=[row["officer_role_id"]], reason=f"Officer of {row['name']}, added by {interaction.user}"
        )
        await audit(self.bot, interaction.guild, interaction.user, "Officer added", member.mention, guild_display(row))
        await interaction.response.send_message(
            with_warnings(f"{member.mention} is now an Officer of **{row['name']}**.", warnings),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="remove", description="Unassign an officer from a guild")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def remove(self, interaction: discord.Interaction, guild: str, member: discord.User):
        row = await require_guild(self.bot, interaction, guild)
        caller_is_admin = await require_officer_plus(self.bot, interaction, row)
        existing = await self.bot.db.get_officer(row["id"], member.id)
        # Their standing may come from the bot's list, from holding the officer role, or both.
        level = await officer_level(self.bot, member, row) if isinstance(member, discord.Member) else None
        level = level or (existing["level"] if existing else None)
        if level is None:
            raise BotError(f"{member.mention} is not an officer of **{row['name']}**.")
        if level == OFFICER_PLUS and not caller_is_admin:
            raise BotError("Only admins can remove an Officer+.")
        existing = existing or {"level": level}
        await self.bot.db.remove_officer(row["id"], member.id)
        warnings = []
        # `member` is a plain User when they have already left the server.
        if isinstance(member, discord.Member):
            warnings = await change_roles(
                member,
                remove=[row["officer_role_id"], row["officer_plus_role_id"]],
                reason=f"Removed as officer of {row['name']} by {interaction.user}",
            )
        await audit(
            self.bot,
            interaction.guild,
            interaction.user,
            "Officer removed",
            member.mention,
            f"{guild_display(row)} (was {LEVEL_LABEL[level]})",
        )
        await interaction.response.send_message(
            with_warnings(f"{member.mention} is no longer an officer of **{row['name']}**.", warnings),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="level", description="Raise an officer to Officer+ or lower them back")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def level(
        self,
        interaction: discord.Interaction,
        guild: str,
        member: discord.Member,
        level: Literal["officer", "officer+"],
    ):
        await require_admin(self.bot, interaction)
        row = await require_guild(self.bot, interaction, guild)
        if member.bot:
            raise BotError("Bots can't be officers.")
        target = OFFICER_PLUS if level == "officer+" else OFFICER
        existing = await self.bot.db.get_officer(row["id"], member.id)
        if existing is not None and existing["level"] == target:
            raise BotError(f"{member.mention} is already an {LEVEL_LABEL[target]} of **{row['name']}**.")
        await self.bot.db.set_officer(interaction.guild_id, row["id"], member.id, target, interaction.user.id)
        reason = f"{LEVEL_LABEL[target]} of {row['name']}, set by {interaction.user}"
        # An Officer+ always holds the ordinary officer role as well.
        if target == OFFICER_PLUS:
            warnings = await change_roles(
                member, add=[row["officer_role_id"], row["officer_plus_role_id"]], reason=reason
            )
        else:
            warnings = await change_roles(
                member, add=[row["officer_role_id"]], remove=[row["officer_plus_role_id"]], reason=reason
            )
        was = LEVEL_LABEL[existing["level"]] if existing else "not an officer"
        await audit(
            self.bot,
            interaction.guild,
            interaction.user,
            "Officer level changed",
            member.mention,
            f"{guild_display(row)}: {was} → {LEVEL_LABEL[target]}",
        )
        await interaction.response.send_message(
            with_warnings(f"{member.mention} is now an {LEVEL_LABEL[target]} of **{row['name']}**.", warnings),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="list", description="List a guild's officers")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def list_(self, interaction: discord.Interaction, guild: str):
        row = await require_guild(self.bot, interaction, guild)
        # Any officer of the guild, or an admin, may see who the officers are.
        if not await is_admin(self.bot, interaction.user):
            if await officer_level(self.bot, interaction.user, row) is None:
                raise BotError(f"Only admins and officers of **{row['name']}** can see this.")
        lines = await describe_officers(self.bot, interaction.guild, row)
        embed = discord.Embed(
            title=f"Officers of {row['name']}",
            description="\n".join(lines)[:4000] or "None assigned.",
            colour=discord.Colour.blurple(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot):
    await bot.add_cog(Officers(bot))
