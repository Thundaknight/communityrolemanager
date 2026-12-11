"""/event leaderboards: who gained the most of a statistic between /event start and /event end.

Pure functions only (no Discord calls apart from building embeds), so the rules are easy to test. The
commands and the 15-minute refresh live in `bot/cogs/events.py`.

Rules:
- A character's gain is its latest total minus its total when the bot first saw it during the event
  (at /event start, or at the first refresh after it joined the guild or reached level 10).
- Only characters that gained something are ranked. Equal gains share a rank; names break the order.
- Boards show the top five, then the viewer's own characters if they are further down.
"""
from __future__ import annotations

import functools
import json
import os
from importlib import resources
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from typing import Optional, Sequence
from zoneinfo import ZoneInfo

import discord

from .checkers import normalize_name
from .level60 import MEDALS, plural

TOP = 5
MAX_OWN_LINES = 5   # the viewer's own characters below the top five
MAX_TIED = 10       # winners named per statistic when many share first place

# key -> (emoji, board title, unit for plural())
STATS = {
    "honorable_kills": ("⚔️", "Honorable Kills", "honorable kill"),
    "quests": ("📜", "Quests Completed", "quest"),
    "creature_kills": ("🐺", "Creatures Killed", "creature kill"),
}
# The /event create dropdown: choice value -> statistics tracked.
TRACK_CHOICES = {
    "honorable_kills": ["honorable_kills"],
    "quests": ["quests"],
    "creature_kills": ["creature_kills"],
    "all": list(STATS),
}
TRACK_LABELS = {
    "honorable_kills": "Honorable kills",
    "quests": "Quests completed",
    "creature_kills": "Creatures killed",
    "all": "All three",
}


# How /event create and /event edit read `ends`. Typed times are in EVENT_TIMEZONE (default Pacific time,
# daylight saving included); posts show them as Discord timestamps, in each reader's own time zone.
END_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d %I:%M %p", "%Y-%m-%d %I:%M%p", "%Y-%m-%d %I %p", "%Y-%m-%d %I%p")
END_EXAMPLE = "2026-12-10 20:00"


def event_zone() -> ZoneInfo:
    return _zone(os.environ.get("EVENT_TIMEZONE") or "America/Vancouver")


@functools.lru_cache(maxsize=None)
def _zone(key: str) -> ZoneInfo:
    """Time zone rules from the `tzdata` package when it has them. Python otherwise reads the system's files
    first, and an older Docker image can have outdated rules (British Columbia's move to year-round UTC-7 in
    November 2026, for example). `tzdata` is reinstalled at its latest version on every rebuild."""
    try:
        with resources.files("tzdata.zoneinfo").joinpath(*key.split("/")).open("rb") as fh:
            return ZoneInfo.from_file(fh, key=key)
    except (ModuleNotFoundError, FileNotFoundError, IsADirectoryError, ValueError):
        return ZoneInfo(key)


def local_today(now: Optional[datetime] = None) -> date:
    """Today's date in the bot's time zone (EVENT_TIMEZONE, default Pacific time)."""
    return (now or datetime.now(timezone.utc)).astimezone(event_zone()).date()


def daily_time(env_name: str, default: str) -> time:
    """A time of day for a daily task, read from `env_name` as HH:MM in the bot's time zone. A bad value
    falls back to `default`."""
    for text in (os.environ.get(env_name, ""), default):
        try:
            hour, minute = (int(part) for part in text.strip().split(":"))
            return time(hour % 24, minute % 60, tzinfo=event_zone())
        except ValueError:
            continue
    raise ValueError(f"bad default time {default!r}")


