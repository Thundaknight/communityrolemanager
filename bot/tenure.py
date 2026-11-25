"""How long a character has been in its in-game guild, from the daily roster snapshots.

Neither the game APIs nor the sites give a join date, so the daily check records the day it first saw
each character (see `build_snapshot` below). A character already in the guild at the
first snapshot only gets "at least" a length, since its real join day is unknown.
"""
from __future__ import annotations

import datetime
import json
import re
from typing import Optional

from .checkers import Roster, get_checker, get_roster, normalize_name


def today() -> datetime.date:
    return datetime.datetime.now(datetime.timezone.utc).date()


def snapshot_of(roster: Roster) -> list[dict]:
    return [{"name": e.name, "key": e.key, "level": e.level} for e in roster.entries]


def build_snapshot(
    roster: Roster, old: list[dict], today: datetime.date, fallback_seen: str, owners: Optional[dict] = None,
) -> list[dict]:
    """Today's snapshot. Each character keeps the date it was first seen in the guild. `joined_seen` is True
    when we watched it join (it appeared after tracking began), False when it was already there at the first
    snapshot, so its real time in the guild is longer than we can say. `owners` maps id(roster entry) to
    (discord user id, is alt) for registered characters; it is stored so a later report can still name the
    owner of someone who has since left the game guild."""
    by_key = {(o.get("key") or "").casefold(): o for o in old if o.get("key")}
    by_name = {normalize_name(o.get("name", "")): o for o in old}
    entries = []
    for entry, d in zip(roster.entries, snapshot_of(roster)):
        owner = (owners or {}).get(id(entry))
        if owner:
            d["owner"] = [owner[0], bool(owner[1])]
        prev = (by_key.get((d["key"] or "").casefold()) if d["key"] else None) or by_name.get(normalize_name(d["name"]))
        if prev is not None:
            d["first_seen"] = prev.get("first_seen") or fallback_seen
            d["joined_seen"] = bool(prev.get("joined_seen"))
        else:
            d["first_seen"] = today.isoformat()
            d["joined_seen"] = bool(old)   # an empty `old` means this is the first snapshot
        entries.append(d)
    return entries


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


async def ensure_baseline(db, guild_id: int) -> None:
    """If a tracked guild has no snapshot yet, take the first one now, quietly, so time in the guild can be shown
    before the first daily run. Follows the daily check's rules: the check must be on, with an officer channel
    and an in-game link, for a game that tracks joins and leaves."""
    try:
        row = await db.get_guild_by_id(guild_id)
        if row is None or not row["daily_check_enabled"] or row["officer_channel_id"] is None or not row["ingame_link"]:
            return
        checker = get_checker(row["checker"])
        if checker is None or not checker.tracks_departures:
            return
        roster = await get_roster(checker, row["ingame_link"])
        if not roster.complete or not roster.entries:
            return
        day = today()
        await db.save_snapshot(guild_id, row["ingame_link"], build_snapshot(roster, [], day, day.isoformat()))
    except Exception:  # a lookup problem just means no time in guild is shown
        return


async def guild_tenure(db, guild_id: int, ingame_name: str, key: Optional[str] = None) -> str:
    """The tenure length for one character of a guild, or "" if it isn't tracked. The first call for a tracked
    guild with no snapshot takes the baseline."""
    snapshot = await db.get_snapshot(guild_id)
    if snapshot is None:
        await ensure_baseline(db, guild_id)
        snapshot = await db.get_snapshot(guild_id)
    if snapshot is None:
        return ""
    name = normalize_name(ingame_name)
    wanted = {name, re.sub(r"\s+", "-", name)} | ({key.casefold()} if key else set())
    for entry in json.loads(snapshot["entries"]):
        if normalize_name(entry.get("name", "")) in wanted or (entry.get("key") or "").casefold() in wanted:
            return tenure_length(entry, today())
    return ""
