"""/linkname: members who already hold a guild's role register their own in-game name."""
from types import SimpleNamespace

import pytest

from bot import checkers
from bot.cogs.players import Players, my_guild_autocomplete
from bot.cogs.rostercheck import compare
from bot.common import BotError

from .test_phase1 import SERVER, Env, FakeMember, run
from .test_phase2 import APPS, OFFICERS, apply, setup_guild
from .test_phase4 import LINK, Site


@pytest.fixture(autouse=True)
def stfc(monkeypatch):
    site = Site()
    checkers.clear_cache()
    monkeypatch.setattr(checkers.CHECKERS["stfc"], "_sources", [site])
    yield site
    checkers.clear_cache()


def sent(i):
    return i.followup.send.call_args.args[0]


def test_role_holder_links_their_own_name(stfc):
    async def go():
        env = await Env().start()
        g = env.guild
        snow = await setup_guild(env)
        await env.db.update_guild(snow["id"], ingame_link=LINK, initiate_role_id=90)
        players = Players(env.bot)
        veteran = FakeMember(g, 300)
        await veteran.add_roles(g.role(10), g.role(90), g.role(77))   # had the role before the bot existed

        # Before linking, the daily check flags them as "has the role but isn't registered".
        row = await env.db.get_guild(SERVER, "SNOW")
        assert (await compare(env.bot, g, row)).role_not_registered == [300]

        i = env.interaction(veteran)
        await players.linkname.callback(players, i, "SNOW", " [SNOW]StarlordThunder ", None)
        assert "registered in **SNOW** as **[SNOW]StarlordThunder**" in sent(i)
        assert "Roster check: Found in [SNOW] The Arctic Academy (server 717)" in sent(i)
        assert i.followup.send.call_args.kwargs["ephemeral"] is True
        m = await env.db.get_member(snow["id"], 300)
        assert (m["ingame_name"], m["source"], m["added_by"]) == ("[SNOW]StarlordThunder", "self", 300)
        assert veteran.role_ids() == [10, 77]            # keeps the member role, loses the initiate role
        assert env.guild.channel(OFFICERS).sent == []    # found in the roster: no need to bother officers
        log = (await env.db.recent_audit(SERVER, 1))[0]
        assert log["action"] == "Player linked own name" and log["details"].startswith("SNOW (STFC): [SNOW]StarlordThunder")
        assert (await compare(env.bot, g, row)).role_not_registered == []

        # Once linked, they can't change it themselves.
        with pytest.raises(BotError, match="already registered in \\*\\*SNOW\\*\\* as"):
            await players.linkname.callback(players, env.interaction(veteran), "SNOW", "SomeoneElse", None)

    run(go())


def test_who_cannot_use_it():
    async def go():
        env = await Env().start()
        g = env.guild
        snow = await setup_guild(env)
        ice = await setup_guild(env, "ICE", roles=(11, 21, 31), channels=(50, 51, 52))
        players = Players(env.bot)

        # No member role: this is not a way around applying.
        outsider = FakeMember(g, 300)
        with pytest.raises(BotError, match="don't have the \\*\\*SNOW\\*\\* role"):
            await players.linkname.callback(players, env.interaction(outsider), "SNOW", "Kirk", None)
        officer_only = FakeMember(g, 301)
        await officer_only.add_roles(g.role(20))   # an officer role is not the member role
        with pytest.raises(BotError, match="don't have the"):
            await players.linkname.callback(players, env.interaction(officer_only), "SNOW", "Kirk", None)
        assert await env.db.count_members(snow["id"]) == 0

        # Holding two guild roles in one game: one registration only.
        both = FakeMember(g, 302)
        await both.add_roles(g.role(10), g.role(11))
        await players.linkname.callback(players, env.interaction(both), "SNOW", "Spock", None)
        with pytest.raises(BotError, match="registered in \\*\\*SNOW\\*\\*, and you can be in only one STFC guild"):
            await players.linkname.callback(players, env.interaction(both), "ICE", "Spock", None)
        assert both.role_ids() == [10, 11] and await env.db.get_member(ice["id"], 302) is None

    run(go())


