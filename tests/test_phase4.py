"""Phase 4 tests: the stfc.pro checker, server-verified linking, the check on applications,
and the daily roster check.

The page fixture copies the structure seen on the live site on 2026-11-11: the alliance record
and its full member list sit inside escaped `self.__next_f.push([1,"..."])` script chunks.
"""
import json
from types import SimpleNamespace

import pytest

from bot import checkers
from bot.checkers import CheckError, LinkMismatch, check_player, get_roster, normalize_name
from bot.checkers.stfc import StfcChecker, parse_alliance_page
from bot.cogs.applications import ApproveButton
from bot.cogs.guilds import Guilds
from bot.cogs.players import Players
from bot.cogs.rostercheck import RosterCheck, compare, format_report
from bot.common import BotError

from .test_phase1 import SERVER, Env, FakeMember, run, said
from .test_phase2 import APPS, OFFICERS, apply, setup_guild

ALLIANCE_ID = 2549187814
LINK = f"717:{ALLIANCE_ID}"


def player(owner, rank="Agent", level=40, server=717):
    return {
        "playerid": abs(hash(owner)) % 10**9, "owner": owner, "suffix": None, "level": level,
        "rankdesc": rank, "allianceid": ALLIANCE_ID, "tag": "SNOW", "name": "The Arctic Academy",
        "server": server, "region": "US", "power": 1452476032,
    }


PLAYERS = [
    player("StarlordThunder", "Admiral", 65),
    player("LBoogie0823", "Commodore", 46),
    player("ŘICKJÆMES", "Premier", 56),
    player("Wanderer", "Agent", 30, server=9),  # some members are listed under another home server
]


def make_page(players=PLAYERS, server=717, alliance_id=ALLIANCE_ID, split=True):
    alliance = {
        "id": alliance_id, "tag": "SNOW", "announcement": None, "name": "The Arctic Academy",
        "slogan": "⚔ PvP Hunters\r\n\"No egos\"", "server": server, "region": "US", "players": len(players),
        "profile_tags": ["English"],
    }
    payload = (
        '1:"$Sreact.fragment"\n5c:["$","$L5b",null,{"events":"$3b:props:events","isCreatorOrAdmin":false}]\n'
        '4f:["$","$L70",null,' + json.dumps({"alliance": alliance, "players": players}, ensure_ascii=False,
                                           separators=(",", ":")) + "]\n38:o1\n"
    )
    cut = len(payload) // 2 if split else len(payload)
    chunks = [c for c in (payload[:cut], payload[cut:]) if c]
    scripts = "<script>self.__next_f.push([0])</script>" + "".join(
        f"<script>self.__next_f.push([1,{json.dumps(c, ensure_ascii=False)}])</script>" for c in chunks
    )
    return f"<!DOCTYPE html><html><body><main>Loading alliance details</main>{scripts}</body></html>"


class Site:
    """Stands in for stfc.pro; counts requests."""

    def __init__(self, html=None, error=None):
        self.html, self.error, self.calls = html if html is not None else make_page(), error, []

    async def __call__(self, url):
        self.calls.append(url)
        if self.error:
            raise CheckError(self.error)
        return self.html


@pytest.fixture(autouse=True)
def stfc(monkeypatch):
    """Point the registered STFC checker at a fake site for every test."""
    site = Site()
    checkers.clear_cache()
    monkeypatch.setattr(checkers.CHECKERS["stfc"], "_sources", [site])
    yield site
    checkers.clear_cache()


# ---- the checker itself -------------------------------------------------------
def test_parse_page_and_name_matching(stfc):
    alliance, players = parse_alliance_page(make_page())
    assert (alliance["tag"], alliance["server"], len(players)) == ("SNOW", 717, 4)
    assert parse_alliance_page(make_page(split=False))[1] == players
    assert normalize_name(" [SNOW]StarlordThunder ") == normalize_name("starlordthunder") == "starlordthunder"
    assert normalize_name("[SNOW] ŘICKJÆMES") == normalize_name("řickjæmes")

    async def go():
        checker = checkers.get_checker("stfc")
        found = await check_player(checker, LINK, "[SNOW]StarlordThunder", {})
        assert found == {
            "status": "found",
            "text": "Found in [SNOW] The Arctic Academy (server 717): Admiral, level 65.",
            "level": 65,
        }
        assert stfc.calls == [f"https://stfc.pro/alliances/{ALLIANCE_ID}"]
        assert (await check_player(checker, LINK, "starlordTHUNDER", {}))["status"] == "found"
        missing = await check_player(checker, LINK, "Khan", {})
        assert missing["status"] == "not_found" and "4 members checked" in missing["text"]
        away = await check_player(checker, LINK, "Wanderer", {})
        assert away["status"] == "found" and "home server 9" in away["text"]
        assert len(stfc.calls) == 1  # one page request served all four lookups

    run(go())


