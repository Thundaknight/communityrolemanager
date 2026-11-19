"""Star Trek Fleet Command check, using stfc.pro.

stfc.pro has no documented API. Its JSON endpoints now need a site-issued token, but each
alliance page (https://stfc.pro/alliances/<id>) carries the alliance record and its full member
list inside the page source, so one plain page request is enough.

The alliance record includes its server number. A guild is linked as "<server>:<alliance id>",
and every check refuses to continue if stfc.pro reports a different server for that alliance,
so a mistyped ID can never match players from the wrong server.

If stfc.pro blocks plain requests from your network, set BROWSERLESS_URL (and BROWSERLESS_TOKEN
if your instance needs one) and the same page is fetched through your Browserless container.

Try it from the command line:
    python -m bot.checkers.stfc 717 2549187814 "[SNOW]StarlordThunder"
"""
from __future__ import annotations

import json
import os
import re
from typing import Awaitable, Callable, Optional

import aiohttp

from . import CheckError, Checker, LinkMismatch, Roster, RosterEntry, register

ALLIANCE_URL = "https://stfc.pro/alliances/{alliance_id}"
USER_AGENT = os.environ.get(
    "STFC_USER_AGENT", "ArcticAcademyRoleBot/1.0 (Discord roster check; one request per alliance)"
)
_PUSH = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)')
_LINK = re.compile(r"^(\d{1,5}):(\d{3,})$")


def split_link(link: str) -> tuple[int, int]:
    match = _LINK.match(link or "")
    if not match:
        raise CheckError("this guild's link is not in the form server:allianceId. Run /guild link again.")
    return int(match[1]), int(match[2])


def parse_alliance_page(html: str) -> tuple[dict, list[dict]]:
    """Pull the alliance record and member list out of an stfc.pro alliance page."""
    try:
        payload = "".join(json.loads(f'"{chunk}"') for chunk in _PUSH.findall(html))
    except ValueError:
        raise CheckError("stfc.pro's page could not be read (its format may have changed)")
    decoder = json.JSONDecoder()
    pos = 0
    while True:
        start = payload.find('"alliance":{', pos)
        if start < 0:
            raise CheckError(
                "stfc.pro's page had no alliance data (wrong alliance ID, a blocked request, or a site change)"
            )
        try:
            alliance, end = decoder.raw_decode(payload, start + len('"alliance":'))
            if payload.startswith(',"players":[', end):
                players, _ = decoder.raw_decode(payload, end + len(',"players":'))
                return alliance, players
        except ValueError:
            pass
        pos = start + 1


async def fetch_direct(url: str) -> str:
    timeout = aiohttp.ClientTimeout(total=20)
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html"}
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise CheckError(f"stfc.pro answered HTTP {resp.status}")
                return await resp.text()
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise CheckError(f"could not reach stfc.pro ({type(exc).__name__})")


async def fetch_browserless(url: str) -> str:
    base = os.environ.get("BROWSERLESS_URL", "").strip().rstrip("/")
    if not base:
        raise CheckError("no Browserless fallback is configured")
    params = {}
    if os.environ.get("BROWSERLESS_TOKEN"):
        params["token"] = os.environ["BROWSERLESS_TOKEN"]
    timeout = aiohttp.ClientTimeout(total=45)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(f"{base}/content", params=params, json={"url": url}) as resp:
                if resp.status != 200:
                    raise CheckError(f"Browserless answered HTTP {resp.status}")
                return await resp.text()
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise CheckError(f"could not reach Browserless ({type(exc).__name__})")


class StfcChecker(Checker):
    key = "stfc"
    needs_server = True
    tracks_departures = True
    link_help = (
        "Give the alliance's stfc.pro ID or page address (for example "
        "`https://stfc.pro/alliances/2549187814`) and its server number."
    )

    def __init__(self, sources: Optional[list[Callable[[str], Awaitable[str]]]] = None):
        self._sources = sources

    def parse_link(self, ingame_id: str, server: Optional[int], region: Optional[str] = None) -> str:
        if server is None:
            raise ValueError("STFC needs the server number too, so the wrong server can't be matched.")
        if not 1 <= server <= 99999:
            raise ValueError("That server number doesn't look right.")
        text = (ingame_id or "").strip()
        match = re.search(r"/alliances/(\d+)", text) or re.fullmatch(r"(\d{3,})", text)
        if not match:
            raise ValueError("I couldn't find an alliance ID in that. " + self.link_help)
        return f"{server}:{match[1]}"

    def describe_link(self, link: str) -> str:
        try:
            server, alliance_id = split_link(link)
        except CheckError:
            return link
        return f"server {server}, alliance {alliance_id}"

    async def fetch(self, link: str) -> Roster:
        server, alliance_id = split_link(link)
        url = ALLIANCE_URL.format(alliance_id=alliance_id)
        sources = self._sources
        if sources is None:
            sources = [fetch_direct] + ([fetch_browserless] if os.environ.get("BROWSERLESS_URL") else [])
        problems: list[str] = []
        for source in sources:
            try:
                alliance, players = parse_alliance_page(await source(url))
                break
            except CheckError as exc:
                problems.append(str(exc))
        else:
            raise CheckError("; ".join(dict.fromkeys(problems)))

        label = f"[{alliance.get('tag', '?')}] {alliance.get('name', '?')}"
        if alliance.get("id") != alliance_id:
            raise LinkMismatch(f"stfc.pro returned a different alliance ({label}) than the one linked")
        if alliance.get("server") != server:
            raise LinkMismatch(
                f"{label} is on server {alliance.get('server')} according to stfc.pro, but this guild is "
                f"linked to server {server}. Fix it with /guild link"
            )
        entries = [
            RosterEntry(
                name=str(p.get("owner", "")),
                detail=", ".join(
                    part for part in (p.get("rankdesc"), f"level {p['level']}" if p.get("level") else None) if part
                ),
                server=p.get("server"),
                level=p["level"] if isinstance(p.get("level"), int) else None,
            )
            for p in players
            if p.get("owner")
        ]
        return Roster(label=label, server=server, entries=entries)


register(StfcChecker())


if __name__ == "__main__":  # pragma: no cover
    import asyncio
    import sys

    from . import check_player

    if len(sys.argv) != 4:
        raise SystemExit('usage: python -m bot.checkers.stfc <server> <alliance id> "<player name>"')
    checker = StfcChecker()
    link = checker.parse_link(sys.argv[2], int(sys.argv[1]))
    print(asyncio.run(check_player(checker, link, sys.argv[3], {}))["text"])
