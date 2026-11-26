"""Phase 5 tests: the SWGOH checker (swgoh-comlink), with Comlink faked.

Response shapes follow Comlink's wiki: /player returns a flat object with playerId, name,
allyCode, guildId, guildName; /guild returns profile {id, name, ...} and member[] entries with
playerId, playerName, memberLevel, galacticPower (a string) and no ally code.
"""
import json

import pytest

from bot import checkers
from bot.checkers import CheckError, LinkMismatch, check_player, get_roster
from bot.checkers.swgoh import SwgohChecker, clean_ally_code
from bot.cogs.applications import ApproveButton
from bot.cogs.guilds import Guilds
from bot.cogs.players import Players
from bot.cogs.rostercheck import compare
from bot.common import BotError

from .test_phase1 import SERVER, Env, FakeMember, run
from .test_phase2 import APPS, apply, setup_guild

GUILD_ID = "jrl9Q-_CRDGdMyNjTQH1rQ"
OTHER_GUILD = "PdxGl_0-Tjec_h_qE5o9jA"
PEOPLE = {  # ally code -> (player id, name, guild id)
    "596966614": ("p5dB_6irTVuIWWUoTky3qT", "Kidori", GUILD_ID),
    "111222333": ("aaaaaaaaaaaaaaaaaaaaaa", "Wedge", GUILD_ID),
    "444555666": ("bbbbbbbbbbbbbbbbbbbbbb", "Wedge", OTHER_GUILD),   # same name, different guild
    "777888999": ("cccccccccccccccccccccc", "Loner", None),
}
MEMBERS = [
    {"playerId": "p5dB_6irTVuIWWUoTky3qT", "playerName": "Kidori", "playerLevel": 85, "memberLevel": 3,
     "galacticPower": "4324722"},
    {"playerId": "aaaaaaaaaaaaaaaaaaaaaa", "playerName": "Wedge", "playerLevel": 85, "memberLevel": 2,
     "galacticPower": "9100000"},
    {"playerId": "dddddddddddddddddddddd", "playerName": "Biggs", "playerLevel": 85, "memberLevel": 4,
     "galacticPower": "12000000"},
]


class Comlink:
    def __init__(self, wrap=False):
        self.calls, self.wrap, self.down = [], wrap, False

    async def __call__(self, path, payload):
        self.calls.append((path, payload))
        if self.down:
            raise CheckError("could not reach Comlink (ClientConnectorError)")
        if path == "/player":
            person = PEOPLE.get(payload["allyCode"])
            if person is None:
                return None
            pid, name, gid = person
            return {"name": name, "level": 85, "allyCode": payload["allyCode"], "playerId": pid,
                    "guildId": gid or "", "guildName": "MΔW" if gid else ""}
        if path == "/guild":
            assert payload["includeRecentGuildActivityInfo"] is True
            if payload["guildId"] != GUILD_ID:
                return None
            guild = {"member": MEMBERS, "profile": {"id": GUILD_ID, "name": "MΔW", "memberCount": 3}}
            return {"guild": guild} if self.wrap else guild
        raise AssertionError(path)


@pytest.fixture(autouse=True)
def comlink(monkeypatch):
    fake = Comlink()
    checker = checkers.CHECKERS["swgoh"]
    checkers.clear_cache()
    monkeypatch.setattr(checker, "_post", fake)
    monkeypatch.setattr(checker, "_player_ids", {})
    monkeypatch.setattr(checker, "_retry_delay", 0)
    yield fake
    checkers.clear_cache()


def test_link_parsing():
    checker = SwgohChecker()
    assert checker.parse_link(GUILD_ID, None) == GUILD_ID
    assert checker.parse_link(f"https://swgoh.gg/g/{GUILD_ID}/", None) == GUILD_ID
    assert checker.parse_link("596-966-614", None) == "ally:596966614"
    assert clean_ally_code("596 966 614") == "596966614" and clean_ally_code("12345") is None
    with pytest.raises(ValueError, match="guild ID or an ally code"):
        checker.parse_link("My Guild", None)


def test_matching_is_by_ally_code_not_name(comlink):
    async def go():
        checker = checkers.get_checker("swgoh")
        found = await check_player(checker, GUILD_ID, "whatever they typed", {"ally_code": "596966614"})
        assert found == {"status": "found", "text": "Found in MΔW: in-game name Kidori, Officer, 4.32M GP.", "level": 85}

        # Two players are called Wedge; only the one whose ally code is in this guild matches.
        assert (await check_player(checker, GUILD_ID, "Wedge", {"ally_code": "111222333"}))["status"] == "found"
        other = await check_player(checker, GUILD_ID, "Wedge", {"ally_code": "444555666"})
        assert other["status"] == "not_found" and "3 members checked" in other["text"]
        # An ally code nobody has.
        assert (await check_player(checker, GUILD_ID, "Ghost", {"ally_code": "999999999"}))["status"] == "not_found"
        # No ally code on record: fall back to the name.
        assert (await check_player(checker, GUILD_ID, "biggs", {}))["status"] == "found"

        # One /guild call served every lookup, and a repeated ally code isn't looked up twice.
        assert [p for p, _ in comlink.calls].count("/guild") == 1
        before = len(comlink.calls)
        await check_player(checker, GUILD_ID, "x", {"ally_code": "596966614"})
        assert len(comlink.calls) == before

    run(go())