def parse_end(text: str, now: Optional[datetime] = None) -> str:
    """Read a typed end time and return it as a UTC ISO time (the database's format).
    Raises ValueError with a message for the user if it can't be read or isn't in the future."""
    cleaned = " ".join((text or "").replace("T", " ").split()).upper()
    for fmt in END_FORMATS:
        try:
            local = datetime.strptime(cleaned, fmt)
            break
        except ValueError:
            continue
    else:
        raise ValueError(f"I couldn't read `{text}` as a date and time. Use the form `{END_EXAMPLE}` (24-hour) or `2026-12-10 8:00 PM`.")
    zone = event_zone()
    end = local.replace(tzinfo=zone).astimezone(timezone.utc)
    current = now or datetime.now(timezone.utc)
    if end <= current:
        raise ValueError(f"The end time has to be in the future; `{text}` ({zone.key} time) has already passed.")
    return end.isoformat(timespec="seconds")


def is_past(iso: Optional[str], now: Optional[datetime] = None) -> bool:
    if not iso:
        return False
    return datetime.fromisoformat(iso) <= (now or datetime.now(timezone.utc))


@dataclass
class Gain:
    key: str
    name: str
    gain: int
    user_id: Optional[int] = None
    is_alt: bool = False


def _totals(text: str) -> dict:
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def gains(progress: Sequence, stat: str, owners: dict) -> list[Gain]:
    """Everyone who gained something in `stat`, best first. `owners` is registered_owners():
    normalized name or slug -> (Discord user id, is an alt)."""
    out = []
    for r in progress:
        try:
            gain = int(_totals(r["latest"]).get(stat) or 0) - int(_totals(r["start"]).get(stat) or 0)
        except (TypeError, ValueError):
            continue
        if gain <= 0:
            continue
        owner = owners.get(r["char_key"].casefold()) or owners.get(normalize_name(r["ingame_name"]))
        out.append(Gain(r["char_key"], r["ingame_name"], gain, owner[0] if owner else None, bool(owner and owner[1])))
    out.sort(key=lambda g: (-g.gain, g.name.casefold()))
    return out


def ranked(board: Sequence[Gain]) -> list[tuple[int, Gain]]:
    """Ranks with ties shared: 10, 10, 7 -> 1, 1, 3."""
    out, rank = [], 0
    for i, g in enumerate(board):
        if i == 0 or g.gain != board[i - 1].gain:
            rank = i + 1
        out.append((rank, g))
    return out


def board_lines(board: Sequence[Gain], stat: str, user_id: Optional[int] = None) -> list[str]:
    """The top five, then up to five of the viewer's own characters if they are further down."""
    unit = STATS[stat][2]

    def line(rank: int, g: Gain) -> str:
        marker = MEDALS.get(rank, f"**#{rank}**")
        who = f"**{discord.utils.escape_markdown(g.name)}**"
        if g.user_id is not None:
            who += f" ({'alt of ' if g.is_alt else ''}<@{g.user_id}>)"
        return f"{marker} {who} — +{plural(g.gain, unit)}"

    rows = ranked(board)
    lines = [line(rank, g) for rank, g in rows[:TOP]]
    prev, own = TOP - 1, 0
    for i, (rank, g) in enumerate(rows):
        if i < TOP or user_id is None or g.user_id != user_id or own >= MAX_OWN_LINES:
            continue
        if i > prev + 1:
            lines.append("⋮")
        lines.append(line(rank, g))
        prev, own = i, own + 1
    return lines


def stats_of(event) -> list[str]:
    return [s for s in _totals_list(event["stats"]) if s in STATS]


def _totals_list(text: str) -> list:
    try:
        data = json.loads(text or "[]")
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def tracked_text(stats: Sequence[str]) -> str:
    return ", ".join(f"{STATS[s][0]} {STATS[s][1]}" for s in stats)


def timestamp(iso: Optional[str], style: str = "f") -> str:
    """A Discord timestamp, shown in each reader's own time zone."""
    if not iso:
        return "unknown"
    try:
        return f"<t:{int(datetime.fromisoformat(iso).timestamp())}:{style}>"
    except ValueError:
        return iso


# Shown at the bottom of the start announcement and /event status, while the event can still be joined in.
RULES = (
    "• Only characters level 10 or higher count; Battle.net can't see them before that.\n"
    "• Your numbers only update when you log out, so relog to have your progress counted.\n"
    "• You must be in the guild in game. Characters that join or reach level 10 during the event count from when the bot first sees them."
)


