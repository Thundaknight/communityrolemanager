"""Champion roles: the top spot on each level-60 leaderboard holds a Discord role.

One role per board per guild. `sync_champions` is idempotent: it gives the role to whoever is top of the
board now (if they are registered and still in the server) and takes it from everyone else, so it can be
run after any change (a new level 60, the admin setting the roles, a player leaving).
"""
from __future__ import annotations

from typing import NamedTuple, Optional

import discord

from .common import change_roles


class Champion(NamedTuple):
    kind: str            # "deaths", "quests" or "honor"
    column: str          # the guilds column holding the role id
    title: str           # what the player is called
    board: str           # Database method returning the board, best first


CHAMPIONS = (
    Champion("deaths", "death_champion_role_id", "WoW Champion of Death", "level60_board"),
    Champion("quests", "quest_champion_role_id", "WoW Questing Champion", "level60_quest_board"),
    Champion("honor", "honor_champion_role_id", "WoW PVP Champion", "level60_honor_board"),
)
COLUMNS = tuple(c.column for c in CHAMPIONS)


def champion_lines(champions: list[tuple[str, Optional[int]]]) -> str:
    """The "you're a champion" text for the announcement. Role mentions in an embed never ping anyone."""
    return "\n".join(
        f"You're now the current **{title}**" + (f" <@&{role_id}>" if role_id else "") for title, role_id in champions
    )


async def holder_of(bot, discord_guild: discord.Guild, row, champion: Champion):
    """(top board record or None, the Discord member who should hold the role or None)."""
    board = await getattr(bot.db, champion.board)(row["id"])
    top = board[0] if board else None
    member = discord_guild.get_member(top["user_id"]) if top is not None and top["user_id"] else None
    return top, member


async def sync_champions(bot, discord_guild: discord.Guild, row, reason: str = "Level 60 leaderboard changed") -> list[str]:
    """Make the champion roles match the boards. Returns warnings (e.g. Discord refused a role edit)."""
    warnings: list[str] = []
    for champion in CHAMPIONS:
        role_id = row[champion.column]
        role = discord_guild.get_role(role_id) if role_id else None
        if role is None:
            continue
        _, holder = await holder_of(bot, discord_guild, row, champion)
        for member in list(role.members):
            if holder is None or member.id != holder.id:
                warnings += await change_roles(member, remove=[role.id], reason=reason)
        if holder is not None:
            warnings += await change_roles(holder, add=[role.id], reason=reason)
    return list(dict.fromkeys(warnings))
