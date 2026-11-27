"""Level-60 announcements: spotting who just reached 60, ranking them by deaths, and wording the post.

Pure functions only (no Discord calls), so the rules are easy to test. The scan loop and /deathboard
live in `bot/cogs/level60.py`.

Rules:
- Only characters seen below level 60 by an earlier scan can be announced. Someone already 60 at the
  first scan, or who joins the guild at 60, is never announced or ranked.
- Ranking is by fewest deaths outside battlegrounds, frozen at the moment of reaching 60. Equal deaths:
  whoever reached 60 first ranks higher.
"""
from __future__ import annotations

import json
import random
from typing import Any, Optional, Sequence

import discord

from .champions import champion_lines
from .checkers import Roster, RosterEntry, normalize_name

LEVEL_CAP = 60
GOLD = discord.Colour.from_rgb(241, 196, 15)
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}
MIN_BOARD_FOR_LAST_PLACE = 4

# One line is picked at random from the tier's list. {times} is "212 times" / "1 time" and {deaths} is
# "212 deaths" / "1 death".
FLAVOR = {
    "first": [
        "A new record! Untouchable. 👑",
        "Nobody has made it up here with fewer deaths. Untouchable. 👑",
        "The spirit healer barely knows your name. A new record! 👑",
    ],
    "podium": [
        "On the podium, with the leaders in sight.",
        "On the podium. The top spot is within reach.",
        "A podium finish. The leaders can hear you coming.",
    ],
    "mid": [
        "Respectable. The graveyard knows you well.",
        "Solid climb. The spirit healer has your number.",
        "Respectable. A few corpse runs along the way.",
    ],
    "last": [
        "Died {times} and still made it. That's dedication. 💀",
        "{deaths} and still standing. That's dedication. 💀",
        "Last on the board, but you got here. {deaths} of pure dedication. 💀",
    ],
}


def plural(n: int, word: str) -> str:
    return f"{n:,} {word}" if n == 1 else f"{n:,} {word}s"


def tier(rank: int, total: int) -> str:
    if rank == 1:
        return "first"
    if rank <= 3:
        return "podium"
    if total >= MIN_BOARD_FOR_LAST_PLACE and rank == total:
        return "last"
    return "mid"


def flavor_line(rank: int, total: int, deaths: int, rng: Optional[random.Random] = None) -> str:
    pick = (rng or random).choice(FLAVOR[tier(rank, total)])
    return pick.format(times=plural(deaths, "time"), deaths=plural(deaths, "death"))


def entry_key(entry: RosterEntry) -> str:
    """The stable id a character is tracked by: its game slug, or its normalized name if it has none."""
    return (entry.key or normalize_name(entry.name)).casefold()


def levels_of(roster: Roster) -> dict[str, int]:
    return {entry_key(e): e.level for e in roster.entries if isinstance(e.level, int)}


def find_new_sixties(previous: dict[str, int], roster: Roster) -> list[RosterEntry]:
    """Characters at 60 now that an earlier scan saw below 60. Anyone the earlier scan didn't see at all
    (new to the guild, or already 60 when tracking began) is deliberately left out."""
    out = []
    for e in roster.entries:
        before = previous.get(entry_key(e))
        if isinstance(e.level, int) and e.level >= LEVEL_CAP and before is not None and before < LEVEL_CAP:
            out.append(e)
    return sorted(out, key=lambda e: e.name.casefold())


def info_of(row) -> dict[str, Any]:
    try:
        return json.loads(row["info"] or "{}")
    except ValueError:
        return {}


def _name(row) -> str:
    text = discord.utils.escape_markdown(row["ingame_name"])
    return f"{text} (alt)" if row["is_alt"] else text


def board_lines(board: Sequence, rank: int, field: str = "deaths") -> list[str]:
    """Top three, plus the player's own spot when they are lower down. `field` is the column ranked on."""
    lines = [f"{MEDALS[i]} {_name(r)}: {r[field]:,}" for i, r in enumerate(board[:3], start=1)]
    if rank > 3:
        if rank > 4:
            lines.append("⋮")
        mine = board[rank - 1]
        lines.append(f"**#{rank}** {_name(mine)}: {mine[field]:,}")
    return lines


def stat_standing_text(board: Sequence, rank: int, field: str, label: str, unit: str) -> str:
    """Where a character stands on a most-of-something board (`board` is sorted highest first)."""
    total = len(board)
    me = board[rank - 1]
    head = f"You're currently **#{rank}** of **{total}** for most {label}!"
    if total == 1:
        return head
    other = board[1] if rank == 1 else board[rank - 2]
    who = f"{discord.utils.escape_markdown(other['ingame_name'])} ({other[field]:,})"
    gap = abs(me[field] - other[field])
    if gap == 0:
        return head + (f"\nTied with {who}, but you got there first" if rank == 1 else f"\nTied with {who}, who got there first")
    just = "Just " if gap <= 10 else ""
    return head + f"\n{just}{plural(gap, unit)} {'ahead of' if rank == 1 else 'behind'} {who}"


def quest_standing_text(board: Sequence, rank: int) -> str:
    return stat_standing_text(board, rank, "quests", "quests", "quest")


def honor_standing_text(board: Sequence, rank: int) -> str:
    return stat_standing_text(board, rank, "honorable_kills", "honorable kills", "honorable kill")


