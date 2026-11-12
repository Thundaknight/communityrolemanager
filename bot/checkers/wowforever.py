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
import time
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


register(WowForeverChecker())


if __name__ == "__main__":  # pragma: no cover
    import asyncio
    import json
    import sys

    from . import check_player

    args = [a for a in sys.argv[1:] if a != "--raw"]
    if len(args) != 3:
        raise SystemExit('usage: python -m bot.checkers.wowforever <region> "<guild name>" "<First Surname>" [--raw]')

    async def main() -> None:
        checker = WowForeverChecker()
        try:
            link = checker.parse_link(args[1], None, args[0].lower())
        except ValueError as exc:
            raise SystemExit(str(exc))
        print("Link:", link)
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
