"""/player stats: a character card for a current member of the caller's WoW: Forever guild.

Only people registered in a WoW: Forever guild can use it, and it only looks inside those guilds.
The guild never has to be named: it comes from the caller's own registration. A Discord member
resolves to their main character; an in-game name can be a main, an alt, or someone who is in
the in-game guild without being registered with the bot. Everything shown comes from Battle.net,
and a character has to be on the in-game roster right now and level 10 or higher.
"""
from __future__ import annotations

import json
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from ..checkers import CheckError, get_checker, get_roster, normalize_name
from ..checkers.wowforever import CharacterCard, CharacterUnavailable, MIN_PROFILE_LEVEL, armory_url, rank_title
from ..common import BotError
from ..level60 import LEVEL_CAP, entry_key, plural
from ..tenure import guild_tenure

log = logging.getLogger("rolebot")

MAX_LISTED = 5
HORDE_RED = discord.Colour.from_rgb(179, 27, 27)
ALLIANCE_BLUE = discord.Colour.from_rgb(36, 99, 190)


async def wow_guilds_of(bot, interaction: discord.Interaction) -> list:
    """The caller's registered guilds that use the WoW: Forever check and have an in-game link."""
    rows = []
    for m in await bot.db.memberships_of_user(interaction.guild_id, interaction.user.id):
        guild = await bot.db.get_guild_by_id(m["guild_id"])
        game = await bot.db.get_game_by_id(guild["game_id"])
        if game["checker"] == "wowforever" and guild["ingame_link"]:
            rows.append(guild)
    return rows


def number(value: Optional[int]) -> str:
    return "unknown" if value is None else f"{value:,}"


async def road_to_60(db, guild_id: int, entry, card: CharacterCard) -> tuple[str, str, str]:
    """(deaths, quests, honorable kills) texts for the "before 60" fields: the values frozen when the
    character reached 60, with their place on each board. Only characters seen reaching 60 have them."""
    record = await db.get_level60(guild_id, entry_key(entry))
    if record is None:
        # No frozen values to show, so show where they stand now, to compare with the boards.
        why = (
            "Not level 60 yet."
            if card.level < LEVEL_CAP
            else "Not recorded: they were already 60 before tracking began."
        )

        def now(value: Optional[int], word: str, note: str = "") -> str:
            return f"{why} Currently at: {'unknown' if value is None else plural(value, word)}{note if value is not None else ''}"

        bg = " (not counting battlegrounds)" if card.deaths_bg_known else " (includes battleground deaths)"
        return now(card.deaths, "death", bg), now(card.quests, "quest"), now(card.honorable_kills, "honorable kill")
    deaths_board = list(await db.level60_board(guild_id))
    rank = next((i for i, r in enumerate(deaths_board, start=1) if r["id"] == record["id"]), None)
    note = "(not counting battlegrounds)" if record["bg_known"] else "(includes battleground deaths)"
    deaths = f"**{record['deaths']:,}** {note}"
    if rank is not None:
        deaths += f"\n🏆 #{rank} of {len(deaths_board)} on the Hall of Fewest Deaths"
    quests = "unknown"
    if record["quests"] is not None:
        quest_board = list(await db.level60_quest_board(guild_id))
        rank = next((i for i, r in enumerate(quest_board, start=1) if r["id"] == record["id"]), None)
        quests = f"**{record['quests']:,}**"
        if rank is not None:
            quests += f"\n📜 #{rank} of {len(quest_board)} for most quests"
    # Characters recorded before honorable kills were tracked have no value, and it can't be rebuilt.
    honor = "unknown (recorded before this was tracked)"
    if record["honorable_kills"] is not None:
        honor_board = list(await db.level60_honor_board(guild_id))
        rank = next((i for i, r in enumerate(honor_board, start=1) if r["id"] == record["id"]), None)
        honor = f"**{record['honorable_kills']:,}**"
        if rank is not None:
            honor += f"\n⚔️ #{rank} of {len(honor_board)} for most honorable kills"
    return deaths, quests, honor


