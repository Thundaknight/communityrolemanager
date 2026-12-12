"""The WoW: Forever rank ladder: rank rules, the weekly promotion window and the Saturday plan.

Pure functions only (no Discord or Battle.net calls), so the rules are easy to test. The commands live in
`bot/cogs/ladder.py`.

Rules:
- Ranks are per character. Each rank's requirements include those of the ranks below it.
- A character moves up at most one rank per promotion week (Saturday 12:00 to Saturday 11:59 Pacific),
  and only when it was online in the last 7 days. An unknown last-seen date does not block a promotion.
- A character with a known last-seen date more than 30 days ago drops one rank per week until it reaches its
  floor: the highest of Pupil-Snowcaller it still meets (level and time in the guild never go down), so in
  practice only Glacial Adept, Frostkeeper and Frostsage drop, down to Snowcaller. Ranks 9-10 (appointed) are never changed
  by the weekly run, and nobody is dropped while their level or time in the guild is unknown.
- Time in the guild counts from TENURE_START at the earliest.
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Optional

from .events import event_zone

FROSTLING, PUPIL, SCHOLAR, RIMEWALKER, SNOWCALLER, GLACIAL_ADEPT, FROSTKEEPER, FROSTSAGE, ICEWARDEN, HEADMASTER = range(1, 11)
RANK_NAMES = {
    FROSTLING: "Frostling", PUPIL: "Pupil", SCHOLAR: "Scholar", RIMEWALKER: "Rimewalker", SNOWCALLER: "Snowcaller",
    GLACIAL_ADEPT: "Glacial Adept", FROSTKEEPER: "Frostkeeper", FROSTSAGE: "Frostsage", ICEWARDEN: "Icewarden",
    HEADMASTER: "Headmaster",
}
TOP_EARNED = FROSTSAGE          # ranks above this are appointed
APPOINTED = (ICEWARDEN, HEADMASTER)

TENURE_START = datetime.date(2026, 12, 5)
MAX_PROFESSION_SKILL = 300      # assumed cap of a primary profession in WoW: Forever
ATTENDANCE_NEEDED = 50.0
EVENTS_NEEDED = 5
ACTIVE_DAYS = 7
INACTIVE_DAYS = 30
PROMOTION_HOUR = 12             # Saturday, local time (event_zone)
SATURDAY = 5

# Requirement summary shown in the promotion post and /rank.
RANK_SUMMARY = {
    FROSTLING: "joined the guild",
    PUPIL: "level 20",
    SCHOLAR: "level 40 + 14 days in the guild",
    RIMEWALKER: "level 50 + 30 days in the guild",
    SNOWCALLER: "level 60",
    GLACIAL_ADEPT: "level 60 + 50% raid attendance or a max-rank profession",
    FROSTKEEPER: "50% raid attendance + 2 max-rank professions",
    FROSTSAGE: f"Frostkeeper + led {EVENTS_NEEDED} events",
    ICEWARDEN: "appointed",
    HEADMASTER: "appointed",
}


def rank_name(rank: int) -> str:
    return RANK_NAMES.get(rank, f"Rank {rank}")


@dataclass
class Facts:
    """What is known about one character. None means unknown."""
    level: Optional[int] = None
    days: Optional[int] = None              # days in the guild, counted from TENURE_START at the earliest
    attendance: Optional[float] = None      # GuildOS attendance %, None when no import has it
    professions: Optional[list[tuple[str, Optional[int], Optional[int]]]] = None   # None = couldn't be read
    events_led: int = 0
    last_seen: Optional[datetime.date] = None
    marked_inactive: bool = False           # an officer marked it inactive; last_seen is then derived from that

    @property
    def maxed(self) -> Optional[list[str]]:
        if self.professions is None:
            return None
        return [name for name, skill, _ in self.professions if isinstance(skill, int) and skill >= MAX_PROFESSION_SKILL]


@dataclass
class Check:
    met: Optional[bool]     # None = can't tell
    text: str


def _level(f: Facts, need: int) -> Check:
    have = "?" if f.level is None else f.level
    return Check(None if f.level is None else f.level >= need, f"Level {have}/{need}")


def _days(f: Facts, need: int) -> Check:
    have = "?" if f.days is None else f.days
    return Check(None if f.days is None else f.days >= need, f"{have}/{need} days in the guild")


def _attendance_text(f: Facts) -> str:
    return "no GuildOS data" if f.attendance is None else f"{f.attendance:g}%"


def _attendance(f: Facts) -> Check:
    met = None if f.attendance is None else f.attendance >= ATTENDANCE_NEEDED
    return Check(met, f"Raid attendance {_attendance_text(f)}/{ATTENDANCE_NEEDED:g}%")


def _professions_text(f: Facts) -> str:
    maxed = f.maxed
    if maxed is None:
        return "couldn't be read"
    return ", ".join(maxed) if maxed else "none"


def _professions(f: Facts, need: int) -> Check:
    maxed = f.maxed
    met = None if maxed is None else len(maxed) >= need
    count = "?" if maxed is None else len(maxed)
    return Check(met, f"Max-rank professions {count}/{need} ({_professions_text(f)})")


def requirements(rank: int, f: Facts) -> list[Check]:
    """Everything a character needs to hold `rank` (1-8), including the ranks below it."""
    if rank <= FROSTLING:
        return []
    if rank == PUPIL:
        return [_level(f, 20)]
    if rank == SCHOLAR:
        return [_level(f, 40), _days(f, 14)]
    if rank == RIMEWALKER:
        return [_level(f, 50), _days(f, 30)]
    checks = [_level(f, 60), _days(f, 30)]
    if rank == SNOWCALLER:
        return checks
    if rank == GLACIAL_ADEPT:
        att, prof = _attendance(f), _professions(f, 1)
        if att.met or prof.met:
            met: Optional[bool] = True
        elif att.met is False and prof.met is False:
            met = False
        else:
            met = None
        return checks + [Check(met, f"{att.text} **or** {prof.text}")]
    checks += [_attendance(f), _professions(f, 2)]
    if rank == FROSTKEEPER:
        return checks
    if rank == FROSTSAGE:
        return checks + [Check(f.events_led >= EVENTS_NEEDED, f"Events led {f.events_led}/{EVENTS_NEEDED}")]
    raise ValueError(f"rank {rank} is appointed and has no requirements")


def activity_check(f: Facts, today: datetime.date) -> Check:
    """Online in the last 7 days. Unknown (no GuildOS last-seen date) does not block a promotion."""
    if f.last_seen is None:
        return Check(None, "Online in the last 7 days (no last-seen date from GuildOS; not checked)")
    days = (today - f.last_seen).days
    if f.marked_inactive:
        return Check(False, f"Online in the last {ACTIVE_DAYS} days (marked inactive by an officer; counted as last seen {f.last_seen.isoformat()})")
    return Check(days <= ACTIVE_DAYS, f"Online in the last {ACTIVE_DAYS} days (last seen {f.last_seen.isoformat()})")


def meets(rank: int, f: Facts) -> bool:
    return all(c.met is True for c in requirements(rank, f))


MARKED_INACTIVE_DAYS = 7      # a character marked inactive counts as last seen this many days before the mark


def marked_last_seen(inactive_since: Optional[str]) -> Optional[datetime.date]:
    """The last-seen date an officer's inactive mark stands for: 7 days before the day it was set."""
    value = parse_time(inactive_since)
    if value is None:
        return None
    return value.astimezone(event_zone()).date() - datetime.timedelta(days=MARKED_INACTIVE_DAYS)


