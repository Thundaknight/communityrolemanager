"""EVE Online check, using CCP's public API (ESI). No account, key or login is needed.

How it differs from the other games: EVE does not publish a corporation's member list (that
needs a director's login), so there is no roster to download. Instead each player is looked
up directly:
    character name --/universe/ids--> character ID --/characters/affiliation--> corp + alliance
and compared with the corporation or alliance the guild is linked to.

A guild is linked as "corp:<id>" or "alliance:<id>". Admins give the exact name and the bot
finds the ID. Names must match exactly; tickers are not names.

CCP asks every app to identify itself. Set EVE_CONTACT in .env to an email address or Discord
name so CCP can reach you if the bot misbehaves.

NOTE: written from ESI's long-standing public routes without a live test (the build workspace
can't reach ESI). Run the command below with --raw on first use to confirm the answers look
as expected.

    python -m bot.checkers.eve "Corporation or Alliance Name" "Character Name" [--raw]
"""
from __future__ import annotations

import os
import time
from typing import Any, Optional

import aiohttp

from . import CheckError, Checker, LinkMismatch, Roster, RosterEntry, normalize_name, register

BASE_URL = "https://esi.evetech.net"
AFFILIATION_TTL = 600  # seconds; ESI itself may serve affiliation data up to an hour old


def _user_agent() -> str:
    contact = os.environ.get("EVE_CONTACT", "").strip()
    return f"ArcticAcademyRoleBot/1.0 ({contact or 'Discord roster check'})"


