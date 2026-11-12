"""EVE Online checker, with CCP's API (ESI) faked.

Shapes follow ESI's long-standing public routes: POST /universe/ids takes a list of names and
returns {"characters": [{id, name}], "corporations": [...], "alliances": [...]}; POST
/characters/affiliation takes a list of IDs and returns [{character_id, corporation_id,
alliance_id?}]; GET /corporations/{id} and /alliances/{id} return public info.
"""
import pytest

from bot import checkers
from bot.checkers import CheckError, check_player, get_roster
from bot.checkers.eve import Esi, EveChecker
from bot.cogs.applications import ApproveButton
from bot.cogs.games import Games
from bot.cogs.guilds import Guilds
from bot.cogs.players import Players
from bot.cogs.rostercheck import RosterCheck, compare
from bot.common import BotError

from .test_phase1 import SERVER, Env, FakeMember, run, said
from .test_phase2 import APPS, apply, setup_guild

CORP, OTHER_CORP, ALLIANCE = 98000001, 98000002, 99000001
CHARS = {"Thunder Knight": (2001, CORP, ALLIANCE), "Ally Pilot": (2002, OTHER_CORP, ALLIANCE),
         "Lone Wolf": (2003, 1000001, None)}
ORGS = {
    f"/corporations/{CORP}": {"name": "Arctic Academy", "ticker": "SNOW", "member_count": 42, "alliance_id": ALLIANCE},
    f"/corporations/{OTHER_CORP}": {"name": "Frost Wolves", "ticker": "WOLF", "member_count": 7, "alliance_id": ALLIANCE},
    "/corporations/1000001": {"name": "Doomheim", "ticker": "666", "member_count": 0},
    f"/alliances/{ALLIANCE}": {"name": "Northern Coalition Test", "ticker": "NCT"},
}
NAMES = {"arctic academy": ("corporations", CORP), "frost wolves": ("corporations", OTHER_CORP),
         "northern coalition test": ("alliances", ALLIANCE)}


class FakeEsi:
    def __init__(self):
        self.calls, self.status = [], None

    async def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if self.status:
            return self.status, {"error": "nope"}
        if path == "/universe/ids":
            out = {}
            for name in body:
                key = name.lower()
                if key in NAMES:
                    out.setdefault(NAMES[key][0], []).append({"id": NAMES[key][1], "name": name.title()})
                for real, (cid, _, _) in CHARS.items():
                    if real.lower() == key:
                        out.setdefault("characters", []).append({"id": cid, "name": real})
            return 200, out
        if path == "/characters/affiliation":
            rows = []
            for cid, corp, alliance in CHARS.values():
                if cid in body:
                    rows.append({"character_id": cid, "corporation_id": corp, **({"alliance_id": alliance} if alliance else {})})
            return 200, rows
        if path in ORGS:
            return 200, ORGS[path]
        return 404, {"error": "not found"}

    def count(self, path):
        return sum(1 for _, p, _ in self.calls if p == path)


@pytest.fixture(autouse=True)
def esi(monkeypatch):
    fake = FakeEsi()
    checkers.clear_cache()
    fresh = EveChecker(esi=fake)
    monkeypatch.setitem(checkers.CHECKERS, "eve", fresh)
    yield fake
    checkers.clear_cache()


def test_link_by_name():
    async def go():
        checker = checkers.get_checker("eve")
        assert await checker.resolve_link(checker.parse_link(" Arctic Academy ", None)) == f"corp:{CORP}"
        assert await checker.resolve_link(checker.parse_link("alliance:Northern Coalition Test", None)) == f"alliance:{ALLIANCE}"
        assert await checker.resolve_link(checker.parse_link("Northern Coalition Test", None)) == f"alliance:{ALLIANCE}"
        assert checker.parse_link("corp:98000001", None) == f"corp:{CORP}"
        with pytest.raises(CheckError, match="no corporation or alliance called exactly 'SNOW'"):
            await checker.resolve_link(checker.parse_link("SNOW", None))  # a ticker is not a name
        with pytest.raises(CheckError, match="no alliance called exactly"):
            await checker.resolve_link(checker.parse_link("alliance:Arctic Academy", None))
        with pytest.raises(ValueError):
            checker.parse_link("   ", None)

    run(go())


def test_corp_and_alliance_membership(esi):
    async def go():
        checker = checkers.get_checker("eve")
        corp, alliance = f"corp:{CORP}", f"alliance:{ALLIANCE}"

        found = await check_player(checker, corp, "thunder knight", {})
        assert found == {"status": "found", "text": "Found in Arctic Academy [SNOW]: character Thunder Knight.", "level": None}

        other = await check_player(checker, corp, "Ally Pilot", {})
        assert other == {"status": "not_found", "text": "Not in Arctic Academy [SNOW]. That character is in Frost Wolves [WOLF]."}
        nobody = await check_player(checker, corp, "Does Not Exist", {})
        assert nobody["text"] == "Not in Arctic Academy [SNOW]. No EVE character has exactly that name."

        # Linked to the alliance instead: both member corps count, an outsider doesn't.
        ally = await check_player(checker, alliance, "Ally Pilot", {})
        assert ally["text"] == "Found in Northern Coalition Test [NCT]: character Ally Pilot, in Frost Wolves [WOLF]."
        assert (await check_player(checker, alliance, "Thunder Knight", {}))["status"] == "found"
        assert (await check_player(checker, alliance, "Lone Wolf", {}))["text"].endswith("That character is in Doomheim [666].")

    run(go())