def test_wrong_server_is_never_matched(stfc):
    async def go():
        checker = checkers.get_checker("stfc")
        # Same alliance ID, but the guild was linked with the wrong server number.
        with pytest.raises(LinkMismatch, match="is on server 717"):
            await get_roster(checker, f"718:{ALLIANCE_ID}")
        result = await check_player(checker, f"718:{ALLIANCE_ID}", "StarlordThunder", {})
        assert result["status"] == "error" and "linked to server 718" in result["text"]
        # stfc.pro hands back some other alliance.
        stfc.html = make_page(alliance_id=111)
        with pytest.raises(LinkMismatch, match="different alliance"):
            await get_roster(checker, LINK, max_age=0)

    run(go())


def test_link_parsing():
    checker = StfcChecker()
    assert checker.parse_link("2549187814", 717) == LINK
    assert checker.parse_link(" https://stfc.pro/alliances/2549187814?tab=x ", 717) == LINK
    assert checker.describe_link(LINK) == "server 717, alliance 2549187814"
    with pytest.raises(ValueError, match="server number"):
        checker.parse_link("2549187814", None)
    with pytest.raises(ValueError, match="alliance ID"):
        checker.parse_link("SNOW", 717)


def test_blocked_page_and_fallback():
    async def go():
        blocked = Site(html="<html>Just a moment...</html>")
        down = Site(error="could not reach stfc.pro (TimeoutError)")
        good = Site()
        with pytest.raises(CheckError, match="no alliance data"):
            await StfcChecker(sources=[blocked]).fetch(LINK)
        # The second source (Browserless) is used when the plain request fails or is blocked.
        for first in (blocked, down):
            roster = await StfcChecker(sources=[first, good]).fetch(LINK)
            assert len(roster.entries) == 4
        with pytest.raises(CheckError, match="TimeoutError"):
            await StfcChecker(sources=[down]).fetch(LINK)
        result = await check_player(StfcChecker(sources=[down]), LINK, "x", {})
        assert result["status"] == "error" and result["text"].startswith("Check failed")

    run(go())


# ---- /guild link ----------------------------------------------------------------
def test_guild_link_verifies_server(stfc):
    async def go():
        env = await Env().start()
        await setup_guild(env)
        guilds = Guilds(env.bot)

        i = env.interaction(env.admin)
        with pytest.raises(BotError, match="server number"):
            await guilds.link.callback(guilds, i, "SNOW", str(ALLIANCE_ID), None)

        i = env.interaction(env.admin)
        with pytest.raises(BotError, match="Not linked.*is on server 717"):
            await guilds.link.callback(guilds, i, "SNOW", str(ALLIANCE_ID), 9)
        assert (await env.db.get_guild(SERVER, "SNOW"))["ingame_link"] is None

        i = env.interaction(env.admin)
        await guilds.link.callback(guilds, i, "SNOW", f"https://stfc.pro/alliances/{ALLIANCE_ID}", 717)
        assert "**[SNOW] The Arctic Academy** on server 717, 4 members" in i.followup.send.call_args.args[0]
        assert (await env.db.get_guild(SERVER, "SNOW"))["ingame_link"] == LINK

        # stfc.pro unreachable: the link is kept, with a warning.
        stfc.error = "could not reach stfc.pro (TimeoutError)"
        i = env.interaction(env.admin)
        await guilds.link.callback(guilds, i, "SNOW", str(ALLIANCE_ID), 717)
        assert "couldn't confirm" in i.followup.send.call_args.args[0]
        assert (await env.db.get_guild(SERVER, "SNOW"))["ingame_link"] == LINK

        i = env.interaction(env.admin)
        await guilds.link.callback(guilds, i, "SNOW", None, None)
        assert (await env.db.get_guild(SERVER, "SNOW"))["ingame_link"] is None

    run(go())


# ---- on applications ------------------------------------------------------------
def test_application_shows_result_but_never_auto_approves(stfc):
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        await env.db.update_guild(row["id"], ingame_link=LINK)
        row = await env.db.get_guild(SERVER, "SNOW")
        apps = env.guild.channel(APPS)

        thunder, khan = FakeMember(env.guild, 300), FakeMember(env.guild, 301)
        i, app = await apply(env, row, thunder, "[SNOW]StarlordThunder")
        i.response.defer.assert_awaited_once()
        field = {f.name: f.value for f in apps.sent[0][1]["embed"].fields}
        assert field["Roster check"] == "Found in [SNOW] The Arctic Academy (server 717): Admiral, level 65."
        assert field["Status"] == "Pending" and app["status"] == "pending"
        assert thunder.role_ids() == []  # found, but still waits for an officer

        _, app2 = await apply(env, row, khan, "Khan")
        assert "Not found in" in {f.name: f.value for f in apps.sent[1][1]["embed"].fields}["Roster check"]

        # stfc.pro down: the application still goes through, marked as a failed check.
        stfc.error = "stfc.pro answered HTTP 503"
        checkers.clear_cache()
        _, app3 = await apply(env, row, FakeMember(env.guild, 302), "Spock")
        assert app3 is not None
        assert {f.name: f.value for f in apps.sent[2][1]["embed"].fields}["Roster check"] == (
            "Check failed: stfc.pro answered HTTP 503"
        )

        # Approval still works as before; the application message is then removed.
        i = env.interaction(env.admin)
        await ApproveButton(app["id"]).callback(i)
        assert thunder.role_ids() == [10]
        apps.messages[app["message_id"]].delete.assert_awaited_once()

    run(go())


