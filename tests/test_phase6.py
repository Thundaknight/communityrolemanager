"""Phase 6 tests: the WoW: Forever checker, with Battle.net faked.

The roster layout used here is an ASSUMPTION (retail's guild roster plus Forever's `surname`
and `slug`); Blizzard had not documented the Forever API when this was written. The tests
also cover what the checker reports when the real layout turns out different.
"""
import pytest

from bot import checkers
from bot.checkers import CheckError, LinkMismatch, check_player, get_roster
from bot.checkers.wowforever import BattleNet, WowForeverChecker, guild_slug
from bot.cogs.applications import ApproveButton
from bot.cogs.guilds import Guilds
from bot.cogs.players import Players
from bot.cogs.rostercheck import compare
from bot.common import BotError

from .test_phase1 import SERVER, Env, FakeMember, run
from .test_phase2 import APPS, apply, setup_guild

ROSTER = {
    "_links": {},
    "guild": {"name": "Frost Wardens", "id": 42, "ruleset": {"name": "Normal", "id": 1}},
    "members": [
        {"character": {"name": "Thunder", "surname": "Starlord", "slug": "thunder-starlord", "id": 1, "level": 60}, "rank": 0},
        {"character": {"name": "Jaina", "surname": "Proudmoore", "slug": "jaina-proudmoore", "id": 2, "level": 44}, "rank": 3},
        {"character": {"name": "Thunder", "surname": "Bluff", "slug": "thunder-bluff", "id": 3, "level": 12}, "rank": 5},
    ],
}


class FakeBattleNet:
    def __init__(self):
        self.calls, self.status, self.body = [], 200, ROSTER

    async def get(self, region, path):
        self.calls.append((region, path))
        if (region, path) != ("eu", "/data/wow/guild/frost-wardens/roster") and self.status == 200:
            return 404, {"code": 404, "type": "BLZWEBAPI00000404", "detail": "Not Found"}
        return self.status, self.body


@pytest.fixture(autouse=True)
def bnet(monkeypatch):
    fake = FakeBattleNet()
    checkers.clear_cache()
    monkeypatch.setattr(checkers.CHECKERS["wowforever"], "_client", fake)
    yield fake
    checkers.clear_cache()


LINK = "eu:frost-wardens"


def test_link_parsing():
    checker = WowForeverChecker()
    assert checker.parse_link("  Frost Wardens ", None, "eu") == LINK
    assert guild_slug("Kael'thas  Fan Club") == "kaelthas-fan-club"
    assert checker.describe_link(LINK) == "frost-wardens (EU)"
    with pytest.raises(ValueError, match="needs the region"):
        checker.parse_link("Frost Wardens", None, None)
    with pytest.raises(ValueError, match="guild name"):
        checker.parse_link("   ", None, "us")


def test_matching_uses_first_name_and_surname(bnet):
    async def go():
        checker = checkers.get_checker("wowforever")
        found = await check_player(checker, LINK, "Thunder Starlord", {"surname": "Starlord"})
        assert found == {
            "status": "found",
            "text": "Found in Frost Wardens (Normal) [EU]: Guild Master, level 60.",
            "level": 60,
        }
        # Case doesn't matter, and the two parts may arrive separately.
        assert (await check_player(checker, LINK, "jaina proudmoore", {}))["status"] == "found"
        assert (await check_player(checker, LINK, "Jaina", {"surname": "Proudmoore"}))["status"] == "found"
        # Same first name, different surname: must not match the wrong character.
        other = await check_player(checker, LINK, "Thunder Bluff", {"surname": "Bluff"})
        assert other["status"] == "found" and "rank 5, level 12" in other["text"]
        missing = await check_player(checker, LINK, "Thunder Stormrage", {"surname": "Stormrage"})
        assert missing["status"] == "not_found"
        assert "3 members checked" in missing["text"] and "level 10 and after logging out" in missing["text"]
        assert (await check_player(checker, LINK, "Thunder", {}))["status"] == "not_found"  # first name alone isn't enough
        assert bnet.calls == [("eu", "/data/wow/guild/frost-wardens/roster")]  # one request for all of it

    run(go())


