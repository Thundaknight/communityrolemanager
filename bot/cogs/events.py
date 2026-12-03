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
from ..events import TRACK_CHOICES, TRACK_LABELS, start_embed, standings_embed, tracked_text, winners
from ..level60 import entry_key
from .rostercheck import registered_owners

log = logging.getLogger("rolebot")

REFRESH_MINUTES = 15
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

    async def cog_unload(self) -> None:
        self.refresh.cancel()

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
    @app_commands.command(name="create", description="Set up an event that tracks a WoW: Forever guild's statistics")
    @app_commands.describe(
        name="The event's name, used by /event start, end and status",
        track="Which statistic to rank players by",
        reward="What the winners get (optional)",
        sponsor="In-game name of the player sponsoring the event (optional); shown as text, nobody is tagged",
        guild="Only needed if you can run events for more than one WoW: Forever guild",
    )
    @app_commands.choices(track=[app_commands.Choice(name=label, value=key) for key, label in TRACK_LABELS.items()])
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def create(
        self, interaction: discord.Interaction, name: app_commands.Range[str, 1, MAX_NAME], track: str,
        reward: Optional[app_commands.Range[str, 1, MAX_REWARD]] = None, guild: Optional[str] = None,
        sponsor: Optional[app_commands.Range[str, 1, MAX_SPONSOR]] = None,
    ):
        name = " ".join(name.split())
        if not name:
            raise BotError("Give the event a name.")
        if track not in TRACK_CHOICES:
            raise BotError("Pick what to track from the list.")
        row = await self.pick_guild(interaction, guild)
        if await self.bot.db.find_open_event(interaction.guild_id, name) is not None:
            raise BotError(f"There is already an event called **{discord.utils.escape_markdown(name)}**. Pick another name.")
        reward = reward.strip() if reward and reward.strip() else None
        sponsor_name = (" ".join(sponsor.split()) or None) if sponsor else None
        stats = TRACK_CHOICES[track]
        await self.bot.db.add_event(interaction.guild_id, row["id"], name, stats, reward, interaction.user.id, sponsor_name)
        await audit(self.bot, interaction.guild, interaction.user, "Event created", name,
                    f"{guild_display(row)} · tracking {tracked_text(stats)}" + (f" · reward: {reward}" if reward else "")
                    + (f" · sponsor: {sponsor_name}" if sponsor_name else ""))
        await interaction.response.send_message(
            f"Created **{discord.utils.escape_markdown(name)}** for **{row['name']}**, tracking {tracked_text(stats)}."
            + (f"\n🤝 Sponsored by {discord.utils.escape_markdown(sponsor_name)}" if sponsor_name else "")
            + (f"\n🎁 Reward: {reward}" if reward else "")
            + f"\nStart it with `/event start name:{name}`.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="start", description="Start an event: record everyone's current totals")
    @app_commands.describe(name="The event to start")
    @app_commands.autocomplete(name=created_autocomplete)
    async def start(self, interaction: discord.Interaction, name: str):
        ev = await self.require_event(interaction, name)
        guild_row = await self.require_runner(interaction, ev)
        if ev["status"] != "created":
            raise BotError(f"**{ev['name']}** is already running.")
        link = guild_row["ingame_link"]
        if not link:
            raise BotError(f"**{guild_row['name']}** isn't linked to its in-game guild. Use `/guild link` first.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            values, failed = await self.fetch_values(link)
        except CheckError as exc:
            raise BotError(f"Couldn't read the guild from Battle.net ({exc}). The event has not started; try again shortly.")
        async with self.lock:
            if not await self.bot.db.start_event(ev["id"], link, values):
                raise BotError(f"**{ev['name']}** was already started.")
        ev = await self.bot.db.get_event(ev["id"])
        # Tag the guild's member role so everyone in it hears about the event.
        role = interaction.guild.get_role(guild_row["member_role_id"]) if guild_row["member_role_id"] else None
        content = f"{role.mention} 📣 **{discord.utils.escape_markdown(ev['name'])}** has started!" if role else None
        mentions = discord.AllowedMentions(everyone=False, users=False, roles=[role], replied_user=False) if role else None
        posted = await self.post(interaction.guild, ev, content, start_embed(ev, len(values)), mentions)
        await audit(self.bot, interaction.guild, interaction.user, "Event started", ev["name"],
                    f"{guild_display(guild_row)} · {len(values)} character(s) tracked")
        text = f"**{discord.utils.escape_markdown(ev['name'])}** has started, tracking {len(values)} character(s)."
        if failed:
            text += (f"\n{failed} character(s) couldn't be read yet (not logged out since reaching level 10, or "
                     "Battle.net didn't answer). They are added at a later refresh, counting from then.")
        if not posted:
            text += "\n⚠️ I couldn't post the announcement in the guild's welcome channel."
        await interaction.followup.send(text, ephemeral=True)

    @app_commands.command(name="end", description="End an event and post the results")
    @app_commands.describe(name="The event to end")
    @app_commands.autocomplete(name=running_autocomplete)
    async def end(self, interaction: discord.Interaction, name: str):
        ev = await self.require_event(interaction, name)
        guild_row = await self.require_runner(interaction, ev)
        if ev["status"] != "running":
            raise BotError(f"**{ev['name']}** hasn't started. Use `/event start` first, or `/event cancel` to drop it.")
        await interaction.response.defer(ephemeral=True, thinking=True)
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
        lines, ids = winners(ev, progress, owners, lambda i: interaction.guild.get_member(i) is not None)
        content = f"🏁 **{discord.utils.escape_markdown(ev['name'])}** is over!"
        if lines:
            content += " Congratulations to the winners!\n" + "\n".join(f"🏆 {line}" for line in lines)
        else:
            content += " Nobody made any progress this time."
        mentions = discord.AllowedMentions(
            everyone=False, roles=False, users=[discord.Object(id=i) for i in ids], replied_user=False,
        ) if ids else None
        posted = await self.post(interaction.guild, ev, content, embed, mentions)
        await audit(self.bot, interaction.guild, interaction.user, "Event ended", ev["name"], guild_display(guild_row))
        if posted:
            await interaction.followup.send(f"Ended **{discord.utils.escape_markdown(ev['name'])}** and posted the results.{note}", ephemeral=True)
        else:
            await interaction.followup.send(
                f"Ended the event, but I couldn't post in the guild's welcome channel. Here are the results.{note}",
                embed=embed, ephemeral=True,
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
