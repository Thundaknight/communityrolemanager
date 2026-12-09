"""World of Warcraft: Forever check, using the Battle.net API.

Needs a free Battle.net developer client: create one at https://develop.battle.net/access/clients
and put its ID and secret in BATTLENET_CLIENT_ID and BATTLENET_CLIENT_SECRET.

IMPORTANT: as of November 2026 Blizzard has not documented the Forever API. The endpoints here
come from a community write-up of what works (Blizzard forums, "WoW: Forever API: what works
so far"), and the response layout is assumed to follow the long-standing retail guild roster
with Forever's `surname` and `slug` added. The parser is deliberately forgiving, and when it
can't understand an answer it says which fields it did receive, so it can be corrected quickly.

Forever has no realms. A guild is found by region plus its name slug, and is linked as
"<region>:<guild-slug>". Characters have a first name and a surname.

Known behaviour: a character only appears in the API from level 10 and after logging out, so
a new character shows as "not found" for a while.

Try it from the command line (add --raw to see the field names Blizzard sent):
    python -m bot.checkers.wowforever eu "Guild Name" "Firstname Surname"
"""
from __future__ import annotations

import base64
import os
import re
import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import aiohttp

from . import CheckError, Checker, LinkMismatch, Roster, RosterEntry, normalize_name, register

REGIONS = ("us", "eu", "kr", "tw")
LOCALES = {"us": "en_US", "eu": "en_GB", "kr": "ko_KR", "tw": "zh_TW"}
TOKEN_URL = "https://oauth.battle.net/token"
_LINK = re.compile(r"^(us|eu|kr|tw):([^\s/:]+)$")


def guild_slug(name: str) -> str:
    """Battle.net's usual slug rule: lower case, apostrophes dropped, spaces become hyphens."""
    text = re.sub(r"['’`]", "", (name or "").strip().lower())
    return re.sub(r"\s+", "-", text)


def full_name(first: Any, surname: Any) -> str:
    return " ".join(str(part).strip() for part in (first, surname) if part and str(part).strip())


def _name(value: Any) -> str:
    """Names sometimes arrive as plain text and sometimes as {"name": ...} or per-locale maps."""
    if isinstance(value, dict):
        value = value.get("name") or value.get("en_US") or value.get("en_GB") or next(iter(value.values()), "")
        return _name(value) if isinstance(value, dict) else str(value)
    return str(value or "")


MIN_PROFILE_LEVEL = 10


class CharacterUnavailable(CheckError):
    """The character can't be shown: under level 10, not logged out since, or not in the API."""


@dataclass
class CharacterCard:
    name: str
    level: int
    race: str
    faction: str
    class_name: str = "Unknown"
    professions: list[tuple[str, Optional[int], Optional[int]]] = field(default_factory=list)
    honorable_kills: Optional[int] = None
    total_kills: Optional[int] = None
    creature_kills: Optional[int] = None
    pvp_rank: Optional[int] = None
    # Current (not frozen at 60) values, worded and counted the way the level-60 record does it.
    deaths: Optional[int] = None
    deaths_bg_known: bool = False
    quests: Optional[int] = None
    slug: str = ""
    ruleset: str = "normal"
    avatar: Optional[str] = None


@dataclass
class LevelRecord:
    """What the level-60 announcement needs about one character."""
    name: str
    race: str
    class_name: str
    faction: str
    deaths: int                     # deaths outside battlegrounds when the API lets us tell, else all deaths
    bg_known: bool                  # False means `deaths` still includes battleground deaths
    quests: Optional[int] = None
    honorable_kills: Optional[int] = None


def _walk_statistics(categories: Any):
    for cat in categories or []:
        if not isinstance(cat, dict):
            continue
        for stat in cat.get("statistics") or []:
            if isinstance(stat, dict):
                yield stat
        yield from _walk_statistics(cat.get("sub_categories"))


def find_statistic(data: Any, name: str) -> Optional[int]:
    """The value of the achievement statistic called exactly `name` (case-insensitive)."""
    if not isinstance(data, dict):
        return None
    wanted = name.casefold()
    for stat in _walk_statistics(data.get("categories")):
        if _name(stat.get("name")).casefold() == wanted and isinstance(stat.get("quantity"), (int, float)):
            return int(stat["quantity"])
    return None