def _ranked_text(me, board: Optional[Sequence], field: str, standing) -> str:
    """The value of a stat field in the announcement: the count, then standing and top three when there's a board."""
    value = me[field]
    text = f"**{value:,}**" if value is not None else "unknown"
    rank = next((i for i, r in enumerate(board or [], start=1) if r["id"] == me["id"]), None)
    if rank is not None:
        text += "\n" + standing(board, rank) + "\n\n" + "\n".join(board_lines(board, rank, field))
    return text


def standing_text(board: Sequence, rank: int) -> str:
    """"You're currently #2 of 7 level 60s!" and how far they are from the next player up (or down, for #1)."""
    total = len(board)
    me = board[rank - 1]
    head = f"You're currently **#{rank}** of **{total}** level 60{'s' if total != 1 else ''}!"
    if total == 1:
        return head + "\nFirst to reach 60!"
    if rank == 1:
        other = board[1]
        gap = other["deaths"] - me["deaths"]
        who = f"{discord.utils.escape_markdown(other['ingame_name'])} ({other['deaths']:,})"
        if gap == 0:
            return head + f"\nTied with {who}, but you got there first"
        return head + f"\n{'Just ' if gap <= 5 else ''}{plural(gap, 'death')} ahead of {who}"
    ahead = board[rank - 2]
    gap = me["deaths"] - ahead["deaths"]
    who = f"{discord.utils.escape_markdown(ahead['ingame_name'])} ({ahead['deaths']:,})"
    if gap == 0:
        return head + f"\nTied with {who}, who got there first"
    return head + f"\n{'Just ' if gap <= 5 else ''}{plural(gap, 'death')} behind {who}"


def build_announcement(
    board: Sequence, rank: int, guild_name: str, rng: Optional[random.Random] = None,
    quest_board: Optional[Sequence] = None, honor_board: Optional[Sequence] = None,
    champions: Optional[Sequence[tuple[str, Optional[int]]]] = None,
) -> discord.Embed:
    """The "LEVEL 60 REACHED" post for the character at `rank` (1-based) on `board` (fewest deaths first).
    `quest_board` and `honor_board` are the same characters sorted most quests / most honorable kills first;
    without them only the counts are shown. `champions` is (title, role id) for each board the character now
    leads; it adds a champion line that tags the role."""
    me = board[rank - 1]
    info = info_of(me)
    total = len(board)
    who = f"**{discord.utils.escape_markdown(me['ingame_name'])}**"
    detail = " · ".join(p for p in (info.get("faction"), " ".join(x for x in (info.get("race"), info.get("class")) if x)) if p)
    embed = discord.Embed(
        title="🎉 LEVEL 60 REACHED",
        description=who + (f"\n{detail}" if detail else ""),
        colour=GOLD,
    )
    note = "(not counting battlegrounds)" if me["bg_known"] else "(includes battleground deaths)"
    embed.add_field(name="☠️ Deaths on the way up", value=f"**{me['deaths']:,}** {note}", inline=False)
    embed.add_field(
        name="🏆 Hall of Fewest Deaths",
        value=standing_text(board, rank) + "\n\n" + "\n".join(board_lines(board, rank)),
        inline=False,
    )
    embed.add_field(name="📜 Quests completed", value=_ranked_text(me, quest_board, "quests", quest_standing_text), inline=False)
    embed.add_field(
        name="⚔️ Honorable kills before 60",
        value=_ranked_text(me, honor_board, "honorable_kills", honor_standing_text), inline=False,
    )
    if champions:
        embed.add_field(name="👑 Champion", value=champion_lines(list(champions)), inline=False)
    embed.add_field(name="​", value=f"*{flavor_line(rank, total, me['deaths'], rng)}*", inline=False)
    embed.set_footer(text=f"Rankings are locked in at level 60 · {guild_name}")
    return embed


def questboard_lines(board: Sequence) -> list[str]:
    return [
        f"{MEDALS.get(i, f'**{i}.**')} {_name(r)} — {plural(r['quests'], 'quest')}" for i, r in enumerate(board, start=1)
    ]


def board_summary(board: Sequence, user_id: Optional[int], field: str, unit: str) -> list[str]:
    """The top three, then the caller's own characters if they are further down."""
    def line(rank, r):
        return f"{MEDALS[rank]} {_name(r)} — {plural(r[field], unit)}" if rank <= 3 else f"**#{rank}** {_name(r)} — {plural(r[field], unit)}"

    lines = [line(i, r) for i, r in enumerate(board[:3], start=1)]
    last = 3
    for rank, r in enumerate(board, start=1):
        if rank <= 3 or user_id is None or r["user_id"] != user_id:
            continue
        if rank > last + 1:
            lines.append("⋮")
        lines.append(line(rank, r))
        last = rank
    return lines


def questboard_summary(board: Sequence, user_id: Optional[int]) -> list[str]:
    """/questboard: the top three, then the caller's own characters if they are further down."""
    return board_summary(board, user_id, "quests", "quest")


def honorboard_summary(board: Sequence, user_id: Optional[int]) -> list[str]:
    """/honorboard: the top three, then the caller's own characters if they are further down."""
    return board_summary(board, user_id, "honorable_kills", "honorable kill")


def deathboard_lines(board: Sequence) -> list[str]:
    lines = []
    for i, r in enumerate(board, start=1):
        marker = MEDALS.get(i, f"**{i}.**")
        extra = "" if r["bg_known"] else " *(incl. BGs)*"
        lines.append(f"{marker} {_name(r)} — {plural(r['deaths'], 'death')}{extra}")
    return lines