def ends_line(event) -> Optional[str]:
    if not event["ends_at"]:
        return None
    return f"⏰ Ends {timestamp(event['ends_at'])} ({timestamp(event['ends_at'], 'R')})"


def _header(event) -> list[str]:
    lines = [f"Guild: **{discord.utils.escape_markdown(event['guild_name'])}**"]
    if event["sponsor"]:
        # In-game name as text: never a mention, so the sponsor isn't pinged.
        lines.append(f"🤝 **Sponsored by** {discord.utils.escape_markdown(event['sponsor'])}")
    if event["reward"]:
        lines.append(f"🎁 **Reward:** {event['reward']}")
    return lines


def start_embed(event, tracked: int) -> discord.Embed:
    lines = _header(event) + [
        f"📈 **Tracking:** {tracked_text(stats_of(event))}",
        f"⏱️ Started {timestamp(event['started_at'])}",
        *([ends_line(event)] if event["ends_at"] else []),
        "",
        "Every character in the guild counts, alts included. Use `/event status` to see the standings.",
    ]
    embed = discord.Embed(title=f"📣 {event['name']} has started!", description="\n".join(lines), colour=discord.Colour.green())
    embed.add_field(name="📋 Rules", value=RULES, inline=False)
    embed.set_footer(text=f"{tracked} character(s) tracked")
    return embed


def standings_embed(event, progress: Sequence, owners: dict, user_id: Optional[int] = None, final: bool = False) -> discord.Embed:
    """/event status (final=False) and the results posted by /event end (final=True)."""
    lines = _header(event) + [f"⏱️ Started {timestamp(event['started_at'])}"]
    if final:
        lines.append(f"🏁 Ended {timestamp(event['ended_at'])}")
    else:
        if event["ends_at"]:
            lines.append(ends_line(event))
        lines.append(f"🔄 Numbers as of {timestamp(event['refreshed_at'], 'R')} (refreshed every 15 minutes)")
    embed = discord.Embed(
        title=f"🏆 {event['name']} · Final Results" if final else f"📊 {event['name']} · Current Standings",
        description="\n".join(lines),
        colour=discord.Colour.gold() if final else discord.Colour.blurple(),
    )
    for stat in stats_of(event):
        emoji, title, _ = STATS[stat]
        board = gains(progress, stat, owners)
        text = "\n".join(board_lines(board, stat, user_id)) or "Nobody has gained any yet."
        embed.add_field(name=f"{emoji} Most {title}", value=text[:1024], inline=False)
    if not final:
        embed.add_field(name="📋 Rules", value=RULES, inline=False)
    embed.set_footer(text=f"{len(progress)} character(s) tracked")
    return embed


def winners(event, progress: Sequence, owners: dict, present=lambda user_id: True) -> tuple[list[str], list[int]]:
    """The results post's text: one line per statistic naming its winner (everyone sharing first place),
    and the Discord users to ping. A registered winner still in the server (`present`) is tagged, with the
    character name after it; anyone else is named in bold."""
    lines: list[str] = []
    ids: list[int] = []
    for stat in stats_of(event):
        emoji, title, unit = STATS[stat]
        top = [g for rank, g in ranked(gains(progress, stat, owners)) if rank == 1]
        if not top:
            continue
        names = []
        for g in top[:MAX_TIED]:
            name = discord.utils.escape_markdown(g.name)
            if g.user_id is not None and present(g.user_id):
                names.append(f"<@{g.user_id}> ({name})")
                if g.user_id not in ids:
                    ids.append(g.user_id)
            else:
                names.append(f"**{name}**")
        if len(top) > MAX_TIED:
            names.append(f"and {len(top) - MAX_TIED} more")
        lines.append(f"{emoji} Most {title}: {', '.join(names)} with +{plural(top[0].gain, unit)}")
    return lines, ids