def build_embed(
    card: CharacterCard, guild_name: str, region: str, note: str = "", tenure: str = "",
    before_60: Optional[tuple[str, str, str]] = None,
) -> discord.Embed:
    horde = card.faction.casefold() == "horde"
    alliance = card.faction.casefold() == "alliance"
    flag = "🔴" if horde else "🔵" if alliance else "🏳️"
    embed = discord.Embed(
        title=f"🛡️ {discord.utils.escape_markdown(card.name)}",
        description=f"{flag} {card.faction} · **{discord.utils.escape_markdown(guild_name)}**{note}",
        colour=HORDE_RED if horde else ALLIANCE_BLUE if alliance else discord.Colour.blurple(),
    )
    embed.add_field(name="⭐ Level", value=str(card.level), inline=True)
    embed.add_field(name="🧬 Race", value=card.race, inline=True)
    embed.add_field(name="🎓 Class", value=card.class_name, inline=True)
    if tenure:
        embed.add_field(name="📅 Time in the guild", value=tenure, inline=False)
    if card.professions:
        lines = [
            f"🛠️ {name}: {skill}/{top}" if skill is not None and top else f"🛠️ {name}"
            for name, skill, top in card.professions
        ]
    else:
        lines = ["🛠️ None learned yet"]
    embed.add_field(name="📚 Primary Professions", value="\n".join(lines), inline=False)
    embed.add_field(
        name="📊 Kills",
        value=(
            f"🎖️ PvP Rank: {rank_title(card.pvp_rank, card.faction)}\n"
            f"⚔️ Honorable Kills: {number(card.honorable_kills)}\n"
            f"💀 Total Kills: {number(card.total_kills)}\n"
            f"🐺 Creature Kills: {number(card.creature_kills)}"
        ),
        inline=False,
    )
    if before_60 is not None:
        embed.add_field(name="☠️ Deaths before 60", value=before_60[0], inline=False)
        embed.add_field(name="📜 Quests Completed before 60", value=before_60[1], inline=False)
        embed.add_field(name="⚔️ Honorable Kills before 60", value=before_60[2], inline=False)
    if card.slug:
        url = armory_url(region, card.ruleset, card.name)
        embed.add_field(name="🔗 Armory", value=f"[View {card.name} on the Armory]({url})", inline=False)
    if card.avatar:
        embed.set_thumbnail(url=card.avatar)
    embed.set_footer(text=f"WoW: Forever · {region.upper()}")
    return embed


