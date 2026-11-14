"""/alt: extra characters ("alts") for a player who is already on a guild's roster.

An alt hangs off the player's main registration in the same guild, so it can only be added after
the player is registered there (through an application or /addplayer). Players manage their own
alts; officers of the guild and admins can manage anyone's. Alts have no Discord role of their
own, they are only recorded so officers can see which characters belong to whom, and so the
roster check recognises them instead of reporting them as unregistered.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from ..checkers import check_player, get_checker, normalize_name
from ..common import BotError, audit, guild_autocomplete, guild_display, is_officer_or_admin, require_guild
from .players import EXTRA_HELP, build_identity, describe_extra

log = logging.getLogger("rolebot")

CHECK_TIMEOUT = 30  # seconds allowed for the in-game lookup


async def resolve_target(bot, interaction: discord.Interaction, guild_row, member: Optional[discord.User]):
    """Whose alts the caller means. Others' alts need officer/admin rights for the guild."""
    target = member or interaction.user
    if target.id != interaction.user.id and not await is_officer_or_admin(bot, interaction.user, guild_row["id"]):
        raise BotError(
            f"Only officers of **{guild_row['name']}** and admins can manage other people's alts. "
            "Leave `member` empty to manage your own."
        )
    return target


async def require_main(bot, guild_row, target) -> None:
    if await bot.db.get_member(guild_row["id"], target.id) is None:
        raise BotError(
            f"{target.mention} isn't registered in **{guild_row['name']}** yet. Alts can only be added once "
            "the main character is on the roster: apply with the Join button, or ask an officer to use `/addplayer`."
        )


async def name_taken(bot, guild_row, name: str) -> Optional[str]:
    """Why this in-game name can't be used as an alt, or None if it is free."""
    wanted = normalize_name(name)
    for m in await bot.db.list_members(guild_row["id"]):
        if normalize_name(m["ingame_name"]) == wanted:
            return f"**{discord.utils.escape_markdown(m['ingame_name'])}** is already registered as <@{m['user_id']}>'s main."
    for a in await bot.db.list_alts(guild_row["id"]):
        if normalize_name(a["ingame_name"]) == wanted:
            return f"**{discord.utils.escape_markdown(a['ingame_name'])}** is already registered as <@{a['user_id']}>'s alt."
    return None


@app_commands.guild_only()
class Alts(commands.GroupCog, group_name="alt", group_description="Register extra characters (alts) on your guild roster"):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="add", description="Add an alt character to a player who is already on the roster")
    @app_commands.describe(
        guild="The guild the main character is registered in",
        playername="The alt's in-game name",
        extra=EXTRA_HELP,
        member="Whose alt this is (officers and admins only; leave empty for yourself)",
    )
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def add(
        self,
        interaction: discord.Interaction,
        guild: str,
        playername: app_commands.Range[str, 1, 64],
        extra: Optional[app_commands.Range[str, 1, 64]] = None,
        member: Optional[discord.Member] = None,
    ):
        bot = self.bot
        row = await require_guild(bot, interaction, guild)
        target = await resolve_target(bot, interaction, row, member)
        await require_main(bot, row, target)
        name, extras = await build_identity(bot, row, playername, extra)
        taken = await name_taken(bot, row, name)
        if taken:
            raise BotError(taken)

        # Show what the game says, but never block on it: the lookup is for the player's benefit.
        await interaction.response.defer(ephemeral=True, thinking=True)
        check_text = ""
        checker = get_checker(row["checker"])
        if checker is not None and row["ingame_link"]:
            try:
                result = await asyncio.wait_for(
                    check_player(checker, row["ingame_link"], name, extras), timeout=CHECK_TIMEOUT
                )
                check_text = f"\nRoster check: {result['text']}"
            except asyncio.TimeoutError:
                check_text = "\nRoster check: the lookup took too long, so it was skipped."

        await bot.db.add_alt(interaction.guild_id, row["id"], target.id, name, extras, interaction.user.id)
        await audit(bot, interaction.guild, interaction.user, "Alt added", target.mention, f"{guild_display(row)}: {name}")
        await interaction.followup.send(
            f"Added **{discord.utils.escape_markdown(name)}** as an alt of {target.mention} in **{row['name']}**." + check_text,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="remove", description="Remove an alt character")
    @app_commands.describe(
        guild="The guild the alt is registered in",
        playername="The alt's in-game name",
        member="Whose alt this is (officers and admins only; leave empty for yourself)",
    )
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def remove(
        self,
        interaction: discord.Interaction,
        guild: str,
        playername: app_commands.Range[str, 1, 64],
        member: Optional[discord.User] = None,
    ):
        bot = self.bot
        row = await require_guild(bot, interaction, guild)
        target = await resolve_target(bot, interaction, row, member)
        name = " ".join(playername.split())
        alt = await bot.db.get_alt(row["id"], name)
        if alt is None or alt["user_id"] != target.id:
            raise BotError(f"{target.mention} has no alt called **{discord.utils.escape_markdown(name)}** in **{row['name']}**.")
        await bot.db.remove_alt(row["id"], alt["ingame_name"])
        await audit(bot, interaction.guild, interaction.user, "Alt removed", target.mention, f"{guild_display(row)}: {alt['ingame_name']}")
        await interaction.response.send_message(
            f"Removed alt **{discord.utils.escape_markdown(alt['ingame_name'])}** of {target.mention} from **{row['name']}**.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="list", description="List a player's main and alt characters in a guild")
    @app_commands.describe(guild="The guild to look in", member="Whose characters to show (officers and admins only)")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def list(self, interaction: discord.Interaction, guild: str, member: Optional[discord.User] = None):
        bot = self.bot
        row = await require_guild(bot, interaction, guild)
        target = await resolve_target(bot, interaction, row, member)
        main = await bot.db.get_member(row["id"], target.id)
        if main is None:
            raise BotError(f"{target.mention} isn't registered in **{row['name']}**.")
        esc = discord.utils.escape_markdown
        lines = [f"- **{esc(main['ingame_name'])}**{describe_extra(main['extra'])} (main)"]
        lines += [
            f"- {esc(a['ingame_name'])}{describe_extra(a['extra'])} (alt)" for a in await bot.db.alts_of_member(row["id"], target.id)
        ]
        await interaction.response.send_message(
            f"Characters of {target.mention} in **{row['name']}**:\n" + "\n".join(lines),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot):
    await bot.add_cog(Alts(bot))
