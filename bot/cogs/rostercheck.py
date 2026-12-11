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
import re
from dataclasses import dataclass, field
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from ..checkers import CheckError, Roster, get_checker, get_roster, normalize_name
from ..events import daily_time, local_today
from ..tenure import build_snapshot, snapshot_of, tenure_text, today as _today
from .players import RosterView
from ..common import BotError, guild_autocomplete, guild_display, is_officer_or_admin, require_guild

log = logging.getLogger("rolebot")

MAX_LISTED = 25


def _check_time() -> datetime.time:
    """ROSTER_CHECK_TIME, HH:MM in the bot's time zone (Pacific). It runs before the 8:30 Weather Report,
    which reports the in-game joins and leaves this check found."""
    if os.environ.get("ROSTER_CHECK_HOUR_UTC"):
        log.warning("ROSTER_CHECK_HOUR_UTC is no longer used; set ROSTER_CHECK_TIME (Pacific, e.g. 08:00) instead")
    return daily_time("ROSTER_CHECK_TIME", "08:00")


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
        log.exception("Roster comparison crashed for %s", guild_display(guild_row))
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


# ---- who left the game guild ---------------------------------------------------
def find_departures(previous: list[dict], roster: Roster) -> list[dict]:
    """Characters in the previous snapshot who are no longer in the roster. A character still counts as
    present if either its game ID or its name matches, so a missing ID or a rename can't fake a departure."""
    keys = {e.key.casefold() for e in roster.entries if e.key}
    names = {normalize_name(e.name) for e in roster.entries}
    gone = []
    for old in previous:
        key = (old.get("key") or "").casefold()
        if (key and key in keys) or normalize_name(old.get("name", "")) in names:
            continue
        gone.append(old)
    return sorted(gone, key=lambda o: o.get("name", "").casefold())


def find_arrivals(previous: list[dict], roster: Roster, current: Optional[list[dict]] = None) -> list[dict]:
    """Characters in today's roster who weren't in the previous snapshot (same ID-or-name rule as above).
    `current` is today's snapshot entries when the caller already built them (they carry owners)."""
    keys = {(o.get("key") or "").casefold() for o in previous} - {""}
    names = {normalize_name(o.get("name", "")) for o in previous}
    new = [
        d for d in (current if current is not None else snapshot_of(roster))
        if not ((d["key"] and d["key"].casefold() in keys) or normalize_name(d["name"]) in names)
    ]
    return sorted(new, key=lambda d: d["name"].casefold())


async def registered_owners(bot, guild_row) -> dict[str, tuple[int, bool]]:
    """Every registered character of a guild, keyed by normalized name and by slug form ("first-surname"),
    mapped to (discord user id, is an alt)."""
    owners: dict[str, tuple[int, bool]] = {}
    for rows, is_alt in ((await bot.db.list_members(guild_row["id"]), False), (await bot.db.list_alts(guild_row["id"]), True)):
        for r in rows:
            name = normalize_name(r["ingame_name"])
            owners[name] = owners[re.sub(r"\s+", "-", name)] = (r["user_id"], is_alt)
    return owners


def _change_lines(heading: str, people: list[dict], owners: dict, today: Optional[datetime.date] = None) -> list[str]:
    esc = discord.utils.escape_markdown
    lines = [f"**{heading} ({len(people)})**"]
    for old in people[:MAX_LISTED]:
        name = old.get("name", "?")
        saved = old.get("owner")   # recorded when the character was last in the roster
        owner = tuple(saved) if saved else (
            owners.get(normalize_name(name)) or owners.get((old.get("key") or "").casefold())
        )
        text = f"- {esc(name)}"
        if old.get("level"):
            text += f" (level {old['level']})"
        if owner:
            user_id, is_alt = owner
            text += f", {'alt of ' if is_alt else ''}<@{user_id}>"
        else:
            text += ", not registered here"
        if today is not None and (tenure := tenure_text(old, today)):
            text += f", {tenure}"
        lines.append(text)
    if len(people) > MAX_LISTED:
        lines.append(f"...and {len(people) - MAX_LISTED} more")
    return lines


def format_changes(
    guild_row, arrivals: list[dict], departed: list[dict], owners: dict, since: str, mass_drop: bool,
    today: Optional[datetime.date] = None,
) -> str:
    lines = [f"**Daily guild changes: {guild_row['name']}** (since the check on {since})"]
    if arrivals:
        lines += _change_lines("New in the guild in game", arrivals, owners)
    if departed:
        lines += _change_lines("No longer in the guild in game", departed, owners, today)
    if mass_drop:
        lines.append("Over half the roster is gone. If that looks wrong, the game's API may have sent a partial list.")
    return "\n".join(lines)[:1990]


def _listed(items: list[str]) -> str:
    shown = items[:MAX_LISTED]
    more = len(items) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more else "")