@app_commands.guild_only()
class PlayerStats(commands.GroupCog, group_name="player", group_description="Look up players in your guild"):
    def __init__(self, bot):
        self.bot = bot

    async def _candidates(self, interaction, guilds, member, ingame_name):
        """(guild row, registered name, alt of user id or None) for who was asked about."""
        db = self.bot.db
        by_id = {g["id"]: g for g in guilds}
        if member is not None or ingame_name is None:
            target = member or interaction.user
            for g in guilds:
                row = await db.get_member(g["id"], target.id)
                if row is not None:
                    return [(g, row["ingame_name"], None)]
            who = "You aren't" if target.id == interaction.user.id else f"{target.mention} isn't"
            raise BotError(f"{who} registered in your WoW: Forever guild, so there's no main character to show.")

        wanted = normalize_name(ingame_name)
        found: list[tuple] = []
        for m in await db.search_members(interaction.guild_id, ingame_name):
            if m["guild_id"] in by_id:
                found.append((by_id[m["guild_id"]], m["ingame_name"], None))
        for a in await db.search_alts(interaction.guild_id, ingame_name):
            if a["guild_id"] in by_id:
                found.append((by_id[a["guild_id"]], a["ingame_name"], a["user_id"]))
        exact = [c for c in found if normalize_name(c[1]) == wanted]
        return exact or found

    async def _roster_matches(self, guilds, ingame_name):
        """Players in the in-game guild who were never registered with the bot."""
        wanted = normalize_name(ingame_name)
        exact, partial = [], []
        for g in guilds:
            checker = get_checker("wowforever")
            roster = await get_roster(checker, g["ingame_link"])
            for e in roster.entries:
                n = normalize_name(e.name)
                if n == wanted:
                    exact.append((g, e.name, None))
                elif wanted in n:
                    partial.append((g, e.name, None))
        return exact or partial

    @app_commands.command(name="stats", description="Show a guild member's WoW: Forever character card")
    @app_commands.describe(
        member="A Discord member (shows their main character)",
        ingame_name="Or an in-game name (main or alt). Leave both empty to see yourself",
    )
    async def stats(
        self,
        interaction: discord.Interaction,
        member: Optional[discord.Member] = None,
        ingame_name: Optional[app_commands.Range[str, 1, 64]] = None,
    ):
        bot = self.bot
        if member is not None and ingame_name is not None:
            raise BotError("Give either a `member` or an `ingame_name`, not both.")
        guilds = await wow_guilds_of(bot, interaction)
        if not guilds:
            raise BotError(
                "`/player stats` is for members of a WoW: Forever guild. Join one with its Join button, "
                "or use `/linkname` if you already have its role."
            )
        await self.check_channel(interaction)
        # The card is posted for everyone to see; errors stay private to whoever asked.
        await interaction.response.defer(thinking=True)
        try:
            embed = await self._card(interaction, guilds, member, ingame_name)
        except BotError as exc:
            try:
                await interaction.delete_original_response()
            except discord.HTTPException:
                pass
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        await interaction.followup.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def check_channel(self, interaction: discord.Interaction) -> None:
        """Enforce /config statschannel. A deleted channel never locks the command."""
        wanted = (await self.bot.db.get_settings(interaction.guild_id))["stats_channel_id"]
        if wanted is None or interaction.guild.get_channel(wanted) is None:
            return
        here = interaction.channel_id
        if here != wanted and getattr(interaction.channel, "parent_id", None) != wanted:
            raise BotError(f"Please use `/player stats` in <#{wanted}>.")

    async def _card(self, interaction, guilds, member, ingame_name) -> discord.Embed:
        checker = get_checker("wowforever")

        candidates = await self._candidates(interaction, guilds, member, ingame_name)
        try:
            if not candidates and ingame_name is not None:
                candidates = await self._roster_matches(guilds, ingame_name)
        except CheckError as exc:
            raise BotError(f"Couldn't check the in-game roster: {exc}")
        if not candidates:
            shown = discord.utils.escape_markdown(ingame_name)
            raise BotError(f"No current member of your guild matches **{shown}**.")
        if len(candidates) > 1:
            names = ", ".join(f"**{discord.utils.escape_markdown(c[1])}**" for c in candidates[:MAX_LISTED])
            more = f" and {len(candidates) - MAX_LISTED} more" if len(candidates) > MAX_LISTED else ""
            raise BotError(f"More than one player matches: {names}{more}. Type the full name.")
        guild, name, alt_of = candidates[0]

        try:
            roster = await get_roster(checker, guild["ingame_link"])
            entry = await checker.find(roster, name, {})
            if entry is None:
                raise BotError(
                    f"**{discord.utils.escape_markdown(name)}** isn't a current member of **{guild['name']}** "
                    "in game, so no stats are shown."
                )
            if entry.level is not None and entry.level < MIN_PROFILE_LEVEL:
                raise BotError(
                    f"**{discord.utils.escape_markdown(name)}** is level {entry.level}. Stats are only shown "
                    f"from level {MIN_PROFILE_LEVEL}."
                )
            card = await checker.character_card(guild["ingame_link"], entry)
        except CharacterUnavailable as exc:
            raise BotError(f"No stats for **{discord.utils.escape_markdown(name)}**: {exc}.")
        except CheckError as exc:
            raise BotError(f"Couldn't get that character from Battle.net: {exc}")

        note = f"\nAlt of <@{alt_of}>" if alt_of else ""
        region = guild["ingame_link"].split(":", 1)[0]
        tenure = await guild_tenure(self.bot.db, guild["id"], name, entry.key)
        before_60 = await road_to_60(self.bot.db, guild["id"], entry, card)
        return build_embed(card, roster.label.rsplit(" [", 1)[0], region, note, tenure, before_60)


async def setup(bot):
    await bot.add_cog(PlayerStats(bot))
