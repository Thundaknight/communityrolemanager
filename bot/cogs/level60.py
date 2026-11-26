"""Level-60 announcements and /deathboard.

Every 15 minutes the bot reads each WoW: Forever guild's in-game roster. A character that an earlier
scan saw below level 60 and who is now 60 gets an announcement in the guild's welcome channel: how many
times they died on the way up (not counting battlegrounds), how many quests they completed, and where
they stand in the Hall of Fewest Deaths. The player is pinged if they are registered and still in the
server. `/deathboard` shows the whole ranking.

Characters that were already 60 at the first scan, or that join the guild at 60, are not announced and
are not ranked, because their death count would include deaths after 60.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from ..champions import CHAMPIONS, sync_champions
from ..checkers import CheckError, get_checker, get_roster, normalize_name
from ..common import BotError, guild_autocomplete, guild_display, is_admin, require_guild
from ..level60 import build_announcement, deathboard_lines, entry_key, find_new_sixties, honorboard_summary, levels_of, questboard_summary
from .player import wow_guilds_of
from .players import RosterView
from .rostercheck import registered_owners

log = logging.getLogger("rolebot")

SCAN_MINUTES = 15
PAUSE_SECONDS = 1   # between announcements, to be gentle with Discord's rate limits


class Level60(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self) -> None:
        self.scan.start()

    async def cog_unload(self) -> None:
        self.scan.cancel()

    @tasks.loop(minutes=SCAN_MINUTES)
    async def scan(self) -> None:
        try:
            await self.scan_all()
        except Exception:
            log.exception("Level 60 scan failed")

    @scan.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def scan_all(self) -> int:
        """Scan every WoW: Forever guild that has a welcome channel. Returns how many announcements were posted."""
        posted = 0
        for guild in list(self.bot.guilds):
            try:
                for row in await self.bot.db.list_guilds(guild.id):
                    posted += await self.scan_guild(guild, row["id"])
            except Exception:
                log.exception("Level 60 scan failed in server %s", guild.id)
        return posted

    async def scan_guild(self, discord_guild: discord.Guild, guild_id: int, rng: Optional[random.Random] = None) -> int:
        db = self.bot.db
        row = await db.get_guild_by_id(guild_id)
        if row is None or row["checker"] != "wowforever" or not row["ingame_link"] or row["welcome_channel_id"] is None:
            return 0
        channel = discord_guild.get_channel(row["welcome_channel_id"])
        if channel is None:
            return 0
        checker = get_checker("wowforever")
        link = row["ingame_link"]
        try:
            roster = await get_roster(checker, link, max_age=0)
        except CheckError as exc:
            log.warning("Level 60 scan could not read the roster of %s: %s", guild_display(row), exc)
            return 0
        if not roster.complete or not roster.entries:
            return 0   # an empty answer is a bad lookup, never a reason to forget everyone's level

        levels = levels_of(roster)
        scan = await db.get_level_scan(guild_id)
        if scan is None or scan["link"] != link:
            await db.save_level_scan(guild_id, link, levels)   # first scan, or relinked: baseline only
            return 0
        previous = json.loads(scan["levels"])

        posted = 0
        # An announcement that failed to post last time goes out first.
        for rec in await db.unannounced_level60(guild_id):
            posted += await self.announce(discord_guild, channel, row, rec["id"], rng)

        owners = None
        for entry in find_new_sixties(previous, roster):
            key = entry_key(entry)
            if await db.get_level60(guild_id, key) is not None:
                continue
            try:
                record = await checker.level_record(link, entry)
            except CheckError as exc:
                # Keep the old level so the next scan finds this character again.
                log.warning("Level 60 record for %s not available yet: %s", entry.name, exc)
                levels[key] = previous[key]
                continue
            except Exception:
                log.exception("Level 60 record for %s failed", entry.name)
                levels[key] = previous[key]
                continue
            if owners is None:
                owners = await registered_owners(self.bot, row)
            owner = owners.get(normalize_name(entry.name)) or (owners.get(entry.key.casefold()) if entry.key else None)
            row_id = await db.add_level60(
                guild_id, key, entry.name, record.deaths, record.quests, record.bg_known,
                owner[0] if owner else None, bool(owner and owner[1]),
                {"race": record.race, "class": record.class_name, "faction": record.faction},
                honorable_kills=record.honorable_kills,
            )
            if row_id is not None:
                # Hand over the champion roles first, so the announcement can say who holds them.
                await self.sync_roles(discord_guild, row)
                posted += await self.announce(discord_guild, channel, row, row_id, rng)
        await db.save_level_scan(guild_id, link, levels)
        await self.sync_roles(discord_guild, row)   # also catches a champion who left the server
        return posted

    async def sync_roles(self, discord_guild, row) -> None:
        try:
            for warning in await sync_champions(self.bot, discord_guild, row):
                log.warning("Champion roles in %s: %s", guild_display(row), warning)
        except Exception:
            log.exception("Champion role update failed for %s", guild_display(row))

    async def announce(self, discord_guild, channel, row, row_id: int, rng=None) -> int:
        """Post the announcement for one recorded character. Returns 1 when it went out."""
        board = list(await self.bot.db.level60_board(row["id"]))
        quest_board = list(await self.bot.db.level60_quest_board(row["id"]))
        honor_board = list(await self.bot.db.level60_honor_board(row["id"]))
        rank = next((i for i, r in enumerate(board, start=1) if r["id"] == row_id), None)
        if rank is None:
            return 0
        me = board[rank - 1]
        user_id = me["user_id"]
        ping = user_id is not None and discord_guild.get_member(user_id) is not None
        content = None
        mentions = discord.AllowedMentions.none()
        if ping:
            content = f"🎉 Congratulations <@{user_id}>!"
            mentions = discord.AllowedMentions(users=[discord.Object(id=user_id)])
        boards = {"deaths": board, "quests": quest_board, "honor": honor_board}
        champions = [(c.title, row[c.column]) for c in CHAMPIONS if boards[c.kind] and boards[c.kind][0]["id"] == row_id]
        try:
            await channel.send(
                content, embed=build_announcement(board, rank, row["name"], rng, quest_board, honor_board, champions),
                allowed_mentions=mentions,
            )
        except discord.HTTPException as exc:
            log.warning("Could not post the level 60 announcement for %s: %s", me["ingame_name"], exc)
            return 0
        await self.bot.db.mark_level60_announced(row_id)
        await asyncio.sleep(PAUSE_SECONDS)
        return 1

    # ---- /deathboard ----------------------------------------------------------
    async def check_channel(self, interaction: discord.Interaction, command: str = "deathboard") -> None:
        """Same rule as /player stats: /config statschannel limits where it may be used."""
        wanted = (await self.bot.db.get_settings(interaction.guild_id))["stats_channel_id"]
        if wanted is None or interaction.guild.get_channel(wanted) is None:
            return
        if interaction.channel_id != wanted and getattr(interaction.channel, "parent_id", None) != wanted:
            raise BotError(f"Please use `/{command}` in <#{wanted}>.")

    async def _show_board(self, interaction: discord.Interaction, guild: Optional[str], command: str, kind: str) -> None:
        mine = await wow_guilds_of(self.bot, interaction)
        if guild is not None:
            row = await require_guild(self.bot, interaction, guild)
            if row["checker"] != "wowforever":
                raise BotError(f"**{row['name']}** isn't a WoW: Forever guild.")
            if row["id"] not in {g["id"] for g in mine} and not await is_admin(self.bot, interaction.user):
                raise BotError("You can only see the board of a guild you belong to.")
        elif not mine:
            raise BotError(
                f"`/{command}` is for members of a WoW: Forever guild. Join one with its Join button, "
                "or use `/linkname` if you already have its role."
            )
        elif len(mine) > 1:
            names = ", ".join(f"`{g['name']}`" for g in mine)
            raise BotError(f"You are in more than one WoW: Forever guild ({names}). Pick one with the `guild` option.")
        else:
            row = mine[0]
        await self.check_channel(interaction, command)
        if kind == "deaths":
            board = list(await self.bot.db.level60_board(row["id"]))
            title, lines, order = f"💀 Hall of Fewest Deaths · {row['name']}", deathboard_lines(board), "fewest deaths first"
        else:
            # Only the top three, plus the person asking if they are further down.
            if kind == "quests":
                board = list(await self.bot.db.level60_quest_board(row["id"]))
                title, lines, order = f"📜 Most Quests Completed · {row['name']}", questboard_summary(board, interaction.user.id), "most quests first"
            else:
                board = list(await self.bot.db.level60_honor_board(row["id"]))
                title, lines, order = f"⚔️ Most Honorable Kills Before 60 · {row['name']}", honorboard_summary(board, interaction.user.id), "most honorable kills first"
            embed = discord.Embed(
                title=title,
                description="\n".join(lines) or "Nobody has reached level 60 since the bot started tracking.",
                colour=discord.Colour.blurple(),
            )
            embed.set_footer(text=f"{len(board)} level 60(s) · {order}")
            await interaction.response.send_message(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            return
        pager = RosterView(
            title, lines, owner_id=interaction.user.id, page_size=20, noun="level 60",
            empty="Nobody has reached level 60 since the bot started tracking.",
        )
        embed = pager.embed()
        embed.set_footer(text=f"{len(board)} level 60(s) · page {pager.page + 1} of {pager.pages} · {order}")
        await interaction.response.send_message(
            embed=embed, view=pager if pager.pages > 1 else discord.utils.MISSING,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.guild_only()
    @app_commands.command(name="deathboard", description="Show the Hall of Fewest Deaths: everyone who reached level 60, ranked")
    @app_commands.describe(guild="Only needed if you are in more than one WoW: Forever guild")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def deathboard(self, interaction: discord.Interaction, guild: Optional[str] = None):
        await self._show_board(interaction, guild, "deathboard", "deaths")

    @app_commands.guild_only()
    @app_commands.command(name="questboard", description="Show who completed the most quests by level 60")
    @app_commands.describe(guild="Only needed if you are in more than one WoW: Forever guild")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def questboard(self, interaction: discord.Interaction, guild: Optional[str] = None):
        await self._show_board(interaction, guild, "questboard", "quests")

    @app_commands.guild_only()
    @app_commands.command(name="honorboard", description="Show who had the most honorable kills when they reached level 60")
    @app_commands.describe(guild="Only needed if you are in more than one WoW: Forever guild")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def honorboard(self, interaction: discord.Interaction, guild: Optional[str] = None):
        await self._show_board(interaction, guild, "honorboard", "honor")


async def setup(bot):
    await bot.add_cog(Level60(bot))