def is_inactive(f: Facts, today: datetime.date) -> bool:
    return f.last_seen is not None and (today - f.last_seen).days > INACTIVE_DAYS


def floor_rank(f: Facts) -> Optional[int]:
    """The lowest rank an inactive character can drop to: the highest of Pupil-Snowcaller it still meets,
    since level and time in the guild never go down (Frostling if it meets none). None when its level or
    time in the guild is unknown, so it can't be worked out safely."""
    if f.level is None or f.days is None:
        return None
    return max((r for r in range(PUPIL, SNOWCALLER + 1) if meets(r, f)), default=FROSTLING)


# ---- the promotion week ----------------------------------------------------------------
def week_start(now: datetime.datetime) -> datetime.datetime:
    """Start (UTC) of the promotion week holding `now`: the latest Saturday 12:00 local time at or before it."""
    zone = event_zone()
    local = now.astimezone(zone)
    day = local.date() - datetime.timedelta(days=(local.weekday() - SATURDAY) % 7)
    start = datetime.datetime.combine(day, datetime.time(PROMOTION_HOUR), tzinfo=zone)
    if start > local:
        start = datetime.datetime.combine(day - datetime.timedelta(days=7), datetime.time(PROMOTION_HOUR), tzinfo=zone)
    return start.astimezone(datetime.timezone.utc)


