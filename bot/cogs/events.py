"""/event: track a WoW: Forever guild's statistics between /event start and /event end.

`/event create` sets an event up (name, what to track, optional reward). `/event start` reads every
character's totals from Battle.net and posts an announcement in the guild's welcome channel. Every
15 minutes the bot refreshes the totals of every running event, so `/event status` answers from the
database without calling Battle.net. `/event end` takes a final reading and posts the results in the
welcome channel, pinging the registered players in each top five.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from ..checkers import CheckError, get_checker, get_roster
from ..common import BotError, audit, guild_autocomplete, guild_display, is_admin, officer_level, require_guild, require_officer_plus
from ..db import OFFICER_PLUS
from ..events import (
    END_EXAMPLE, TRACK_CHOICES, TRACK_LABELS, is_past, parse_end, start_embed, standings_embed, timestamp,
    tracked_text, winners,
)
from ..level60 import entry_key
from .rostercheck import registered_owners

log = logging.getLogger("rolebot")

REFRESH_MINUTES = 15
AUTO_END_MINUTES = 1     # how often the bot looks for events whose end time has passed
FETCH_CONCURRENCY = 5      # Battle.net requests in flight at once
MAX_NAME = 50
MAX_REWARD = 200
MAX_SPONSOR = 50


async def _events_matching(interaction: discord.Interaction, current: str, statuses: tuple[str, ...]):
    rows = await interaction.client.db.list_open_events(interaction.guild_id, statuses)
    cur = current.casefold()
    return [
        app_commands.Choice(name=f"{r['name']} ({r['guild_name']})"[:100], value=r["name"])
        for r in rows if cur in r["name"].casefold()
    ][:25]


async def created_autocomplete(interaction, current):
    return await _events_matching(interaction, current, ("created",))


async def running_autocomplete(interaction, current):
    return await _events_matching(interaction, current, ("running",))


async def open_autocomplete(interaction, current):
    return await _events_matching(interaction, current, ("created", "running"))


@app_commands.guild_only()
class Events(commands.GroupCog, group_name="event", group_description="Run stat-tracking events for a WoW: Forever guild"):
    def __init__(self, bot):
        self.bot = bot
        # Held while saving totals, so a refresh can't write to an event that /event end is closing.
        self.lock = asyncio.Lock()

    async def cog_load(self) -> None:
        self.refresh.start()
        self.auto_end.start()

    async def cog_unload(self) -> None:
        self.refresh.cancel()
        self.auto_end.cancel()

    # ---- Battle.net ---------------------------------------------------------------
    async def fetch_values(self, link: str) -> tuple[dict[str, tuple[str, dict[str, int]]], int]:
        """Every roster member's current totals: ({char key: (name, totals)}, how many couldn't be read).
        Raises CheckError when the roster itself can't be read."""
        checker = get_checker("wowforever")
        roster = await get_roster(checker, link, max_age=0)
        if not roster.complete or not roster.entries:
            raise CheckError("Battle.net returned an empty guild roster")
        gate = asyncio.Semaphore(FETCH_CONCURRENCY)

        async def one(entry):
            async with gate:
                try:
                    return entry, await checker.event_stats(link, entry)
                except CheckError:
                    return entry, None
                except Exception:
                    log.exception("Event stats for %s failed", entry.name)
                    return entry, None

        results = await asyncio.gather(*(one(e) for e in roster.entries))
        values = {entry_key(e): (e.name, stats) for e, stats in results if stats is not None}
        return values, sum(1 for _, stats in results if stats is None)

    @tasks.loop(minutes=REFRESH_MINUTES)
    async def refresh(self) -> None:
        try:
            await self.refresh_all()
        except Exception:
            log.exception("Event refresh failed")

    @refresh.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def refresh_all(self) -> int:
        """Update every running event. Events of the same guild share one set of Battle.net reads.
        Returns how many events were updated."""
        by_link: dict[str, list] = {}
        for ev in await self.bot.db.running_events():
            guild_row = await self.bot.db.get_guild_by_id(ev["guild_id"])
            if guild_row is None or guild_row["ingame_link"] != ev["link"]:
                continue   # relinked to another in-game guild: these numbers would mean nothing
            by_link.setdefault(ev["link"], []).append(ev)
        updated = 0
        for link, events in by_link.items():
            try:
                values, _ = await self.fetch_values(link)
            except CheckError as exc:
                log.warning("Event refresh could not read %s: %s", link, exc)
                continue
            async with self.lock:
                for ev in events:
                    updated += await self.bot.db.save_event_progress(ev["id"], values)
        return updated

    # ---- helpers --------------------------------------------------------------------
    async def require_event(self, interaction: discord.Interaction, name: str):
        ev = await self.bot.db.find_open_event(interaction.guild_id, name)
        if ev is None:
            raise BotError(f"No event called **{discord.utils.escape_markdown(name)}** is waiting to start or running.")
        return ev

    async def require_runner(self, interaction: discord.Interaction, ev):
        guild_row = await self.bot.db.get_guild_by_id(ev["guild_id"])
        await require_officer_plus(self.bot, interaction, guild_row)
        return guild_row

    async def check_channel(self, interaction: discord.Interaction) -> None:
        """Same rule as /player stats: /config statschannel limits where /event status may be used."""
        wanted = (await self.bot.db.get_settings(interaction.guild_id))["stats_channel_id"]
        if wanted is None or interaction.guild.get_channel(wanted) is None:
            return
        if interaction.channel_id != wanted and getattr(interaction.channel, "parent_id", None) != wanted:
            raise BotError(f"Please use `/event status` in <#{wanted}>.")

    async def pick_guild(self, interaction: discord.Interaction, guild: Optional[str]):
        """The guild named, or the only WoW: Forever guild the caller can run events for."""
        if guild is not None:
            row = await require_guild(self.bot, interaction, guild)
        else:
            admin = await is_admin(self.bot, interaction.user)
            mine = []
            for r in await self.bot.db.list_guilds(interaction.guild_id):
                full = await self.bot.db.get_guild_by_id(r["id"])
                if full["checker"] != "wowforever":
                    continue
                if admin or await officer_level(self.bot, interaction.user, full) == OFFICER_PLUS:
                    mine.append(full)
            if not mine:
                raise BotError("Only admins and Officer+ of a WoW: Forever guild can create events.")
            if len(mine) > 1:
                names = ", ".join(f"`{guild_display(g)}`" for g in mine)
                raise BotError(f"Pick the guild with the `guild` option: {names}.")
            row = mine[0]
        if row["checker"] != "wowforever":
            raise BotError(f"**{row['name']}** isn't a WoW: Forever guild. Events only track WoW: Forever for now.")
        await require_officer_plus(self.bot, interaction, row)
        if not row["ingame_link"]:
            raise BotError(f"**{row['name']}** isn't linked to its in-game guild yet. Use `/guild link` first.")
        if row["welcome_channel_id"] is None:
            raise BotError(f"**{row['name']}** has no welcome channel, where event posts go. Set one with `/guild channels`.")
        return row

    async def post(self, guild: discord.Guild, ev, content=None, embed=None, mentions=None) -> bool:
        channel = guild.get_channel(ev["welcome_channel_id"]) if ev["welcome_channel_id"] else None
        if channel is None:
            return False
        try:
            await channel.send(content, embed=embed, allowed_mentions=mentions or discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            log.warning("Could not post for event %s: %s", ev["name"], exc)
            return False
        return True

    # ---- commands ---------------------------------------------------------------------
    # ---- starting and ending (shared by commands and the automatic end) -------------------
    async def begin(self, guild: discord.Guild, ev, guild_row, actor) -> str:
        """Record everyone's starting totals and announce the event. Returns the text for the person who
        started it; raises BotError if it can't start."""
        if ev["status"] != "created":
            raise BotError(f"**{ev['name']}** is already running.")
        if is_past(ev["ends_at"]):
            raise BotError(f"**{ev['name']}**'s end time has passed. Set a new one with `/event edit`, or `/event cancel` it.")
        link = guild_row["ingame_link"]
        if not link:
            raise BotError(f"**{guild_row['name']}** isn't linked to its in-game guild. Use `/guild link` first.")
        try:
            values, failed = await self.fetch_values(link)
        except CheckError as exc:
            raise BotError(f"Couldn't read the guild from Battle.net ({exc}). The event has not started; try `/event start` shortly.")
        async with self.lock:
            if not await self.bot.db.start_event(ev["id"], link, values):
                raise BotError(f"**{ev['name']}** was already started.")
        ev = await self.bot.db.get_event(ev["id"])
        # Tag the guild's member role so everyone in it hears about the event.
        role = guild.get_role(guild_row["member_role_id"]) if guild_row["member_role_id"] else None
        content = f"{role.mention} 📣 **{discord.utils.escape_markdown(ev['name'])}** has started!" if role else None
        mentions = discord.AllowedMentions(everyone=False, users=False, roles=[role], replied_user=False) if role else None
        posted = await self.post(guild, ev, content, start_embed(ev, len(values)), mentions)
        await audit(self.bot, guild, actor, "Event started", ev["name"],
                    f"{guild_display(guild_row)} · {len(values)} character(s) tracked")
        text = f"**{discord.utils.escape_markdown(ev['name'])}** has started, tracking {len(values)} character(s)."
        if failed:
            text += (f"\n{failed} character(s) couldn't be read yet (not logged out since reaching level 10, or "
                     "Battle.net didn't answer). They are added at a later refresh, counting from then.")
        if not posted:
            text += "\n⚠️ I couldn't post the announcement in the guild's welcome channel."
        return text

    async def finish(self, guild: discord.Guild, ev, guild_row, actor) -> tuple[bool, discord.Embed, str]:
        """Final reading, results post. Returns (posted, results embed, note). Raises BotError if it already ended."""
        values, note = None, ""
        if guild_row["ingame_link"] == ev["link"]:
            try:
                values, _ = await self.fetch_values(ev["link"])
            except CheckError as exc:
                note = f"\nBattle.net couldn't be read for a final update ({exc}), so the results use the last refresh."
        else:
            note = "\nThe guild was relinked during the event, so the results use the numbers from before that."
        async with self.lock:
            if values:
                await self.bot.db.save_event_progress(ev["id"], values)
            if not await self.bot.db.end_event(ev["id"]):
                raise BotError(f"**{ev['name']}** was already ended.")
        ev = await self.bot.db.get_event(ev["id"])
        progress = await self.bot.db.event_progress(ev["id"])
        owners = await registered_owners(self.bot, guild_row)
        embed = standings_embed(ev, progress, owners, final=True)
        lines, ids = winners(ev, progress, owners, lambda i: guild.get_member(i) is not None)
        content = f"🏁 **{discord.utils.escape_markdown(ev['name'])}** is over!"
        if lines:
            content += " Congratulations to the winners!\n" + "\n".join(f"🏆 {line}" for line in lines)
        else:
            content += " Nobody made any progress this time."
        mentions = discord.AllowedMentions(
            everyone=False, roles=False, users=[discord.Object(id=i) for i in ids], replied_user=False,
        ) if ids else None
        posted = await self.post(guild, ev, content, embed, mentions)
        await audit(self.bot, guild, actor, "Event ended" if actor else "Event ended automatically", ev["name"],
                    guild_display(guild_row) + note.replace("\n", " · "))
        return posted, embed, note

    @tasks.loop(minutes=AUTO_END_MINUTES)
    async def auto_end(self) -> None:
        try:
            await self.end_due()
        except Exception:
            log.exception("Automatic event end failed")

    @auto_end.before_loop
    async def _wait_ready_end(self) -> None:
        await self.bot.wait_until_ready()

    async def end_due(self) -> int:
        """End every running event whose end time has passed. Returns how many were ended."""
        ended = 0
        for ev in await self.bot.db.due_events():
            guild = self.bot.get_guild(ev["server_id"])
            guild_row = await self.bot.db.get_guild_by_id(ev["guild_id"])
            if guild is None or guild_row is None:
                continue
            try:
                posted, _, note = await self.finish(guild, ev, guild_row, None)
            except BotError:
                continue   # ended by hand in the meantime
            except Exception:
                log.exception("Could not end event %s", ev["name"])
                continue
            ended += 1
            if not posted:
                log.warning("Event %s ended, but its results could not be posted", ev["name"])
        return ended

    # ---- commands ---------------------------------------------------------------------
    @app_commands.command(name="create", description="Set up an event that tracks a WoW: Forever guild's statistics")
    @app_commands.describe(
        name="The event's name, used by /event start, end, edit and status",
        track="Which statistic to rank players by",
        ends=f"When it ends, Pacific time, e.g. {END_EXAMPLE} or 2026-12-10 8:00 PM. The bot ends it then",
        start_now="Start it straight away (default: wait for /event start)",
        reward="What the winners get (optional)",
        sponsor="In-game name of the player sponsoring the event (optional); shown as text, nobody is tagged",
        guild="Only needed if you can run events for more than one WoW: Forever guild",
    )
    @app_commands.choices(track=[app_commands.Choice(name=label, value=key) for key, label in TRACK_LABELS.items()])
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def create(
        self, interaction: discord.Interaction, name: app_commands.Range[str, 1, MAX_NAME], track: str,
        ends: app_commands.Range[str, 1, 40], start_now: bool = False,
        reward: Optional[app_commands.Range[str, 1, MAX_REWARD]] = None, guild: Optional[str] = None,
        sponsor: Optional[app_commands.Range[str, 1, MAX_SPONSOR]] = None,
    ):
        name = " ".join(name.split())
        if not name:
            raise BotError("Give the event a name.")
        if track not in TRACK_CHOICES:
            raise BotError("Pick what to track from the list.")
        try:
            ends_at = parse_end(ends)
        except ValueError as exc:
            raise BotError(str(exc))
        row = await self.pick_guild(interaction, guild)
        if await self.bot.db.find_open_event(interaction.guild_id, name) is not None:
            raise BotError(f"There is already an event called **{discord.utils.escape_markdown(name)}**. Pick another name.")
        reward = reward.strip() if reward and reward.strip() else None
        sponsor_name = (" ".join(sponsor.split()) or None) if sponsor else None
        stats = TRACK_CHOICES[track]
        if start_now:
            await interaction.response.defer(ephemeral=True, thinking=True)   # reading Battle.net takes a while
        event_id = await self.bot.db.add_event(
            interaction.guild_id, row["id"], name, stats, reward, interaction.user.id, sponsor_name, ends_at,
        )
        await audit(self.bot, interaction.guild, interaction.user, "Event created", name,
                    f"{guild_display(row)} · tracking {tracked_text(stats)} · ends {ends_at}"
                    + (f" · reward: {reward}" if reward else "") + (f" · sponsor: {sponsor_name}" if sponsor_name else ""))
        text = (
            f"Created **{discord.utils.escape_markdown(name)}** for **{row['name']}**, tracking {tracked_text(stats)}."
            + f"\n⏰ Ends {timestamp(ends_at)} ({timestamp(ends_at, 'R')}); the bot posts the results then."
            + (f"\n🤝 Sponsored by {discord.utils.escape_markdown(sponsor_name)}" if sponsor_name else "")
            + (f"\n🎁 Reward: {reward}" if reward else "")
        )
        if not start_now:
            await interaction.response.send_message(
                text + f"\nStart it with `/event start name:{name}`.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            text += "\n" + await self.begin(interaction.guild, await self.bot.db.get_event(event_id), row, interaction.user)
        except BotError as exc:
            text += f"\n⚠️ It was created but not started: {exc}"
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="start", description="Start an event: record everyone's current totals")
    @app_commands.describe(name="The event to start")
    @app_commands.autocomplete(name=created_autocomplete)
    async def start(self, interaction: discord.Interaction, name: str):
        ev = await self.require_event(interaction, name)
        guild_row = await self.require_runner(interaction, ev)
        if ev["status"] != "created":
            raise BotError(f"**{ev['name']}** is already running.")
        if is_past(ev["ends_at"]):
            raise BotError(f"**{ev['name']}**'s end time has passed. Set a new one with `/event edit`, or `/event cancel` it.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(await self.begin(interaction.guild, ev, guild_row, interaction.user), ephemeral=True)

    @app_commands.command(name="end", description="End an event now and post the results")
    @app_commands.describe(name="The event to end")
    @app_commands.autocomplete(name=running_autocomplete)
    async def end(self, interaction: discord.Interaction, name: str):
        ev = await self.require_event(interaction, name)
        guild_row = await self.require_runner(interaction, ev)
        if ev["status"] != "running":
            raise BotError(f"**{ev['name']}** hasn't started. Use `/event start` first, or `/event cancel` to drop it.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        posted, embed, note = await self.finish(interaction.guild, ev, guild_row, interaction.user)
        if posted:
            await interaction.followup.send(f"Ended **{discord.utils.escape_markdown(ev['name'])}** and posted the results.{note}", ephemeral=True)
        else:
            await interaction.followup.send(
                f"Ended the event, but I couldn't post in the guild's welcome channel. Here are the results.{note}",
                embed=embed, ephemeral=True,
            )

    @app_commands.command(name="edit", description="Change when an event ends")
    @app_commands.describe(name="The event to change", ends=f"The new end time, Pacific time, e.g. {END_EXAMPLE}")
    @app_commands.autocomplete(name=open_autocomplete)
    async def edit(self, interaction: discord.Interaction, name: str, ends: app_commands.Range[str, 1, 40]):
        ev = await self.require_event(interaction, name)
        guild_row = await self.require_runner(interaction, ev)
        try:
            ends_at = parse_end(ends)
        except ValueError as exc:
            raise BotError(str(exc))
        if not await self.bot.db.set_event_end(ev["id"], ends_at):
            raise BotError(f"**{ev['name']}** has already ended.")
        await audit(self.bot, interaction.guild, interaction.user, "Event end time changed", ev["name"],
                    f"{guild_display(guild_row)} · {ev['ends_at'] or 'none'} → {ends_at}")
        await interaction.response.send_message(
            f"**{discord.utils.escape_markdown(ev['name'])}** now ends {timestamp(ends_at)} ({timestamp(ends_at, 'R')}).",
            ephemeral=True,
        )

    @app_commands.command(name="status", description="Show the current standings of a running event")
    @app_commands.describe(name="The event to show")
    @app_commands.autocomplete(name=running_autocomplete)
    async def status(self, interaction: discord.Interaction, name: str):
        ev = await self.require_event(interaction, name)
        if ev["status"] != "running":
            raise BotError(f"**{ev['name']}** hasn't started yet.")
        await self.check_channel(interaction)
        guild_row = await self.bot.db.get_guild_by_id(ev["guild_id"])
        progress = await self.bot.db.event_progress(ev["id"])
        owners = await registered_owners(self.bot, guild_row)
        await interaction.response.send_message(
            embed=standings_embed(ev, progress, owners, interaction.user.id),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="cancel", description="Delete an event that hasn't ended, without posting results")
    @app_commands.describe(name="The event to cancel")
    @app_commands.autocomplete(name=open_autocomplete)
    async def cancel(self, interaction: discord.Interaction, name: str):
        ev = await self.require_event(interaction, name)
        guild_row = await self.require_runner(interaction, ev)
        await self.bot.db.delete_event(ev["id"])
        await audit(self.bot, interaction.guild, interaction.user, "Event cancelled", ev["name"], guild_display(guild_row))
        await interaction.response.send_message(f"Cancelled **{discord.utils.escape_markdown(ev['name'])}**. Nothing was posted.", ephemeral=True)


async def setup(bot):
    await bot.add_cog(Events(bot))