def test_wrapped_response_and_failures(comlink):
    async def go():
        wrapped = SwgohChecker(post=Comlink(wrap=True))
        assert len((await wrapped.fetch(GUILD_ID)).entries) == 3

        checker = checkers.get_checker("swgoh")
        with pytest.raises(CheckError, match="couldn't load that guild"):
            await get_roster(checker, OTHER_GUILD)
        comlink.down = True
        result = await check_player(checker, GUILD_ID, "Kidori", {"ally_code": "596966614"})
        assert result == {"status": "error", "text": "Check failed: could not reach Comlink (ClientConnectorError)"}

    run(go())


def test_not_configured(monkeypatch):
    async def go():
        monkeypatch.delenv("COMLINK_URL", raising=False)
        result = await check_player(SwgohChecker(), GUILD_ID, "Kidori", {"ally_code": "596966614"})
        assert result["status"] == "error" and "ENABLE_COMLINK=true" in result["text"]

    run(go())


def test_guild_link_by_id_or_member_ally_code(comlink):
    async def go():
        env = await Env().start()
        await setup_guild(env, "Rogue", game="SWGOH")
        guilds = Guilds(env.bot)
        link = lambda value: guilds.link.callback(guilds, i, "Rogue", value, None)

        i = env.interaction(env.admin)
        await link("596-966-614")  # a member's ally code is turned into the guild ID
        assert (await env.db.get_guild(SERVER, "Rogue"))["ingame_link"] == GUILD_ID
        assert "Linked **Rogue** to **MΔW**, 3 members." in i.followup.send.call_args.args[0]

        i = env.interaction(env.admin)
        await link(f"https://swgoh.gg/g/{GUILD_ID}/")
        assert (await env.db.get_guild(SERVER, "Rogue"))["ingame_link"] == GUILD_ID

        for value, why in (("777888999", "is not in a guild"), ("999999999", "couldn't find a player")):
            i = env.interaction(env.admin)
            with pytest.raises(BotError, match=f"Not linked.*{why}"):
                await link(value)
        assert (await env.db.get_guild(SERVER, "Rogue"))["ingame_link"] == GUILD_ID

        # A guild ID Comlink can't load is kept, with a warning, because Comlink can't say
        # whether the ID is wrong or the game's servers are down.
        i = env.interaction(env.admin)
        await link(OTHER_GUILD)
        assert "couldn't confirm" in i.followup.send.call_args.args[0]
        i = env.interaction(env.admin)
        await link(GUILD_ID)
        i = env.interaction(env.admin)
        with pytest.raises(BotError, match="guild ID or an ally code"):
            await link("Rogue Squadron")
        assert (await env.db.get_guild(SERVER, "Rogue"))["ingame_link"] == GUILD_ID  # bad links changed nothing

    run(go())


def test_application_and_roster_check(comlink):
    async def go():
        env = await Env().start()
        row = await setup_guild(env, "Rogue", game="SWGOH")
        await env.db.update_guild(row["id"], ingame_link=GUILD_ID)
        row = await env.db.get_guild(SERVER, "Rogue")
        apps = env.guild.channel(APPS)

        kidori, imposter = FakeMember(env.guild, 300), FakeMember(env.guild, 301)
        _, app = await apply(env, row, kidori, "Kid", "596-966-614")
        fields = {f.name: f.value for f in apps.sent[0][1]["embed"].fields}
        assert fields["Roster check"] == "Found in MΔW: in-game name Kidori, Officer, 4.32M GP."
        assert app["status"] == "pending"  # still needs an officer
        _, app2 = await apply(env, row, imposter, "Wedge", "444555666")
        assert "Not found in MΔW" in {f.name: f.value for f in apps.sent[1][1]["embed"].fields}["Roster check"]

        await ApproveButton(app["id"]).callback(env.interaction(env.admin))
        await ApproveButton(app2["id"]).callback(env.interaction(env.admin))
        # A player added by hand with no ally code is matched by name.
        players = Players(env.bot)
        await players.addplayer.callback(players, env.interaction(env.admin), "Biggs", "Rogue", FakeMember(env.guild, 302), None)

        c = await compare(env.bot, env.guild, row)
        assert c.api_label == "MΔW"
        assert c.not_in_game == [(301, "Wedge")]          # right name, wrong ally code
        assert c.unregistered_in_game == ["Wedge"]        # the real Wedge hasn't registered
        assert c.role_not_registered == [] and c.registered_no_role == []

        comlink.down = True
        c = await compare(env.bot, env.guild, row)
        assert "could not reach Comlink" in c.api_note and c.not_in_game == []

    run(go())