def format_report(guild_row, c: Comparison, detailed: bool) -> str:
    """Build the report text. `detailed` (used by /rostercheck) leaves the unregistered in-game names out of
    the text: the command lists them on paged pages under the report instead."""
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
            text += " (full list below)"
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

    @tasks.loop(time=_check_time())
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
            sent = 0
            if not c.clean or (c.api_note and "skipped" in c.api_note):
                try:
                    await channel.send(format_report(full, c, detailed=False), allowed_mentions=discord.AllowedMentions.none())
                    sent += 1
                except discord.HTTPException as exc:
                    log.warning("Could not post roster check for %s: %s", guild_display(full), exc)
            # Second check: who joined and who left the guild in game since yesterday's snapshot.
            sent += await self.check_changes(full, channel)
            posted += sent
            if sent:
                await asyncio.sleep(2)  # be gentle with the game sites
        return posted

    async def check_changes(self, full, channel) -> int:
        """Compare today's in-game roster with the stored snapshot and post who is new and who is gone,
        whether or not they are in Discord. The first run, a relink, or a failed lookup only (re)sets or keeps the baseline.
        Returns 1 if a report was posted."""
        checker = get_checker(full["checker"])
        if checker is None or not checker.tracks_departures or not full["ingame_link"]:
            return 0
        try:
            # compare() just fetched this roster, so this normally comes from the cache.
            api = await get_roster(checker, full["ingame_link"])
        except CheckError:
            return 0  # the comparison above already reported the failed lookup
        except Exception:
            log.exception("Guild change check could not fetch the roster for %s", guild_display(full))
            return 0
        if not api.complete or not api.entries:
            return 0  # an empty answer is treated as a bad lookup, never as everyone leaving

        today = _today()
        previous = await self.bot.db.get_snapshot(full["id"])
        fallback = previous["taken_at"][:10] if previous is not None else today.isoformat()
        owners_now = await self._owner_map(checker, full, api)
        current = build_snapshot(api, [], today, fallback, owners_now)
        departed: list[dict] = []
        arrivals: list[dict] = []
        old_entries: list[dict] = []
        if previous is not None and previous["link"] == full["ingame_link"]:
            old_entries = json.loads(previous["entries"])
            departed = find_departures(old_entries, api)
            arrivals = find_arrivals(old_entries, api, current)
            current = build_snapshot(api, old_entries, today, fallback, owners_now)
        posted = 0
        if departed or arrivals:
            owners = await registered_owners(self.bot, full)
            text = format_changes(
                full, arrivals, departed, owners, previous["taken_at"][:10],
                mass_drop=len(old_entries) >= 10 and len(departed) * 2 > len(old_entries), today=today,
            )
            try:
                await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
                posted = 1
            except discord.HTTPException as exc:
                # Keep the old snapshot so tomorrow's run reports the same changes again.
                log.warning("Could not post guild changes for %s: %s", guild_display(full), exc)
                return 0
        await self.bot.db.save_snapshot(full["id"], full["ingame_link"], current)
        if previous is not None and previous["link"] == full["ingame_link"]:
            # For the Weather Report: only a real comparison counts, not a first run or a relink.
            await self.bot.db.save_roster_changes(full["id"], local_today().isoformat(), len(arrivals), len(departed))
        return posted

    async def _owner_map(self, checker, full, api: Roster) -> dict:
        """id(roster entry) -> (discord user id, is alt), found the way the roster comparison finds players
        (so SWGOH members are matched by ally code, not by whatever name they registered under)."""
        owners: dict = {}
        try:
            members = await self.bot.db.list_members(full["id"])
            alts = await self.bot.db.list_alts(full["id"])
            await checker.prepare(api, [m["ingame_name"] for m in members] + [a["ingame_name"] for a in alts])
            for rows, is_alt in ((members, False), (alts, True)):
                for r in rows:
                    entry = await checker.find(api, r["ingame_name"], json.loads(r["extra"] or "{}"))
                    if entry is not None:
                        owners[id(entry)] = (r["user_id"], is_alt)
        except Exception:  # without owners the report falls back to matching registered names
            log.warning("Could not match registered players for the guild change report of %s", guild_display(full))
        return owners

    @app_commands.guild_only()
    @app_commands.command(name="rostercheck", description="Compare a guild's role, roster and in-game roster now")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def rostercheck(self, interaction: discord.Interaction, guild: str):
        row = await require_guild(self.bot, interaction, guild)
        if not await is_officer_or_admin(self.bot, interaction.user, row["id"]):
            raise BotError(f"Only officers of **{row['name']}** and admins can do this.")
        await interaction.response.defer(thinking=True)
        c = await compare(self.bot, interaction.guild, row)
        if c.clean and not c.unregistered_in_game:
            text = f"**Roster check: {row['name']}**\nEverything matches."
            if c.api_label:
                text += f" Compared with {c.api_label}."
            if c.api_note:
                text += f"\n{c.api_note}"
        else:
            text = format_report(row, c, detailed=True)
        view = embed = discord.utils.MISSING
        if c.unregistered_in_game:
            names = [f"- {discord.utils.escape_markdown(n)}" for n in c.unregistered_in_game]
            pager = RosterView(
                f"In {c.api_label} but not registered here", names, owner_id=interaction.user.id,
                page_size=30, noun="player",
            )
            embed = pager.embed()
            view = pager if pager.pages > 1 else discord.utils.MISSING
        await interaction.followup.send(text, embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    await bot.add_cog(RosterCheck(bot))
