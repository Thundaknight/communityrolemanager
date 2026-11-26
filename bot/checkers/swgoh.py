"""Star Wars: Galaxy of Heroes check, using a self-hosted swgoh-comlink container.

Comlink (https://github.com/swgoh-utils/swgoh-comlink) exposes the game's read-only data over
HTTP with no game login. With ENABLE_COMLINK=true the bot runs Comlink inside its own container (see comlink_proc.py);
to use a separate Comlink instead, set COMLINK_URL to its address.

In SWGOH, names are not unique, so players are matched on their ally code:
    ally code --/player--> player ID --> is that ID in the guild's member list (/guild)?
A player registered without an ally code falls back to a name match.

A guild is linked by its guild ID. For convenience an admin may give any member's ally code
instead, and the bot looks the guild ID up once.

Try it from the command line:
    python -m bot.checkers.swgoh <guild id or a member's ally code> <ally code to look up>
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any, Awaitable, Callable, Optional

import aiohttp

from . import CheckError, Checker, LinkMismatch, Roster, RosterEntry, register

log = logging.getLogger("rolebot.swgoh")

_GUILD_ID = r"[A-Za-z0-9_-]{20,24}"
# Rank within the guild. These meanings are not in Comlink's docs; unknown values show no rank.
_RANKS = {2: "Member", 3: "Officer", 4: "Leader"}


def clean_ally_code(text: str) -> Optional[str]:
    digits = re.sub(r"[\s-]", "", text or "")
    return digits if digits.isdigit() and len(digits) == 9 else None


def _gp(value: Any) -> Optional[str]:
    try:
        return f"{int(value) / 1_000_000:.2f}M GP"
    except (TypeError, ValueError):
        return None


async def comlink_post(path: str, payload: dict) -> Optional[dict]:
    """POST to Comlink. Returns None when Comlink answers 400.

    Comlink 4.5 answers HTTP 400 with a generic message both when the ally code or guild ID
    doesn't exist and when the game's servers don't answer it, so None means "couldn't get
    it", and callers word their messages accordingly."""
    base = os.environ.get("COMLINK_URL", "").strip().rstrip("/")
    if not base and os.environ.get("ENABLE_COMLINK", "").strip().lower() in ("1", "true", "yes", "on"):
        # The bot's built-in Comlink; this also lets the command-line test find it.
        base = f"http://127.0.0.1:{os.environ.get('COMLINK_PORT', '3000')}"
    if not base:
        raise CheckError("the SWGOH check is switched off. Set ENABLE_COMLINK=true in .env and restart the bot")
    timeout = aiohttp.ClientTimeout(total=30)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(f"{base}{path}", json={"payload": payload, "enums": False}) as resp:
                if resp.status in (401, 403):
                    raise CheckError("Comlink refused the request (are its HMAC keys switched on?)")
                if 400 <= resp.status < 500:
                    # Comlink's error text says whether the game didn't answer or the request was bad.
                    body = (await resp.text())[:300]
                    log.warning("Comlink answered HTTP %s to %s: %s", resp.status, path, body)
                    return None
                if resp.status != 200:
                    raise CheckError(f"Comlink answered HTTP {resp.status}")
                data = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise CheckError(f"could not reach Comlink ({type(exc).__name__})")
    except ValueError:
        raise CheckError("Comlink sent something that wasn't JSON")
    return data if isinstance(data, dict) else None