def parse_time(text: Optional[str]) -> Optional[datetime.datetime]:
    if not text:
        return None
    try:
        value = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)


def in_week(text: Optional[str], now: datetime.datetime) -> bool:
    """Whether a stored UTC time falls in the promotion week holding `now`."""
    value = parse_time(text)
    return value is not None and value >= week_start(now)


def promotion_skip(char_skip: Optional[str], guild_skip: Optional[str], now: datetime.datetime) -> Optional[str]:
    """The skip time that decides this week's promotion: the guild-wide one while it is in this week, else the
    character's own."""
    return guild_skip if in_week(guild_skip, now) else char_skip


def tenure_start(snapshot_entry: Optional[dict]) -> Optional[datetime.date]:
    """The day this character's time in the guild counts from, or None if it isn't in the snapshot.
    Characters already there when tracking began count from TENURE_START."""
    if snapshot_entry is None:
        return None
    try:
        first = datetime.date.fromisoformat(snapshot_entry.get("first_seen") or "")
    except ValueError:
        return TENURE_START
    if not snapshot_entry.get("joined_seen"):
        return TENURE_START
    return max(first, TENURE_START)


def days_since(start: Optional[datetime.date], today: datetime.date) -> Optional[int]:
    return None if start is None else max(0, (today - start).days)


# ---- the weekly plan -------------------------------------------------------------------
PROMOTE, DEMOTE, RESET = "promote", "demote", "reset"


@dataclass
class Status:
    """Where one character stands for the next promotion."""
    rank: int
    next_rank: Optional[int]                # None at the top of the earned ladder or for appointed ranks
    checks: list[Check] = field(default_factory=list)
    activity: Optional[Check] = None
    blocked: str = ""                       # why it can't be promoted this week even if it qualifies

    @property
    def qualifies(self) -> bool:
        return self.next_rank is not None and all(c.met is True for c in self.checks)

    @property
    def eligible(self) -> bool:
        return self.qualifies and not self.blocked and (self.activity is None or self.activity.met is not False)


def status(rank: int, f: Facts, now: datetime.datetime, promoted_at: Optional[str] = None,
           skip_week: Optional[str] = None) -> Status:
    today = now.astimezone(event_zone()).date()
    if rank >= TOP_EARNED:
        return Status(rank, None)
    nxt = rank + 1
    blocked = ""
    if in_week(skip_week, now):
        blocked = "promotion skipped by an officer this week"
    elif in_week(promoted_at, now):
        blocked = "already promoted this week"
    return Status(rank, nxt, requirements(nxt, f), activity_check(f, today), blocked)


@dataclass
class Change:
    key: str
    name: str
    kind: str           # PROMOTE, DEMOTE or RESET
    old: int
    new: int
    note: str = ""      # e.g. "last seen unknown"


def decide(key: str, name: str, rank: int, f: Facts, now: datetime.datetime, promoted_at: Optional[str] = None,
           skip_week: Optional[str] = None, demoted_at: Optional[str] = None) -> tuple[Optional[Change], Status]:
    """This week's change for one character (or None) and its status."""
    today = now.astimezone(event_zone()).date()
    st = status(rank, f, now, promoted_at, skip_week)
    if rank in APPOINTED:
        return None, st
    if is_inactive(f, today):
        floor = floor_rank(f)
        if floor is not None and floor < rank and not in_week(demoted_at, now):
            seen = f.last_seen.isoformat()
            note = f"marked inactive, counted as last seen {seen}" if f.marked_inactive else f"last seen {seen}"
            return Change(key, name, DEMOTE, rank, max(floor, rank - 1), note), st
    if st.eligible:
        note = "last seen unknown" if st.activity is not None and st.activity.met is None else ""
        return Change(key, name, PROMOTE, rank, st.next_rank, note), st
    return None, st
