"""The daily roster check and /rostercheck.

For each guild it compares three lists and reports only the mismatches:
  1. Discord members holding the guild's member role
  2. the bot's own roster for the guild
  3. the in-game roster from the game's API (when the guild is linked)

It never changes anything itself; officers decide what to do.
"""
from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from ..checkers import CheckError, get_checker, get_roster
from ..common import BotError, guild_autocomplete, is_officer_or_admin, require_guild

log = logging.getLogger("rolebot")

MAX_LISTED = 25


def _check_hour() -> int:
    try:
        return int(os.environ.get("ROSTER_CHECK_HOUR_UTC", "16")) % 24
    except ValueError:
        return 16


@dataclass
class Comparison:
    role_not_registered: list[int] = field(default_factory=list)          # user ids
    registered_no_role: list[tuple[int, str, bool]] = field(default_factory=list)  # id, name, in server
    not_in_game: list[tuple[int, str]] = field(default_factory=list)      # id, registered name
    unregistered_in_game: list[str] = field(default_factory=list)         # in-game names
    api_label: Optional[str] = None
    api_note: Optional[str] = None     # why the in-game half was skipped, if it was
    role_note: Optional[str] = None

    @property
    def clean(self) -> bool:
        return not (self.role_not_registered or self.registered_no_role or self.not_in_game or self.role_note)


async def compare(bot, guild: discord.Guild, guild_row, fresh: bool = True) -> Comparison:
    result = Comparison()
    roster = await bot.db.list_members(guild_row["id"])
    registered = {m["user_id"]: m for m in roster}

    role = guild.get_role(guild_row["member_role_id"])
    if role is None:
        result.role_note = "The guild's member role no longer exists. Set a new one with `/guild roles`."
        holders: set[int] = set()
    else:
        holders = {m.id for m in role.members if not m.bot}
        result.role_not_registered = sorted(holders - registered.keys())
        for user_id, m in registered.items():
            if user_id not in holders:
                result.registered_no_role.append((user_id, m["ingame_name"], guild.get_member(user_id) is not None))

    checker = get_checker(guild_row["checker"])
    if checker is None:
        return result
    if not guild_row["ingame_link"]:
        result.api_note = "This guild isn't linked to an in-game roster yet (`/guild link`)."
        return result
    try:
        api = await get_roster(checker, guild_row["ingame_link"], max_age=0 if fresh else 600)
        not_in_game: list[tuple[int, str]] = []
        matched: set[int] = set()
        alts = await bot.db.list_alts(guild_row["id"])
        await checker.prepare(api, [m["ingame_name"] for m in roster] + [a["ingame_name"] for a in alts])
        for m in roster:
            entry = await checker.find(api, m["ingame_name"], json.loads(m["extra"] or "{}"))
            if entry is None:
                not_in_game.append((m["user_id"], m["ingame_name"]))
            else:
                matched.add(id(entry))
        for a in alts:  # alts are registered characters too, so they must not show as "unregistered"
            entry = await checker.find(api, a["ingame_name"], json.loads(a["extra"] or "{}"))
            if entry is None:
                not_in_game.append((a["user_id"], f"{a['ingame_name']}, alt"))
            else:
                matched.add(id(entry))
    except CheckError as exc:
        result.api_note = f"In-game comparison skipped: {exc}."
        return result
    except Exception as exc:
        log.exception("Roster comparison crashed for %s", guild_row["name"])
        result.api_note = f"In-game comparison skipped: {type(exc).__name__}."
        return result

    result.api_label = f"{api.label} (server {api.server})" if api.server is not None else api.label
    result.not_in_game = not_in_game
    result.unregistered_in_game = sorted((e.name for e in api.entries if id(e) not in matched), key=str.casefold)
    if not api.complete:
        result.api_note = (
            f"{guild_row['game_name']} publishes no member list, so members who haven't registered "
            "here can't be listed."
        )
    return result


def _listed(items: list[str]) -> str:
    shown = items[:MAX_LISTED]
    more = len(items) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more else "")