def test_failures(esi):
    async def go():
        checker = checkers.get_checker("eve")
        for status, words in ((429, "too many requests"), (420, "too many requests"), (503, "HTTP 503")):
            esi.status = status
            result = await check_player(checker, f"corp:{CORP}", "Thunder Knight", {})
            assert result["status"] == "error" and words in result["text"]
            checkers.clear_cache()
        esi.status = None
        with pytest.raises(CheckError, match="no corporation with ID 5"):
            await get_roster(checker, "corp:5")

    run(go())


def test_route_style_detection(monkeypatch):
    """The client settles on whichever URL style the server answers."""
    async def go():
        seen = []

        class Resp:
            def __init__(self, status, data):
                self.status, self._data = status, data

            async def json(self, content_type=None):
                return self._data

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class Session:
            def __init__(self, **kwargs):
                self.headers = kwargs["headers"]

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def request(self, method, url, json=None):
                seen.append((url, self.headers["User-Agent"]))
                return Resp(200, {"ok": 1}) if "/latest/" in url else Resp(404, None)

        monkeypatch.setattr("bot.checkers.eve.aiohttp.ClientSession", Session)
        monkeypatch.setenv("EVE_CONTACT", "someone@example.com")
        esi = Esi()
        assert await esi.request("POST", "/universe/ids", ["x"]) == (200, {"ok": 1})
        assert [u for u, _ in seen] == ["https://esi.evetech.net/universe/ids", "https://esi.evetech.net/latest/universe/ids/"]
        assert "someone@example.com" in seen[0][1]
        await esi.request("GET", "/corporations/1")
        assert seen[-1][0] == "https://esi.evetech.net/latest/corporations/1/"  # remembered

    run(go())


def test_in_discord(esi):
    async def go():
        env = await Env().start()
        games, guilds, players = Games(env.bot), Guilds(env.bot), Players(env.bot)
        await games.add.callback(games, env.interaction(env.admin), "EVE Online", "eve")
        row = await setup_guild(env, "Arctic Academy", game="EVE Online")

        i = env.interaction(env.admin)
        with pytest.raises(BotError, match="Not linked.*no corporation or alliance called exactly 'Arctic Acadmy'"):
            await guilds.link.callback(guilds, i, "Arctic Academy", "Arctic Acadmy", None, None)
        i = env.interaction(env.admin)
        await guilds.link.callback(guilds, i, "Arctic Academy", "Arctic Academy", None, None)
        assert "Linked **Arctic Academy** to **Arctic Academy [SNOW]**, 42 members." in i.followup.send.call_args.args[0]
        row = await env.db.get_guild(SERVER, "Arctic Academy")
        assert row["ingame_link"] == f"corp:{CORP}"

        # The Join form asks for one thing, the character name.
        thunder, pilot = FakeMember(env.guild, 300), FakeMember(env.guild, 301)
        _, app = await apply(env, row, thunder, "Thunder Knight")
        fields = {f.name: f.value for f in env.guild.channel(APPS).sent[0][1]["embed"].fields}
        assert fields["EVE character name"] == "Thunder Knight"
        assert fields["Roster check"] == "Found in Arctic Academy [SNOW]: character Thunder Knight."
        await ApproveButton(app["id"]).callback(env.interaction(env.admin))
        await players.addplayer.callback(players, env.interaction(env.admin), "Ally Pilot", "Arctic Academy", pilot, None)

        # Daily comparison: one bulk name lookup and one bulk membership lookup, not one per player.
        esi.calls.clear()
        checkers.clear_cache()
        monkey_names = dict(checkers.CHECKERS["eve"]._char_ids)
        checkers.CHECKERS["eve"]._char_ids.clear(); checkers.CHECKERS["eve"]._affiliation.clear()
        c = await compare(env.bot, env.guild, row)
        assert c.not_in_game == [(301, "Ally Pilot")]
        assert c.unregistered_in_game == [] and "publishes no member list" in c.api_note
        assert esi.count("/universe/ids") == 1 and esi.count("/characters/affiliation") == 1
        assert monkey_names  # (cache had been populated by the application check)

        cog = RosterCheck(env.bot)
        i = env.interaction(env.admin)
        await cog.rostercheck.callback(cog, i, "Arctic Academy")
        text = i.followup.send.call_args.args[0]
        assert "not found in Arctic Academy [SNOW] (1):** <@301> (Ally Pilot)" in text and "publishes no member list" in text

    run(go())