class Esi:
    """Minimal ESI client. ESI has served routes both as /latest/<route>/ and as plain
    /<route>; the first call works out which this server answers and the rest follow."""

    STYLES = ("{path}", "/latest{path}/")

    def __init__(self) -> None:
        self._style: Optional[int] = None

    async def request(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        styles = [self._style] if self._style is not None else list(range(len(self.STYLES)))
        last: tuple[int, Any] = (0, None)
        try:
            timeout = aiohttp.ClientTimeout(total=30)
            headers = {"User-Agent": _user_agent(), "Accept": "application/json"}
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                for style in styles:
                    url = BASE_URL + self.STYLES[style].format(path=path)
                    async with session.request(method, url, json=body) as resp:
                        try:
                            data = await resp.json(content_type=None)
                        except ValueError:
                            data = None
                        last = (resp.status, data)
                        # Only the name lookup is used to detect the route style: it never
                        # legitimately answers 404, unlike a character or corporation lookup.
                        if resp.status == 404 and self._style is None and path == "/universe/ids":
                            continue
                        if self._style is None and resp.status < 400:
                            self._style = style
                        return last
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise CheckError(f"could not reach EVE's API ({type(exc).__name__})")
        return last


def _ok(status: int, what: str) -> None:
    if status in (420, 429):
        raise CheckError("EVE's API says too many requests were made; try again in a few minutes")
    if status >= 500 or status == 0:
        raise CheckError(f"EVE's API answered HTTP {status} for {what}")


class EveChecker(Checker):
    key = "eve"
    link_help = (
        "Give the corporation's or alliance's exact name (not its ticker). "
        "Start with `alliance:` or `corp:` to say which, if both share a name."
    )

    def __init__(self, esi: Optional[Esi] = None):
        self._esi = esi or Esi()
        self._char_ids: dict[str, int] = {}       # normalized name -> character ID (0 = no such character)
        self._char_names: dict[int, str] = {}     # character ID -> name as EVE spells it
        self._affiliation: dict[int, tuple[float, int, Optional[int]]] = {}
        self._orgs: dict[str, dict] = {}          # "corp:<id>" / "alliance:<id>" -> public info
        self._miss: dict[str, str] = {}

    # ---- linking --------------------------------------------------------
    def parse_link(self, ingame_id: str, server: Optional[int], region: Optional[str] = None) -> str:
        text = (ingame_id or "").strip()
        kind = "any"
        for prefix, value in (("alliance:", "alliance"), ("corp:", "corp"), ("corporation:", "corp")):
            if text.lower().startswith(prefix):
                kind, text = value, text[len(prefix):].strip()
        if not text:
            raise ValueError("That doesn't look like a corporation or alliance name. " + self.link_help)
        if kind != "any" and text.isdigit():
            return f"{kind}:{text}"
        return f"name:{kind}:{text}"

    async def resolve_link(self, link: str) -> str:
        if not link.startswith("name:"):
            return link
        _, kind, name = link.split(":", 2)
        found = await self._lookup_names([name])
        corps = [o for o in found.get("corporations") or [] if isinstance(o, dict) and o.get("id")]
        alliances = [o for o in found.get("alliances") or [] if isinstance(o, dict) and o.get("id")]
        if kind in ("any", "corp") and corps:
            return f"corp:{corps[0]['id']}"
        if kind in ("any", "alliance") and alliances:
            return f"alliance:{alliances[0]['id']}"
        what = {"any": "corporation or alliance", "corp": "corporation", "alliance": "alliance"}[kind]
        raise LinkMismatch(
            f"EVE has no {what} called exactly '{name}'. The full name must match; a ticker won't work"
        )

    def describe_link(self, link: str) -> str:
        info = self._orgs.get(link)
        if info:
            return self._label(info)
        return link.replace("corp:", "corporation ").replace("alliance:", "alliance ")

    # ---- ESI calls ------------------------------------------------------
    async def _lookup_names(self, names: list[str]) -> dict:
        status, data = await self._esi.request("POST", "/universe/ids", names)
        _ok(status, "a name lookup")
        if status != 200 or not isinstance(data, dict):
            raise CheckError(f"EVE's API answered HTTP {status} for a name lookup")
        return data

    async def _org(self, link: str) -> dict:
        if link in self._orgs:
            return self._orgs[link]
        kind, org_id = link.split(":", 1)
        path = f"/corporations/{org_id}" if kind == "corp" else f"/alliances/{org_id}"
        status, data = await self._esi.request("GET", path)
        _ok(status, "a corporation lookup")
        if status == 404:
            raise LinkMismatch(f"EVE has no {'corporation' if kind == 'corp' else 'alliance'} with ID {org_id}")
        if status != 200 or not isinstance(data, dict) or not data.get("name"):
            got = ", ".join(sorted(data)[:10]) if isinstance(data, dict) else "nothing readable"
            raise CheckError(f"EVE's API answered HTTP {status} for a corporation lookup. Fields received: {got}")
        self._orgs[link] = data
        return data

    @staticmethod
    def _label(info: dict) -> str:
        return f"{info.get('name', '?')} [{info['ticker']}]" if info.get("ticker") else str(info.get("name", "?"))

    async def fetch(self, link: str) -> Roster:
        link = await self.resolve_link(link)
        if not link.startswith(("corp:", "alliance:")):
            raise CheckError("this guild's link is not a corporation or alliance. Run /guild link again.")
        info = await self._org(link)
        count = info.get("member_count") if isinstance(info.get("member_count"), int) else None
        return Roster(label=self._label(info), server=None, entries=[], complete=False, member_count=count, ref=link)

    async def prepare(self, roster: Roster, names: list[str]) -> None:
        """Resolve many characters with two requests instead of two per player."""
        unknown = sorted({n.strip() for n in names if n.strip() and normalize_name(n) not in self._char_ids})
        for start in range(0, len(unknown), 500):
            chunk = unknown[start:start + 500]
            found = await self._lookup_names(chunk)
            for c in found.get("characters") or []:
                if isinstance(c, dict) and c.get("id") and c.get("name"):
                    self._char_ids[normalize_name(str(c["name"]))] = int(c["id"])
                    self._char_names[int(c["id"])] = str(c["name"])
            for name in chunk:
                self._char_ids.setdefault(normalize_name(name), 0)  # asked and not found

        now = time.monotonic()
        stale = sorted(
            {
                cid
                for cid in (self._char_ids.get(normalize_name(n), 0) for n in names)
                if cid and (cid not in self._affiliation or now - self._affiliation[cid][0] > AFFILIATION_TTL)
            }
        )
        for start in range(0, len(stale), 1000):
            status, data = await self._esi.request("POST", "/characters/affiliation", stale[start:start + 1000])
            _ok(status, "a membership lookup")
            if status != 200 or not isinstance(data, list):
                raise CheckError(f"EVE's API answered HTTP {status} for a membership lookup")
            for row in data:
                if isinstance(row, dict) and row.get("character_id") and row.get("corporation_id"):
                    self._affiliation[int(row["character_id"])] = (
                        now, int(row["corporation_id"]), int(row["alliance_id"]) if row.get("alliance_id") else None
                    )

    async def find(self, roster: Roster, name: str, extra: dict) -> Optional[RosterEntry]:
        key = normalize_name(name)
        self._miss.pop(key, None)
        await self.prepare(roster, [name])
        char_id = self._char_ids.get(key, 0)
        if not char_id:
            self._miss[key] = "No EVE character has exactly that name."
            return None
        affiliation = self._affiliation.get(char_id)
        if affiliation is None:
            self._miss[key] = "EVE returned no corporation for that character."
            return None
        _, corp_id, alliance_id = affiliation
        kind, org_id = roster.ref.split(":", 1)
        belongs = str(corp_id) == org_id if kind == "corp" else str(alliance_id) == org_id
        try:
            corp_label = self._label(await self._org(f"corp:{corp_id}"))
        except CheckError:
            corp_label = f"corporation {corp_id}"
        if not belongs:
            self._miss[key] = f"That character is in {corp_label}."
            return None
        detail = f"character {self._char_names.get(char_id, name)}"
        if kind == "alliance":
            detail += f", in {corp_label}"
        return RosterEntry(name=self._char_names.get(char_id, name), key=str(char_id), detail=detail)

    def miss_reason(self, name: str, extra: dict) -> str:
        return self._miss.get(normalize_name(name), "")


register(EveChecker())


if __name__ == "__main__":  # pragma: no cover
    import asyncio
    import json
    import sys

    from . import check_player

    args = [a for a in sys.argv[1:] if a != "--raw"]
    if len(args) != 2:
        raise SystemExit('usage: python -m bot.checkers.eve "<corp or alliance name>" "<character name>" [--raw]')

    async def main() -> None:
        checker = EveChecker()
        try:
            if "--raw" in sys.argv:
                status, data = await checker._esi.request("POST", "/universe/ids", [args[0], args[1]])
                print("Name lookup: HTTP", status, json.dumps(data, ensure_ascii=False)[:600])
            link = await checker.resolve_link(checker.parse_link(args[0], None))
            print("Link:", link)
            if "--raw" in sys.argv:
                print("Organisation:", json.dumps(await checker._org(link), ensure_ascii=False)[:500])
        except (ValueError, CheckError) as exc:
            raise SystemExit(f"Could not use that corporation or alliance: {exc}")
        print((await check_player(checker, link, args[1], {}))["text"])
        if "--raw" in sys.argv:
            print("Affiliation cache:", {k: v[1:] for k, v in checker._affiliation.items()})

    asyncio.run(main())