# ---- daily roster check -----------------------------------------------------------
def test_roster_comparison_and_daily_report(stfc):
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        env.bot.guilds = [env.guild]
        cog, players = RosterCheck(env.bot), Players(env.bot)
        officers = env.guild.channel(OFFICERS)
        add = lambda name, member: players.addplayer.callback(players, env.interaction(env.admin), name, "SNOW", member, None)

        thunder, boogie = FakeMember(env.guild, 300), FakeMember(env.guild, 301)
        await add("[SNOW]StarlordThunder", thunder)
        await add("lboogie0823", boogie)

        # No link yet and roles match the roster: the daily check posts nothing.
        assert await cog.run_all() == 0 and officers.sent == []

        await env.db.update_guild(row["id"], ingame_link=LINK)
        row = await env.db.get_guild(SERVER, "SNOW")
        c = await compare(env.bot, env.guild, row)
        assert c.clean and c.unregistered_in_game == ["Wanderer", "ŘICKJÆMES"]
        assert await cog.run_all() == 0  # unregistered in-game players alone don't trigger a post

        # Now create one of each problem.
        typo, handrole = FakeMember(env.guild, 302), FakeMember(env.guild, 303)
        await add("Rickjames", typo)                        # name doesn't match the in-game roster
        await handrole.add_roles(env.guild.role(10))        # given the role by hand
        await boogie.remove_roles(env.guild.role(10))       # role removed by hand
        c = await compare(env.bot, env.guild, row)
        assert c.role_not_registered == [303]
        assert c.registered_no_role == [(301, "lboogie0823", True)]
        assert c.not_in_game == [(302, "Rickjames")]

        assert await cog.run_all() == 1
        text, kwargs = officers.sent[-1]
        assert "Has the role but isn't registered (1):** <@303>" in text
        assert "Registered but missing the role (1):** <@301> (lboogie0823)" in text
        assert "not found in [SNOW] The Arctic Academy (server 717) (1):** <@302> (Rickjames)" in text
        assert "but not registered here:** 2 (run `/rostercheck` for names)" in text
        assert kwargs["allowed_mentions"].users is False  # a report must not ping anyone

        # /rostercheck names the unregistered in-game players and is private.
        i = env.interaction(env.admin)
        await cog.rostercheck.callback(cog, i, "SNOW")
        kwargs = i.followup.send.call_args.kwargs
        assert "not registered here:** 2 (full list below)" in i.followup.send.call_args.args[0]
        assert kwargs["embed"].description == "- Wanderer\n- ŘICKJÆMES"
        assert not i.followup.send.call_args.kwargs.get("ephemeral")  # posted publicly
        with pytest.raises(BotError):
            await cog.rostercheck.callback(cog, env.interaction(FakeMember(env.guild, 399)), "SNOW")

        # stfc.pro fails: role findings are still reported, plus one line about the skip.
        stfc.error = "stfc.pro answered HTTP 503"
        assert await cog.run_all() == 1
        assert "In-game comparison skipped: stfc.pro answered HTTP 503." in officers.sent[-1][0]
        assert "<@303>" in officers.sent[-1][0] and "Rickjames" not in officers.sent[-1][0]

        # A wrong-server link is reported instead of matching anyone.
        stfc.error = None
        await env.db.update_guild(row["id"], ingame_link=f"9:{ALLIANCE_ID}")
        c = await compare(env.bot, env.guild, await env.db.get_guild(SERVER, "SNOW"))
        assert "linked to server 9" in c.api_note and c.not_in_game == []

    run(go())


def test_long_report_is_truncated():
    c = SimpleNamespace(
        role_note=None, role_not_registered=list(range(100)), registered_no_role=[], not_in_game=[],
        unregistered_in_game=[f"Player{n}" for n in range(200)], api_label="[X] Y (server 1)", api_note=None,
    )
    text = format_report({"name": "SNOW"}, c, detailed=True)
    assert len(text) <= 2000 and "and 75 more" in text