def format_report(guild_row, c: Comparison, detailed: bool) -> str:
    """Build the report text. `detailed` (used by /rostercheck) also names unregistered in-game players."""
    esc = discord.utils.escape_markdown
    lines = [f"**Roster check: {guild_row['name']}**"]
    if c.role_note:
        lines.append(c.role_note)
    if c.role_not_registered:
        lines.append(
            f"**Has the role but isn't registered ({len(c.role_not_registered)}):** "
            + _listed([f"<@{u}>" for u in c.role_not_registered])
            + " (shown as Unlinked in `/roster`; they can use `/linkname`)"
        )
    if c.registered_no_role:
        lines.append(
            f"**Registered but missing the role ({len(c.registered_no_role)}):** "
            + _listed([f"<@{u}> ({esc(n)}{'' if here else ', not in server'})" for u, n, here in c.registered_no_role])
        )
    if c.not_in_game:
        lines.append(
            f"**Registered name not found in {c.api_label} ({len(c.not_in_game)}):** "
            + _listed([f"<@{u}> ({esc(n)})" for u, n in c.not_in_game])
        )
    if c.unregistered_in_game:
        text = f"**In {c.api_label} but not registered here:** {len(c.unregistered_in_game)}"
        if detailed:
            text += "\n" + _listed([esc(n) for n in c.unregistered_in_game])
        else:
            text += " (run `/rostercheck` for names)"
        lines.append(text)
    if c.api_note:
        lines.append(c.api_note)
    return "\n".join(lines)[:1990]


class RosterCheck(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self) -> None:
        self.daily.start()

    async def cog_unload(self) -> None:
        self.daily.cancel()

    @tasks.loop(time=datetime.time(hour=_check_hour(), tzinfo=datetime.timezone.utc))
    async def daily(self) -> None:
        try:
            await self.run_all()
        except Exception:
            log.exception("Daily roster check failed")

    @daily.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def run_all(self) -> int:
        """Check every guild that has an officer channel, in every Discord server the bot is in.
        Returns how many reports were posted."""
        posted = 0
        for guild in list(self.bot.guilds):
            try:
                posted += await self.run_server(guild)
            except Exception:
                log.exception("Daily roster check failed in server %s", guild.id)
        return posted

    async def run_server(self, guild: discord.Guild) -> int:
        posted = 0
        for row in await self.bot.db.list_guilds(guild.id):
            if not row["daily_check_enabled"] or row["officer_channel_id"] is None:
                continue
            channel = guild.get_channel(row["officer_channel_id"])
            if channel is None:
                continue
            full = await self.bot.db.get_guild_by_id(row["id"])
            c = await compare(self.bot, guild, full)
            # Stay quiet when everything matches. A failed in-game lookup is worth one line.
            if c.clean and not (c.api_note and "skipped" in c.api_note):
                continue
            try:
                await channel.send(format_report(full, c, detailed=False), allowed_mentions=discord.AllowedMentions.none())
                posted += 1
            except discord.HTTPException as exc:
                log.warning("Could not post roster check for %s: %s", full["name"], exc)
            await asyncio.sleep(2)  # be gentle with the game sites
        return posted

    @app_commands.guild_only()
    @app_commands.command(name="rostercheck", description="Compare a guild's role, roster and in-game roster now")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def rostercheck(self, interaction: discord.Interaction, guild: str):
        row = await require_guild(self.bot, interaction, guild)
        if not await is_officer_or_admin(self.bot, interaction.user, row["id"]):
            raise BotError(f"Only officers of **{row['name']}** and admins can do this.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        c = await compare(self.bot, interaction.guild, row)
        if c.clean and not c.unregistered_in_game:
            text = f"**Roster check: {row['name']}**\nEverything matches."
            if c.api_label:
                text += f" Compared with {c.api_label}."
            if c.api_note:
                text += f"\n{c.api_note}"
        else:
            text = format_report(row, c, detailed=True)
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    await bot.add_cog(RosterCheck(bot))