def _walk_statistics_with_path(categories: Any, path: tuple = ()):
    """Like _walk_statistics, but also yields the category names leading to each statistic."""
    for cat in categories or []:
        if not isinstance(cat, dict):
            continue
        here = path + (_name(cat.get("name")),)
        for stat in cat.get("statistics") or []:
            if isinstance(stat, dict):
                yield here, stat
        yield from _walk_statistics_with_path(cat.get("sub_categories"), here)


def _quantity(stat: dict) -> Optional[int]:
    value = stat.get("quantity")
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


# Statistics /event can track: key -> (environment override, default name). Honorable kills and quests
# share their override with the level-60 boards, so one correction fixes both.
EVENT_STAT_NAMES = {
    "honorable_kills": ("HONORABLE_KILLS_STAT", "Total Honorable Kills"),
    "quests": ("QUESTS_STAT", "Quests completed"),
    "creature_kills": ("CREATURE_KILLS_STAT", "Creatures killed"),
}


def stat_name(key: str) -> str:
    env, default = EVENT_STAT_NAMES[key]
    return os.environ.get(env) or default


# Names of the statistics the level-60 announcement reads. Blizzard has not documented Forever's
# statistics, so these follow retail's names; run `python -m bot.checkers.wowforever ... --stats`
# to see what the API really calls them, and override with these env values if they differ.
#   DEATHS_STAT       the total-deaths statistic (default "Total deaths")
#   DEATHS_BG_STATS   comma-separated names of the battleground death statistics to subtract.
#                     Empty = detect them (any statistic with "death" in its name that belongs to
#                     a battleground).
#   QUESTS_STAT       the completed-quests statistic (default "Quests completed")
#   HONORABLE_KILLS_STAT  the honorable-kills statistic (default "Total Honorable Kills")
BATTLEGROUND_WORDS = ("battleground", "alterac valley", "warsong gulch", "arathi basin")


@dataclass
class Deaths:
    total: Optional[int]
    battleground: int = 0
    # True whenever the total is known. Battle.net only lists a statistic once it is earned, so a
    # character with no battleground death statistic has had none and `total` is already outside them.
    bg_known: bool = False
    counted: list[str] = field(default_factory=list)   # names subtracted, for the probe

    @property
    def outside_battlegrounds(self) -> Optional[int]:
        return None if self.total is None else max(0, self.total - self.battleground)


def parse_deaths(data: Any) -> Deaths:
    """Total deaths, and how many of them happened in battlegrounds."""
    if not isinstance(data, dict):
        return Deaths(total=None)
    total_name = (os.environ.get("DEATHS_STAT") or "Total deaths").strip()
    total = find_statistic(data, total_name)
    configured = [n.strip().casefold() for n in (os.environ.get("DEATHS_BG_STATS") or "").split(",") if n.strip()]
    found: list[tuple[str, int]] = []
    for path, stat in _walk_statistics_with_path(data.get("categories")):
        name = _name(stat.get("name"))
        qty = _quantity(stat)
        if qty is None or name.casefold() == total_name.casefold():
            continue
        if configured:
            if name.casefold() in configured:
                found.append((name, qty))
        elif "death" in name.casefold() and any(
            w in (name + " " + " ".join(path)).casefold() for w in BATTLEGROUND_WORDS
        ):
            found.append((name, qty))
    if not configured:
        # An overall "deaths in battlegrounds" statistic, if there is one, already includes the
        # per-battleground ones, so counting both would subtract twice.
        overall = [f for f in found if "battleground" in f[0].casefold()]
        if overall:
            found = overall
    return Deaths(
        total=total, battleground=sum(q for _, q in found), bg_known=total is not None, counted=[n for n, _ in found]
    )