class SwgohChecker(Checker):
    key = "swgoh"
    tracks_departures = True
    link_help = "Give the guild's ID (the code in its swgoh.gg address) or the 9-digit ally code of anyone in the guild."

    def __init__(
        self,
        post: Optional[Callable[[str, dict], Awaitable[Optional[dict]]]] = None,
        retry_delay: float = 10.0,
    ):
        self._post = post or comlink_post
        self._retry_delay = retry_delay  # wait before the one retry of a failed /guild lookup
        self._player_ids: dict[str, str] = {}  # ally code -> player ID; neither ever changes

    # ---- linking --------------------------------------------------------
    def parse_link(self, ingame_id: str, server: Optional[int], region: Optional[str] = None) -> str:
        text = (ingame_id or "").strip()
        ally = clean_ally_code(text)
        if ally:
            return f"ally:{ally}"
        match = re.search(rf"swgoh\.gg/g/({_GUILD_ID})", text) or re.fullmatch(f"({_GUILD_ID})", text)
        if not match:
            raise ValueError("That isn't a guild ID or an ally code. " + self.link_help)
        return match[1]

    async def resolve_link(self, link: str) -> str:
        if not link.startswith("ally:"):
            return link
        player = await self._player(link[5:])
        if player is None:
            raise LinkMismatch(
                "Comlink couldn't find a player with that ally code. Check the code; if it's right, "
                "the game's servers may not be answering, so try again shortly"
            )
        if not player.get("guildId"):
            raise LinkMismatch(f"{player.get('name', 'that player')} is not in a guild")
        return str(player["guildId"])

    def describe_link(self, link: str) -> str:
        if link.startswith("ally:"):
            return f"the guild of ally code {link[5:]}"
        return f"guild ID `{link}`"

    # ---- lookups --------------------------------------------------------
    async def _player(self, ally_code: str) -> Optional[dict]:
        player = await self._post("/player", {"allyCode": ally_code})
        if player and player.get("playerId"):
            self._player_ids[ally_code] = str(player["playerId"])
        return player

    async def fetch(self, link: str) -> Roster:
        link = await self.resolve_link(link)
        payload = {"guildId": link, "includeRecentGuildActivityInfo": True}
        data = await self._post("/guild", payload)
        if data is None:
            # Usually the game's servers not answering for a moment; one retry saves a skipped daily check.
            await asyncio.sleep(self._retry_delay)
            data = await self._post("/guild", payload)
        if data is None:
            raise CheckError("Comlink couldn't load that guild (wrong guild ID, or the game's servers didn't answer)")
        guild = data.get("guild", data)  # some versions wrap the record in "guild"
        profile = guild.get("profile") or {}
        if profile.get("id") and profile["id"] != link:
            raise LinkMismatch("Comlink returned a different guild than the one linked")
        entries = []
        for m in guild.get("member") or []:
            name = str(m.get("playerName") or "")
            parts = [f"in-game name {name}", _RANKS.get(m.get("memberLevel")), _gp(m.get("galacticPower"))]
            entries.append(
                RosterEntry(
                    name=name,
                    key=str(m.get("playerId") or "") or None,
                    detail=", ".join(p for p in parts if p),
                    level=m["playerLevel"] if isinstance(m.get("playerLevel"), int) else None,
                )
            )
        return Roster(label=str(profile.get("name") or "SWGOH guild"), server=None, entries=entries)

    async def find(self, roster: Roster, name: str, extra: dict) -> Optional[RosterEntry]:
        ally = clean_ally_code(str(extra.get("ally_code", "")))
        if ally is None:
            return await super().find(roster, name, extra)  # no ally code on record: match by name
        player_id = self._player_ids.get(ally)
        if player_id is None:
            player = await self._player(ally)
            if player is None or not player.get("playerId"):
                return None  # no such ally code
            player_id = str(player["playerId"])
        for entry in roster.entries:
            if entry.key == player_id:
                return entry
        return None


register(SwgohChecker())


if __name__ == "__main__":  # pragma: no cover
    import asyncio
    import sys

    from . import check_player

    if len(sys.argv) != 3:
        raise SystemExit("usage: python -m bot.checkers.swgoh <guild id or a member's ally code> <ally code to look up>")

    async def main() -> None:
        checker = SwgohChecker()
        try:
            link = await checker.resolve_link(checker.parse_link(sys.argv[1], None))
        except (ValueError, CheckError) as exc:
            raise SystemExit(f"Could not use that guild: {exc}")
        print("Guild ID:", link)
        print((await check_player(checker, link, "", {"ally_code": sys.argv[2]}))["text"])

    asyncio.run(main())