def test_not_found_tells_officers_and_pending_application_is_closed(stfc):
    async def go():
        env = await Env().start()
        g = env.guild
        snow = await setup_guild(env)
        await env.db.update_guild(snow["id"], ingame_link=LINK)
        snow = await env.db.get_guild(SERVER, "SNOW")
        players = Players(env.bot)
        member = FakeMember(g, 300)

        # They applied, then were handed the role by hand before anyone pressed Approve.
        _, app = await apply(env, snow, member, "Khan")
        await member.add_roles(g.role(10))
        i = env.interaction(member)
        await players.linkname.callback(players, i, "SNOW", "Khan", None)
        assert "Roster check: Not found in" in sent(i) and "ask an officer to correct it" in sent(i)
        assert await env.db.get_member(snow["id"], 300) is not None            # still linked
        note = env.guild.channel(OFFICERS).sent[-1][0]
        assert "<@300> linked the in-game name **Khan**" in note and "didn't find it" in note
        closed = await env.db.get_application(app["id"])
        assert closed["status"] == "withdrawn" and "/linkname" in closed["reason"]
        env.guild.channel(APPS).messages[app["message_id"]].delete.assert_awaited_once()

        # The roster site being down doesn't stop the link.
        stfc.error = "stfc.pro answered HTTP 503"
        checkers.clear_cache()
        other = FakeMember(g, 301)
        await other.add_roles(g.role(10))
        i = env.interaction(other)
        await players.linkname.callback(players, i, "SNOW", "Uhura", None)
        assert "Check failed" in sent(i) and await env.db.get_member(snow["id"], 301) is not None

    run(go())


def test_games_with_a_second_detail_and_the_pick_list():
    async def go():
        env = await Env().start()
        g = env.guild
        await env.db.add_game(SERVER, "WoW Forever", "wowforever")
        snow = await setup_guild(env)
        wow = await setup_guild(env, "The Arctic Academy", roles=(11, 21, 31), channels=(50, 51, 52), game="WoW Forever")
        rogue = await setup_guild(env, "Rogue", roles=(12, 22, 32), channels=(60, 61, 62), game="SWGOH")
        players = Players(env.bot)
        member = FakeMember(g, 300)
        await member.add_roles(g.role(10), g.role(11), g.role(12))

        # The pick list offers only guilds whose role they hold and haven't linked yet.
        i = SimpleNamespace(client=env.bot, guild_id=SERVER, user=member)
        assert [c.value for c in await my_guild_autocomplete(i, "")] == [
            "SNOW (STFC)", "Rogue (SWGOH)", "The Arctic Academy (WoW Forever)",
        ]
        stranger = SimpleNamespace(client=env.bot, guild_id=SERVER, user=FakeMember(g, 301))
        assert await my_guild_autocomplete(stranger, "") == []

        with pytest.raises(BotError, match="WoW Forever also needs your character surname"):
            await players.linkname.callback(players, env.interaction(member), "The Arctic Academy", "Crysania", None)
        await players.linkname.callback(players, env.interaction(member), "The Arctic Academy", "Crysania", "Storm")
        assert (await env.db.get_member(wow["id"], 300))["ingame_name"] == "Crysania Storm"

        with pytest.raises(BotError, match="9 digits"):
            await players.linkname.callback(players, env.interaction(member), "Rogue", "Wedge", "123")
        await players.linkname.callback(players, env.interaction(member), "Rogue", "Wedge", "123-456-789")
        assert (await env.db.get_member(rogue["id"], 300))["extra"] == '{"ally_code": "123456789"}'

        assert [c.value for c in await my_guild_autocomplete(i, "")] == ["SNOW (STFC)"]

    run(go())