def parse_professions(data: Any) -> list[tuple[str, Optional[int], Optional[int]]]:
    """Primary professions as (name, skill, max skill). Forever has one tier per profession."""
    out: list[tuple[str, Optional[int], Optional[int]]] = []
    if not isinstance(data, dict):
        return out
    for prof in data.get("primaries") or []:
        if not isinstance(prof, dict):
            continue
        pname = _name(prof.get("profession"))
        if not pname:
            continue
        tiers = [t for t in prof.get("tiers") or [] if isinstance(t, dict)]
        skill = maxed = None
        if tiers:
            best = max(tiers, key=lambda t: t.get("skill_points") or 0)
            skill, maxed = best.get("skill_points"), best.get("max_skill_points")
        out.append((pname, skill if isinstance(skill, int) else None, maxed if isinstance(maxed, int) else None))
    return out


def armory_url(region: str, ruleset: str, name: str) -> str:
    """The character's page on armorywowforever.com, e.g. /c/forever/us/normal/Crysania-Storm."""
    ruleset = re.sub(r"[^a-z0-9]+", "-", (ruleset or "normal").casefold()).strip("-") or "normal"
    slug = re.sub(r"\s+", "-", name.strip())
    return f"https://armorywowforever.com/c/forever/{region}/{ruleset}/{slug}"


# Classic honor ranks. The API's `pvp_rank` is 0 for no rank, then 1 to 14. Only 0 has been seen
# live so far; the numbering above that is assumed to follow the classic ladder.
RANKS = {
    "alliance": ["Private", "Corporal", "Sergeant", "Master Sergeant", "Sergeant Major", "Knight",
                 "Knight-Lieutenant", "Knight-Captain", "Knight-Champion", "Lieutenant Commander",
                 "Commander", "Marshal", "Field Marshal", "Grand Marshal"],
    "horde": ["Scout", "Grunt", "Sergeant", "Senior Sergeant", "First Sergeant", "Stone Guard",
              "Blood Guard", "Legionnaire", "Centurion", "Champion", "Lieutenant General",
              "General", "Warlord", "High Warlord"],
}


def rank_title(rank: Optional[int], faction: str) -> str:
    if rank is None:
        return "unknown"
    if rank <= 0:
        return "Civilian"
    ladder = RANKS.get(faction.casefold())
    if ladder and rank <= len(ladder):
        return f"{ladder[rank - 1]} (rank {rank})"
    return f"Rank {rank}"


class BattleNet:
    """Minimal Battle.net client: gets an app token, then makes GET requests."""

    def __init__(self) -> None:
        self._token: Optional[str] = None
        self._expires = 0.0

    async def _get_token(self, session: aiohttp.ClientSession) -> str:
        if self._token and time.monotonic() < self._expires:
            return self._token
        client_id = os.environ.get("BATTLENET_CLIENT_ID", "").strip()
        secret = os.environ.get("BATTLENET_CLIENT_SECRET", "").strip()
        if not client_id or not secret:
            raise CheckError(
                "the WoW: Forever check needs BATTLENET_CLIENT_ID and BATTLENET_CLIENT_SECRET in .env"
            )
        basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
        async with session.post(
            TOKEN_URL, data={"grant_type": "client_credentials"}, headers={"Authorization": f"Basic {basic}"}
        ) as resp:
            if resp.status in (400, 401, 403):
                raise CheckError("Battle.net rejected the client ID or secret")
            if resp.status != 200:
                raise CheckError(f"Battle.net sign-in answered HTTP {resp.status}")
            data = await resp.json(content_type=None)
        self._token = data["access_token"]
        self._expires = time.monotonic() + max(60, int(data.get("expires_in", 3600)) - 300)
        return self._token

    async def get(self, region: str, path: str) -> tuple[int, Any]:
        """Returns (HTTP status, parsed JSON or None)."""
        url = f"https://{region}.api.blizzard.com{path}"
        params = {"namespace": f"profile-forever-{region}", "locale": LOCALES[region]}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                token = await self._get_token(session)
                async with session.get(url, params=params, headers={"Authorization": f"Bearer {token}"}) as resp:
                    if resp.status == 401:
                        self._token = None
                    try:
                        body = await resp.json(content_type=None)
                    except ValueError:
                        body = None
                    return resp.status, body
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise CheckError(f"could not reach Battle.net ({type(exc).__name__})")