def test_failures_are_reported_clearly(bnet):
    async def go():
        checker = checkers.get_checker("wowforever")
        with pytest.raises(LinkMismatch, match="no WoW: Forever guild called 'nope' in US"):
            await get_roster(checker, "us:nope")
        for status, words in ((429, "too many requests"), (401, "client ID and secret"), (503, "HTTP 503")):
            bnet.status = status
            result = await check_player(checker, LINK, "Jaina Proudmoore", {})
            assert result["status"] == "error" and words in result["text"]
            checkers.clear_cache()
        # The real API turns out to be laid out differently: say what was received.
        bnet.status, bnet.body = 200, {"guild": {"name": "X"}, "roster": []}
        result = await check_player(checker, LINK, "Jaina Proudmoore", {})
        assert "no member list. Fields received: guild, roster" in result["text"]
        checkers.clear_cache()
        bnet.body = {"members": [{"player": {"fullName": "Jaina Proudmoore"}}]}
        result = await check_player(checker, LINK, "Jaina Proudmoore", {})
        assert "expected layout. Fields received: player" in result["text"]

    run(go())


def test_missing_credentials(monkeypatch):
    async def go():
        monkeypatch.delenv("BATTLENET_CLIENT_ID", raising=False)
        monkeypatch.delenv("BATTLENET_CLIENT_SECRET", raising=False)
        result = await check_player(WowForeverChecker(BattleNet()), LINK, "Jaina Proudmoore", {})
        assert result["status"] == "error" and "BATTLENET_CLIENT_ID" in result["text"]

    run(go())


def test_guild_link_needs_region_and_checks_the_guild(bnet):
    async def go():
        env = await Env().start()
        await env.db.add_game(SERVER, "WoW Forever", "wowforever")
        await setup_guild(env, "Wardens", game="WoW Forever")
        guilds = Guilds(env.bot)

        # Region given but the name forgotten: refuse rather than silently unlink.
        await env.db.update_guild((await env.db.get_guild(SERVER, "Wardens"))["id"], ingame_link="eu:old")
        with pytest.raises(BotError, match="`ingame_id` is missing"):
            await guilds.link.callback(guilds, env.interaction(env.admin), "Wardens", None, None, "eu")
        assert (await env.db.get_guild(SERVER, "Wardens"))["ingame_link"] == "eu:old"
        await env.db.update_guild((await env.db.get_guild(SERVER, "Wardens"))["id"], ingame_link=None)

        with pytest.raises(BotError, match="needs the region"):
            await guilds.link.callback(guilds, env.interaction(env.admin), "Wardens", "Frost Wardens", None, None)
        i = env.interaction(env.admin)
        with pytest.raises(BotError, match="Not linked.*no WoW: Forever guild called 'frost-wardens' in US"):
            await guilds.link.callback(guilds, i, "Wardens", "Frost Wardens", None, "us")
        assert (await env.db.get_guild(SERVER, "Wardens"))["ingame_link"] is None

        i = env.interaction(env.admin)
        await guilds.link.callback(guilds, i, "Wardens", "Frost Wardens", None, "eu")
        assert "Linked **Wardens** to **Frost Wardens (Normal) [EU]**, 3 members." in i.followup.send.call_args.args[0]
        assert (await env.db.get_guild(SERVER, "Wardens"))["ingame_link"] == LINK

    run(go())


def test_application_form_and_roster_check(bnet):
    async def go():
        env = await Env().start()
        await env.db.add_game(SERVER, "WoW Forever", "wowforever")
        row = await setup_guild(env, "Wardens", game="WoW Forever")
        await env.db.update_guild(row["id"], ingame_link=LINK)
        row = await env.db.get_guild(SERVER, "Wardens")

        # The Join form asks for first name and surname separately.
        thunder = FakeMember(env.guild, 300)
        _, app = await apply(env, row, thunder, "thunder", "starlord")
        fields = {f.name: f.value for f in env.guild.channel(APPS).sent[0][1]["embed"].fields}
        assert fields["Character first name"] == "thunder" and fields["Character surname"] == "starlord"
        assert fields["Roster check"].startswith("Found in Frost Wardens (Normal) [EU]: Guild Master")
        await ApproveButton(app["id"]).callback(env.interaction(env.admin))
        assert (await env.db.get_member(row["id"], 300))["ingame_name"] == "thunder starlord"

        players = Players(env.bot)
        await players.addplayer.callback(players, env.interaction(env.admin), "Arthas", "Wardens", FakeMember(env.guild, 301), "Menethil")
        c = await compare(env.bot, env.guild, row)
        assert c.not_in_game == [(301, "Arthas Menethil")]
        assert c.unregistered_in_game == ["Jaina Proudmoore", "Thunder Bluff"]

    run(go())
