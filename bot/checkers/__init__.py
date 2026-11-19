"""Game API checks.

Each game is one small plug-in that can fetch a guild's in-game roster and find a player in
it. The rest of the bot only uses the functions in this file, so adding a game means writing
one module and registering it in CHECKERS.

A check never approves anyone. Its result is shown to officers, and a failed check is reported
as "error" so they can still decide by hand.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Optional


class CheckError(Exception):
    """The in-game roster could not be fetched or understood. The text is shown to officers."""


class LinkMismatch(CheckError):
    """The game's data contradicts the link (wrong server or wrong guild), so it must not be used."""


@dataclass
class RosterEntry:
    name: str
    detail: str = ""
    server: Optional[int] = None
    key: Optional[str] = None       # the game's own player ID, when names aren't unique
    level: Optional[int] = None     # the player's in-game level, when the game reports one


@dataclass
class Roster:
    label: str                      # e.g. "[SNOW] The Arctic Academy"
    server: Optional[int]
    entries: list[RosterEntry] = field(default_factory=list)
    # False when the game publishes no member list (EVE): players are then looked up one by
    # one, and members who haven't registered can't be listed.
    complete: bool = True
    member_count: Optional[int] = None
    ref: str = ""                   # the link this roster was fetched for


def normalize_name(name: str) -> str:
    """Compare names without a leading [TAG], surrounding spaces or letter case,
    so "[SNOW]StarlordThunder" matches "StarlordThunder"."""
    return re.sub(r"^\s*\[[^\]]*\]\s*", "", name or "").strip().casefold()


class Checker:
    key = ""
    #: shown by /guild link when the admin gets the format wrong
    link_help = ""
    needs_server = False

    needs_region = False
    #: the daily check keeps a snapshot of the in-game roster and reports who left since the last one
    tracks_departures = False
    #: appended to a "not found" result, for games whose API lags behind the game
    not_found_hint = ""

    def parse_link(self, ingame_id: str, server: Optional[int], region: Optional[str] = None) -> str:
        """Validate admin input and return the string stored on the guild. Raises ValueError."""
        raise NotImplementedError

    def describe_link(self, link: str) -> str:
        return link

    async def resolve_link(self, link: str) -> str:
        """Turn what the admin gave into the final stored link (may ask the game's API)."""
        return link

    async def fetch(self, link: str) -> Roster:
        raise NotImplementedError

    async def prepare(self, roster: Roster, names: list[str]) -> None:
        """Called before many `find` calls, so a checker can look players up in bulk."""

    def miss_reason(self, name: str, extra: dict) -> str:
        """Why the last `find` for this player came back empty, if the checker knows."""
        return ""

    async def find(self, roster: Roster, name: str, extra: dict) -> Optional[RosterEntry]:
        """Find one player in a roster. May raise CheckError if a lookup it needs fails."""
        wanted = normalize_name(name)
        for entry in roster.entries:
            if normalize_name(entry.name) == wanted:
                return entry
        return None


CHECKERS: dict[str, Checker] = {}
_cache: dict[tuple[str, str], tuple[float, Roster]] = {}
CACHE_SECONDS = 600


def register(checker: Checker) -> None:
    CHECKERS[checker.key] = checker


def get_checker(key: Optional[str]) -> Optional[Checker]:
    return CHECKERS.get(key or "")


async def get_roster(checker: Checker, link: str, max_age: float = CACHE_SECONDS) -> Roster:
    """Fetch a roster, reusing a recent copy so a burst of applications makes one request."""
    key = (checker.key, link)
    hit = _cache.get(key)
    if hit is not None and max_age > 0 and time.monotonic() - hit[0] < max_age:
        return hit[1]
    roster = await checker.fetch(link)
    _cache[key] = (time.monotonic(), roster)
    return roster


def clear_cache() -> None:
    _cache.clear()


def _where(roster: Roster) -> str:
    return f"{roster.label} (server {roster.server})" if roster.server is not None else roster.label


async def check_player(checker: Checker, link: str, name: str, extra: dict) -> dict:
    """Look one player up. Returns {"status": "found" | "not_found" | "error", "text": ...}."""
    try:
        roster = await get_roster(checker, link)
        entry = await checker.find(roster, name, extra)
    except CheckError as exc:
        return {"status": "error", "text": f"Check failed: {exc}"}
    except Exception as exc:  # a checker bug must never block an application
        return {"status": "error", "text": f"Check failed: {type(exc).__name__}"}
    if entry is None:
        if roster.complete:
            text = f"Not found in {_where(roster)}. {len(roster.entries)} members checked."
        else:
            text = f"Not in {_where(roster)}."
        for extra_text in (checker.miss_reason(name, extra), checker.not_found_hint):
            if extra_text:
                text += f" {extra_text}"
        return {"status": "not_found", "text": text}
    text = f"Found in {_where(roster)}"
    if entry.detail:
        text += f": {entry.detail}"
    if entry.server is not None and roster.server is not None and entry.server != roster.server:
        text += f". Listed under home server {entry.server}"
    return {"status": "found", "text": text + ".", "level": entry.level}


from . import eve, stfc, swgoh, wowforever  # noqa: E402,F401  (each registers itself)