class WowForeverChecker(Checker):
    key = "wowforever"
    needs_region = True
    tracks_departures = True
    link_help = "Give the guild's exact name and its region (us, eu, kr or tw)."
    not_found_hint = (
        "A character only shows up from level 10 and after logging out, so a new one can take a while."
    )

    def __init__(self, client: Optional[BattleNet] = None):
        self._client = client or BattleNet()

    def parse_link(self, ingame_id: str, server: Optional[int], region: Optional[str] = None) -> str:
        if region not in REGIONS:
            raise ValueError("WoW: Forever needs the region too. " + self.link_help)
        slug = guild_slug(ingame_id)
        if not slug or "/" in slug or ":" in slug:
            raise ValueError("That doesn't look like a guild name. " + self.link_help)
        return f"{region}:{slug}"

    def describe_link(self, link: str) -> str:
        match = _LINK.match(link or "")
        return f"{match[2]} ({match[1].upper()})" if match else link

    async def fetch(self, link: str) -> Roster:
        match = _LINK.match(link or "")
        if not match:
            raise CheckError("this guild's link is not in the form region:guild-name. Run /guild link again.")
        region, slug = match[1], match[2]
        status, data = await self._client.get(region, f"/data/wow/guild/{slug}/roster")
        if status == 404:
            raise LinkMismatch(
                f"Battle.net has no WoW: Forever guild called '{slug}' in {region.upper()}. "
                "Check the spelling and the region"
            )
        if status == 429:
            raise CheckError("Battle.net says too many requests were made; try again in a minute")
        if status in (401, 403):
            raise CheckError("Battle.net refused the request (check the client ID and secret)")
        if status != 200 or not isinstance(data, dict):
            raise CheckError(f"Battle.net answered HTTP {status}")

        members = data.get("members")
        if not isinstance(members, list):
            raise CheckError(
                "Battle.net's answer had no member list. Fields received: " + ", ".join(sorted(data)[:12])
            )
        guild = data.get("guild") if isinstance(data.get("guild"), dict) else {}
        label = _name(guild.get("name")) or slug
        ruleset = _name(guild.get("ruleset"))
        if ruleset:
            label += f" ({ruleset})"

        entries: list[RosterEntry] = []
        for m in members:
            if not isinstance(m, dict):
                continue
            ch = m.get("character") if isinstance(m.get("character"), dict) else m
            name = full_name(_name(ch.get("name")), _name(ch.get("surname")))
            if not name:
                continue
            rank = m.get("rank")
            parts = [
                "Guild Master" if rank == 0 else (f"rank {rank}" if isinstance(rank, int) else None),
                f"level {ch['level']}" if ch.get("level") else None,
            ]
            entries.append(
                RosterEntry(
                    name=name,
                    key=str(ch.get("slug") or "") or None,
                    detail=", ".join(p for p in parts if p),
                    level=ch["level"] if isinstance(ch.get("level"), int) else None,
                )
            )
        if members and not entries:
            first = members[0].get("character", members[0]) if isinstance(members[0], dict) else {}
            raise CheckError(
                "Battle.net's member list wasn't in the expected layout. Fields received: "
                + ", ".join(sorted(first)[:12])
            )
        return Roster(label=f"{label} [{region.upper()}]", server=None, entries=entries)

    async def find(self, roster: Roster, name: str, extra: dict) -> Optional[RosterEntry]:
        # The registered name is "First Surname"; it may also arrive split across name + surname.
        surname = str(extra.get("surname", "")).strip()
        wanted = normalize_name(name)
        if surname and not wanted.endswith(surname.casefold()):
            wanted = normalize_name(full_name(name, surname))
        as_slug = re.sub(r"\s+", "-", wanted)
        for entry in roster.entries:
            if normalize_name(entry.name) == wanted or (entry.key and entry.key.casefold() == as_slug):
                return entry
        return None

    async def character_card(self, link: str, entry: RosterEntry) -> CharacterCard:
        """Profile, professions and kill statistics for one roster member."""
        match = _LINK.match(link or "")
        if not match:
            raise CheckError("this guild's link is not in the form region:guild-name. Run /guild link again.")
        region = match[1]
        slug = entry.key or re.sub(r"\s+", "-", normalize_name(entry.name))
        base = f"/profile/wow/character/{slug}"
        got = await asyncio.gather(
            self._client.get(region, base),
            self._client.get(region, base + "/professions"),
            self._client.get(region, base + "/achievements/statistics"),
            self._client.get(region, base + "/character-media"),
            self._client.get(region, base + "/pvp-summary"),
            return_exceptions=True,
        )
        if isinstance(got[0], Exception):
            raise got[0]
        status, profile = got[0]
        if status == 404:
            raise CharacterUnavailable(
                "Battle.net has no profile for that character yet. Characters only show up from level 10 "
                "and after logging out once"
            )
        if status == 429:
            raise CheckError("Battle.net says too many requests were made; try again in a minute")
        if status in (401, 403):
            raise CheckError("Battle.net refused the request (check the client ID and secret)")
        if status != 200 or not isinstance(profile, dict):
            raise CheckError(f"Battle.net answered HTTP {status}")
        level = profile.get("level")
        if not isinstance(level, int):
            raise CheckError("Battle.net's character profile had no level. Fields received: " + ", ".join(sorted(profile)[:12]))
        if level < MIN_PROFILE_LEVEL:
            raise CharacterUnavailable(f"that character is level {level}; stats are only shown from level {MIN_PROFILE_LEVEL}")

        def body(i: int) -> Any:
            r = got[i]
            return r[1] if not isinstance(r, Exception) and r[0] == 200 else None

        stats = body(2)
        avatar = None
        media = body(3)
        if isinstance(media, dict):
            avatar = next((a.get("value") for a in media.get("assets") or [] if isinstance(a, dict) and a.get("key") == "avatar"), None)
        deaths = parse_deaths(stats)
        pvp = body(4)
        pvp_rank = pvp.get("pvp_rank") if isinstance(pvp, dict) else None
        return CharacterCard(
            name=full_name(_name(profile.get("name")), _name(profile.get("surname"))) or entry.name,
            level=level,
            race=_name(profile.get("race")) or "Unknown",
            faction=_name(profile.get("faction")) or "Unknown",
            class_name=_name(profile.get("character_class")) or "Unknown",
            professions=parse_professions(body(1)),
            honorable_kills=find_statistic(stats, "Total Honorable Kills"),
            total_kills=find_statistic(stats, "Total kills"),
            creature_kills=find_statistic(stats, "Creatures killed"),
            pvp_rank=pvp_rank if isinstance(pvp_rank, int) else None,
            deaths=deaths.outside_battlegrounds,
            deaths_bg_known=deaths.bg_known,
            quests=find_statistic(stats, os.environ.get("QUESTS_STAT") or "Quests completed"),
            slug=slug,
            ruleset=_name(profile.get("ruleset")) or "normal",
            avatar=avatar,
        )


    async def level_record(self, link: str, entry: RosterEntry) -> LevelRecord:
        """Race, class, faction, deaths and quests for a character that just reached level 60.
        Raises CheckError when Battle.net can't answer, so the caller can try again later."""
        match = _LINK.match(link or "")
        if not match:
            raise CheckError("this guild's link is not in the form region:guild-name. Run /guild link again.")
        region = match[1]
        slug = entry.key or re.sub(r"\s+", "-", normalize_name(entry.name))
        base = f"/profile/wow/character/{slug}"
        got = await asyncio.gather(
            self._client.get(region, base), self._client.get(region, base + "/achievements/statistics"),
            return_exceptions=True,
        )
        for r in got:
            if isinstance(r, Exception):
                raise r
        (status, profile), (stat_status, stats) = got
        if status == 404 or stat_status == 404:
            raise CharacterUnavailable("Battle.net has no profile for that character yet")
        if 429 in (status, stat_status):
            raise CheckError("Battle.net says too many requests were made; try again in a minute")
        if status != 200 or not isinstance(profile, dict):
            raise CheckError(f"Battle.net answered HTTP {status} for the character profile")
        if stat_status != 200 or not isinstance(stats, dict):
            raise CheckError(f"Battle.net answered HTTP {stat_status} for the character statistics")
        deaths = parse_deaths(stats)
        if deaths.outside_battlegrounds is None:
            names = ", ".join(sorted({_name(c.get("name")) for c in stats.get("categories") or [] if isinstance(c, dict)})[:8])
            raise CheckError(
                "Battle.net's statistics had no total-deaths entry (looked for "
                f"'{os.environ.get('DEATHS_STAT') or 'Total deaths'}'). Top categories: {names or 'none'}"
            )
        return LevelRecord(
            name=full_name(_name(profile.get("name")), _name(profile.get("surname"))) or entry.name,
            race=_name(profile.get("race")) or "Unknown",
            class_name=_name(profile.get("character_class")) or "Unknown",
            faction=_name(profile.get("faction")) or "Unknown",
            deaths=deaths.outside_battlegrounds,
            bg_known=deaths.bg_known,
            quests=find_statistic(stats, os.environ.get("QUESTS_STAT") or "Quests completed"),
            honorable_kills=find_statistic(stats, os.environ.get("HONORABLE_KILLS_STAT") or "Total Honorable Kills"),
        )


    async def professions(self, link: str, entry: RosterEntry) -> Optional[list[tuple[str, Optional[int], Optional[int]]]]:
        """Primary professions of one roster member for the rank ladder, or None if Battle.net can't say
        (no profile below level 10, or a failed request)."""
        match = _LINK.match(link or "")
        if not match:
            raise CheckError("this guild's link is not in the form region:guild-name. Run /guild link again.")
        slug = entry.key or re.sub(r"\s+", "-", normalize_name(entry.name))
        status, data = await self._client.get(match[1], f"/profile/wow/character/{slug}/professions")
        if status == 429:
            raise CheckError("Battle.net says too many requests were made; try again in a minute")
        if status != 200 or not isinstance(data, dict):
            return None
        return parse_professions(data)

    async def class_name(self, link: str, entry: RosterEntry) -> Optional[str]:
        """A roster member's class from its character profile, or None if Battle.net can't say."""
        match = _LINK.match(link or "")
        if not match:
            raise CheckError("this guild's link is not in the form region:guild-name. Run /guild link again.")
        slug = entry.key or re.sub(r"\s+", "-", normalize_name(entry.name))
        status, profile = await self._client.get(match[1], f"/profile/wow/character/{slug}")
        if status != 200 or not isinstance(profile, dict):
            return None
        return _name(profile.get("character_class")) or None

    async def event_stats(self, link: str, entry: RosterEntry) -> dict[str, int]:
        """Current totals of the statistics /event can track, for one roster member.

        Battle.net only lists a statistic once the character has earned it, so a missing one is 0.
        Raises CharacterUnavailable (404) or CheckError, so the caller can keep the last values."""
        match = _LINK.match(link or "")
        if not match:
            raise CheckError("this guild's link is not in the form region:guild-name. Run /guild link again.")
        slug = entry.key or re.sub(r"\s+", "-", normalize_name(entry.name))
        status, stats = await self._client.get(match[1], f"/profile/wow/character/{slug}/achievements/statistics")
        if status == 404:
            raise CharacterUnavailable("Battle.net has no profile for that character yet")
        if status == 429:
            raise CheckError("Battle.net says too many requests were made; try again in a minute")
        if status != 200 or not isinstance(stats, dict) or not isinstance(stats.get("categories"), list):
            raise CheckError(f"Battle.net answered HTTP {status} for the character statistics")
        return {key: find_statistic(stats, stat_name(key)) or 0 for key in EVENT_STAT_NAMES}

