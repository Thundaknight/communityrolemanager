"""How long a character has been in its in-game guild, from the daily roster snapshots.

Neither the game APIs nor the sites give a join date, so the daily check records the day it first saw
each character (see `build_snapshot` in cogs/rostercheck.py). A character already in the guild at the
first snapshot only gets "at least" a length, since its real join day is unknown.
"""
from __future__ import annotations

import datetime
import json
import re
from typing import Optional

from .checkers import normalize_name


def today() -> datetime.date:
    return datetime.datetime.now(datetime.timezone.utc).date()


def tenure_length(entry: dict, on: datetime.date) -> str:
    """e.g. "3 days", "2 months", "at least 13 days (tracked since 2026-11-01)" or, on the first day of
    tracking, "since tracking began (2026-11-01)". Empty if unknown."""
    try:
        first = datetime.date.fromisoformat(entry.get("first_seen") or "")
    except ValueError:
        return ""
    days = max(0, (on - first).days)
    if days < 1 and not entry.get("joined_seen"):
        return f"since tracking began ({first.isoformat()})"
    if days < 1:
        length = "under a day"
    elif days < 60:
        length = f"{days} day{'s' if days != 1 else ''}"
    else:
        length = f"{round(days / 30.4)} months"
    if entry.get("joined_seen"):
        return length
    return f"at least {length} (tracked since {first.isoformat()})"


def tenure_text(entry: dict, on: datetime.date) -> str:
    length = tenure_length(entry, on)
    return f"in the guild {length}" if length else ""


async def guild_tenure(db, guild_id: int, ingame_name: str, key: Optional[str] = None) -> str:
    """The tenure length for one character of a guild, or "" if the daily check hasn't tracked it."""
    snapshot = await db.get_snapshot(guild_id)
    if snapshot is None:
        return ""
    name = normalize_name(ingame_name)
    wanted = {name, re.sub(r"\s+", "-", name)} | ({key.casefold()} if key else set())
    for entry in json.loads(snapshot["entries"]):
        if normalize_name(entry.get("name", "")) in wanted or (entry.get("key") or "").casefold() in wanted:
            return tenure_length(entry, today())
    return ""