register(WowForeverChecker())


if __name__ == "__main__":  # pragma: no cover
    import asyncio
    import json
    import sys

    from . import check_player

    args = [a for a in sys.argv[1:] if a not in ("--raw", "--stats", "--dungeons")]
    if len(args) != 3:
        raise SystemExit(
            'usage: python -m bot.checkers.wowforever <region> "<guild name>" "<First Surname>" [--raw] [--stats] [--dungeons]'
        )

    async def main() -> None:
        checker = WowForeverChecker()
        try:
            link = checker.parse_link(args[1], None, args[0].lower())
        except ValueError as exc:
            raise SystemExit(str(exc))
        print("Link:", link)
        if "--dungeons" in sys.argv:
            # Shows what Battle.net exposes about dungeon and raid progress for one character, to
            # decide how a dungeon-run check could confirm a final-boss kill.
            region = link.split(":", 1)[0]
            slug = re.sub(r"\s+", "-", normalize_name(args[2]))
            base = f"/profile/wow/character/{slug}"
            try:
                status, data = await checker._client.get(region, base + "/achievements/statistics")
            except CheckError as exc:
                raise SystemExit(f"Request failed: {exc}")
            print("statistics: HTTP", status)
            if isinstance(data, dict):
                print("Statistic categories:")
                for cat in data.get("categories") or []:
                    if isinstance(cat, dict):
                        subs = [_name(s.get("name")) for s in cat.get("sub_categories") or [] if isinstance(s, dict)]
                        line = f"  {_name(cat.get('name'))} ({len(cat.get('statistics') or [])} stats)"
                        print(line + (": " + ", ".join(subs) if subs else ""))
                shown = 0
                for path, stat in _walk_statistics_with_path(data.get("categories")):
                    name = _name(stat.get("name"))
                    text = (name + " " + " ".join(path)).casefold()
                    if any(w in text for w in ("dungeon", "raid", "boss", "instance", " kills (")):
                        print(f"  {' > '.join(path)} | {name} = {stat.get('quantity')}")
                        shown += 1
                print(f"{shown} dungeon/raid statistics")
            else:
                print(str(data)[:600])
            # Retail also has per-character encounter endpoints; check whether Forever does.
            for extra in ("/encounters", "/encounters/dungeons", "/encounters/raids"):
                try:
                    st, body = await checker._client.get(region, base + extra)
                except CheckError as exc:
                    print(f"{extra}: request failed: {exc}")
                    continue
                print(f"{extra}: HTTP {st}")
                if st == 200 and body is not None:
                    print("  ", json.dumps(body, ensure_ascii=False)[:1500])
            return
        if "--stats" in sys.argv:
            # Lists every death and quest statistic Battle.net returns, and what the level-60
            # announcement would count, so the names can be checked against the real API.
            region = link.split(":", 1)[0]
            slug = re.sub(r"\s+", "-", normalize_name(args[2]))
            try:
                status, data = await checker._client.get(region, f"/profile/wow/character/{slug}/achievements/statistics")
            except CheckError as exc:
                raise SystemExit(f"Request failed: {exc}")
            print("HTTP", status)
            if not isinstance(data, dict):
                raise SystemExit(str(data)[:600])
            print("Top-level fields:", sorted(data))
            shown = 0
            for path, stat in _walk_statistics_with_path(data.get("categories")):
                name = _name(stat.get("name"))
                text = (name + " " + " ".join(path)).casefold()
                if "death" in text or "quest" in text or any(w in text for w in BATTLEGROUND_WORDS):
                    print(f"  {' > '.join(path)} | {name} = {stat.get('quantity')}")
                    shown += 1
            print(f"{shown} matching statistics")
            d = parse_deaths(data)
            print(f"Total deaths: {d.total}; battleground deaths subtracted: {d.battleground} from {d.counted or 'nothing found'}")
            print(f"Announcement would show deaths = {d.outside_battlegrounds}, quests = {find_statistic(data, os.environ.get('QUESTS_STAT') or 'Quests completed')}")
            return
        if "--raw" in sys.argv:
            region, slug = link.split(":", 1)
            try:
                status, data = await checker._client.get(region, f"/data/wow/guild/{slug}/roster")
            except CheckError as exc:
                raise SystemExit(f"Request failed: {exc}")
            print("HTTP", status)
            if isinstance(data, dict):
                print("Top-level fields:", sorted(data))
                if isinstance(data.get("guild"), dict):
                    print("guild:", json.dumps(data["guild"], ensure_ascii=False)[:600])
                if isinstance(data.get("members"), list) and data["members"]:
                    print("members:", len(data["members"]))
                    print("first member:", json.dumps(data["members"][0], ensure_ascii=False)[:900])
            else:
                print(str(data)[:600])
        print((await check_player(checker, link, args[2], {}))["text"])

    asyncio.run(main())
