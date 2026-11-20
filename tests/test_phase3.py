"""Phase 3 tests: manual roster commands and cleanup when a member leaves the server."""
import json
from types import SimpleNamespace

import pytest

from bot.cogs.applications import ApproveButton
from bot.cogs.players import PAGE_SIZE, Players, RosterView
from bot.common import BotError
from bot.db import OFFICER, OFFICER_PLUS

from .test_phase1 import SERVER, Env, FakeMember, run, said
from .test_phase2 import APPS, OFFICERS, WELCOME, apply, officer_of, setup_guild


def followup(i):
    return i.followup.send.call_args.args[0]


def test_addplayer_roster_edit_remove():
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        players = Players(env.bot)
        officer = await officer_of(env, row)
        kirk, spock = FakeMember(env.guild, 300), FakeMember(env.guild, 301)

        # Outsiders can't use any of the officer commands.
        nosy = FakeMember(env.guild, 399)
        for call in (
            players.addplayer.callback(players, env.interaction(nosy), "X", "SNOW", kirk, None),
            players.removeplayer.callback(players, env.interaction(nosy), "SNOW", kirk),
            players.editplayer.callback(players, env.interaction(nosy), "SNOW", kirk, "Y", None),
            players.roster.callback(players, env.interaction(nosy), "SNOW"),
            players.whois.callback(players, env.interaction(nosy), kirk),
        ):
            with pytest.raises(BotError):
                await call

        # Officer adds two existing players: role and roster entry, no welcome message.
        i = env.interaction(officer)
        await players.addplayer.callback(players, i, "  Captain  Kirk ", "SNOW", kirk, None)
        assert "Added <@300>" in followup(i) and kirk.role_ids() == [10]
        await players.addplayer.callback(players, env.interaction(officer), "spock", "SNOW", spock, None)
        m = await env.db.get_member(row["id"], kirk.id)
        assert (m["ingame_name"], m["source"], m["added_by"]) == ("Captain Kirk", "manual", officer.id)
        assert env.guild.channels[41].sent == []

        with pytest.raises(BotError, match="already in"):
            await players.addplayer.callback(players, env.interaction(officer), "Kirk2", "SNOW", kirk, None)
        with pytest.raises(BotError, match="only needs a player name"):
            await players.addplayer.callback(players, env.interaction(officer), "X", "SNOW", FakeMember(env.guild, 302), "123")

        # Roster shows in-game name and Discord name, sorted by in-game name.
        i = env.interaction(officer)
        await players.roster.callback(players, i, "SNOW")
        lines = i.response.send_message.call_args.kwargs["embed"].description.split("\n")
        assert lines[0].startswith("**Captain Kirk** · <@300> (Nick300)")
        assert lines[1].startswith("**spock** · <@301> (Nick301)")

        # Edit, then remove.
        i = env.interaction(officer)
        await players.editplayer.callback(players, i, "SNOW", spock, "Spock", None)
        assert "**spock** → **Spock**" in said(i)
        await players.removeplayer.callback(players, env.interaction(officer), "SNOW", spock)
        assert spock.role_ids() == [] and await env.db.get_member(row["id"], spock.id) is None
        with pytest.raises(BotError, match="not registered"):
            await players.removeplayer.callback(players, env.interaction(officer), "SNOW", spock)
        with pytest.raises(BotError, match="not registered"):
            await players.editplayer.callback(players, env.interaction(officer), "SNOW", spock, "S", None)

    run(go())


def test_addplayer_moves_between_guilds_and_closes_pending_application():
    async def go():
        env = await Env().start()
        snow = await setup_guild(env)
        ice = await setup_guild(env, "ICE", roles=(11, 21, 31), channels=(50, 51, 52))
        players = Players(env.bot)
        kirk = FakeMember(env.guild, 300)
        await players.addplayer.callback(players, env.interaction(env.admin), "Kirk", "SNOW", kirk, None)

        # Kirk applies to ICE, then an officer adds him by hand instead of pressing Approve.
        _, app = await apply(env, ice, kirk, "Kirk")
        await players.addplayer.callback(players, env.interaction(env.admin), "Kirk", "ICE", kirk, None)
        assert kirk.role_ids() == [11]
        assert await env.db.get_member(snow["id"], kirk.id) is None
        assert "removed from **SNOW**" in env.guild.channel(OFFICERS).sent[-1][0]
        assert (await env.db.get_application(app["id"]))["status"] == "approved"
        env.guild.channel(50).messages[app["message_id"]].delete.assert_awaited_once()

    run(go())


def test_swgoh_extra_field():
    async def go():
        env = await Env().start()
        row = await setup_guild(env, "Rogue", game="SWGOH")
        players = Players(env.bot)
        wedge = FakeMember(env.guild, 300)
        with pytest.raises(BotError, match="9 digits"):
            await players.addplayer.callback(players, env.interaction(env.admin), "Wedge", "Rogue", wedge, "12")
        await players.addplayer.callback(players, env.interaction(env.admin), "Wedge", "Rogue", wedge, "123-456-789")
        # Renaming keeps the ally code that wasn't re-entered.
        await players.editplayer.callback(players, env.interaction(env.admin), "Rogue", wedge, "Wedge Antilles", None)
        m = await env.db.get_member(row["id"], wedge.id)
        assert m["ingame_name"] == "Wedge Antilles" and json.loads(m["extra"]) == {"ally_code": "123456789"}
        i = env.interaction(env.admin)
        await players.roster.callback(players, i, "Rogue")
        assert "ally code 123456789" in i.response.send_message.call_args.kwargs["embed"].description

    run(go())


def test_roster_paging():
    async def go():
        view = RosterView("SNOW roster", [f"line {n}" for n in range(PAGE_SIZE * 2 + 5)])
        assert view.pages == 3 and view.previous.disabled and not view.next.disabled
        i = SimpleNamespace(response=SimpleNamespace(edit_message=None))

        async def edit(**kwargs):
            i.last = kwargs

        i.response.edit_message = edit
        await view.next.callback(i)
        await view.next.callback(i)
        assert i.last["embed"].description.split("\n") == [f"line {n}" for n in range(40, 45)]
        assert view.next.disabled and not view.previous.disabled
        assert "45 player(s) · page 3 of 3" == i.last["embed"].footer.text
        assert RosterView("x", []).embed().description == "No players registered yet."

    run(go())


def test_whois_scope_and_mynames():
    async def go():
        env = await Env().start()
        snow = await setup_guild(env)
        ice = await setup_guild(env, "Rebels", roles=(11, 21, 31), channels=(50, 51, 52), game="Other")
        players = Players(env.bot)
        snow_officer = await officer_of(env, snow)
        kirk = FakeMember(env.guild, 300)
        await players.addplayer.callback(players, env.interaction(env.admin), "Kirk", "SNOW", kirk, None)
        await players.addplayer.callback(players, env.interaction(env.admin), "Luke", "Rebels", kirk, None)

        i = env.interaction(env.admin)
        await players.whois.callback(players, i, kirk)
        assert "SNOW" in said(i) and "Rebels" in said(i)
        i = env.interaction(snow_officer)  # a SNOW officer must not see the other guild's entry
        await players.whois.callback(players, i, kirk)
        assert "SNOW" in said(i) and "Rebels" not in said(i)
        assert not i.response.send_message.call_args.kwargs.get("ephemeral")  # results are posted publicly

        spock = FakeMember(env.guild, 301)
        i = env.interaction(spock)
        await players.mynames.callback(players, i)
        assert "aren't registered" in said(i)
        await apply(env, snow, spock, "Spock")
        i = env.interaction(spock)
        await players.mynames.callback(players, i)
        assert "application waiting" in said(i)
        i = env.interaction(kirk)
        await players.mynames.callback(players, i)
        assert "Kirk" in said(i) and "Luke" in said(i)

    run(go())


def test_leaving_the_server_cleans_up():
    async def go():
        env = await Env().start()
        snow = await setup_guild(env)
        other = await setup_guild(env, "Rebels", roles=(11, 21, 31), channels=(50, 51, 52), game="Other")
        players = Players(env.bot)
        kirk = FakeMember(env.guild, 300)
        await players.addplayer.callback(players, env.interaction(env.admin), "Kirk", "SNOW", kirk, None)
        await env.db.set_officer(SERVER, snow["id"], kirk.id, OFFICER_PLUS, 1)
        _, app = await apply(env, other, kirk, "Luke")

        del env.guild.members[kirk.id]
        await players.on_member_remove(kirk)

        assert await env.db.memberships_of_user(SERVER, kirk.id) == []
        assert await env.db.officer_posts_of_user(SERVER, kirk.id) == []
        closed = await env.db.get_application(app["id"])
        assert closed["status"] == "withdrawn" and "left the server" in closed["reason"]
        assert "left the server" in env.guild.channel(OFFICERS).sent[-1][0]
        actions = [r["action"] for r in await env.db.recent_audit(SERVER, 3)]
        assert "Player removed (left the server)" in actions and "Officer removed (left the server)" in actions
        # The stale Approve button no longer does anything.
        i = env.interaction(env.admin)
        await ApproveButton(app["id"]).callback(i)
        assert "already withdrawn" in said(i)

        # Removing someone who already left still works for officers (plain User, no roles to touch).
        spock = FakeMember(env.guild, 301)
        await players.addplayer.callback(players, env.interaction(env.admin), "Spock", "SNOW", spock, None)
        gone = SimpleNamespace(id=301, mention="<@301>")
        del env.guild.members[301]
        await players.removeplayer.callback(players, env.interaction(env.admin), "SNOW", gone)
        assert await env.db.get_member(snow["id"], 301) is None

    run(go())


def test_whois_search_by_ingame_name_and_alts():
    async def go():
        env = await Env().start()
        snow = await setup_guild(env)
        await setup_guild(env, "Rebels", roles=(11, 21, 31), channels=(50, 51, 52), game="Other")
        players = Players(env.bot)
        snow_officer = await officer_of(env, snow)
        kirk, luke = FakeMember(env.guild, 300), FakeMember(env.guild, 302)
        await players.addplayer.callback(players, env.interaction(env.admin), "StarKirk", "SNOW", kirk, None)
        await players.addplayer.callback(players, env.interaction(env.admin), "StarLuke", "Rebels", luke, None)
        await env.db.add_alt(SERVER, snow["id"], kirk.id, "StarAlt", {}, env.admin.id)

        i = env.interaction(env.admin)  # admins search every guild
        await players.whois.callback(players, i, None, "star")
        assert "StarKirk" in said(i) and "StarLuke" in said(i) and "StarAlt" in said(i)
        i = env.interaction(snow_officer)  # a SNOW officer only sees SNOW
        await players.whois.callback(players, i, None, "STAR")
        assert "StarKirk" in said(i) and "StarLuke" not in said(i)
        i = env.interaction(kirk)  # a plain SNOW member sees SNOW too
        await players.whois.callback(players, i, None, "star")
        assert "StarKirk" in said(i) and "StarLuke" not in said(i)
        # An alt is listed and labelled, whether found by member or by name.
        i = env.interaction(env.admin)
        await players.whois.callback(players, i, kirk, None)
        assert "StarKirk" in said(i) and "StarAlt" in said(i)
        assert said(i).count("(alt)") == 1
        i = env.interaction(env.admin)
        await players.whois.callback(players, i, None, "altx")
        assert "No registered player" in said(i)
        i = env.interaction(env.admin)
        await players.whois.callback(players, i, None, "StarAlt")
        # Searching by an alt's name also lists the player's other characters in that game: here, the main.
        assert "StarAlt" in said(i) and "(alt)" in said(i)
        assert "**Other STFC characters of <@300>:**\n- **SNOW** (STFC): StarKirk" in said(i)
        with pytest.raises(BotError):  # needs exactly one of member / ingame_name
            await players.whois.callback(players, env.interaction(env.admin), None, None)

    run(go())


def test_removeplayer_takes_role_from_unregistered_holder():
    async def go():
        env = await Env().start()
        snow = await setup_guild(env)
        players = Players(env.bot)
        officer = await officer_of(env, snow)
        kirk = FakeMember(env.guild, 300)
        await kirk.add_roles(env.guild.role(10))  # given the role by hand, never registered

        # A stranger can't do it.
        with pytest.raises(BotError):
            await players.removeplayer.callback(players, env.interaction(FakeMember(env.guild, 399)), "SNOW", kirk)
        assert kirk.role_ids() == [10]

        # An officer of that guild can, and the audit log records it.
        i = env.interaction(officer)
        await players.removeplayer.callback(players, i, "SNOW", kirk)
        assert kirk.role_ids() == [] and "only took the member role" in said(i)
        logged = (await env.db.recent_audit(SERVER, 1))[0]
        assert logged["action"] == "Player removed" and "not registered" in logged["details"]

        # Nothing to remove: neither registered nor holding the role.
        with pytest.raises(BotError):
            await players.removeplayer.callback(players, env.interaction(env.admin), "SNOW", kirk)

        # Admins can do it too, and a different guild's officer cannot.
        spock = FakeMember(env.guild, 301)
        await spock.add_roles(env.guild.role(10))
        other = await setup_guild(env, "Rebels", roles=(11, 21, 31), channels=(50, 51, 52), game="Other")
        rebel_officer = await officer_of(env, other, id=250)
        with pytest.raises(BotError):
            await players.removeplayer.callback(players, env.interaction(rebel_officer), "SNOW", spock)
        await players.removeplayer.callback(players, env.interaction(env.admin), "SNOW", spock)
        assert spock.role_ids() == []

    run(go())


def test_addplayer_send_welcome_option_and_rewelcome():
    async def go():
        env = await Env().start()
        snow = await setup_guild(env)
        players = Players(env.bot)
        welcome = env.guild.channel(WELCOME)
        officer = await officer_of(env, snow)
        kirk, spock, scotty = (FakeMember(env.guild, n) for n in (300, 301, 302))

        # Default: no welcome message. Explicit "no": none either.
        await players.addplayer.callback(players, env.interaction(officer), "Kirk", "SNOW", kirk, None)
        await players.addplayer.callback(players, env.interaction(officer), "Scotty", "SNOW", scotty, None, "no")
        assert welcome.sent == []

        # "yes": posted in the welcome channel.
        i = env.interaction(officer)
        await players.addplayer.callback(players, i, "Spock", "SNOW", spock, None, "yes")
        assert len(welcome.sent) == 1 and "Spock" in welcome.sent[0][0] and "<@301>" in welcome.sent[0][0]
        assert "Welcome message posted" in i.followup.send.call_args.args[0]

        # /rewelcome re-posts for a registered player, officers/admins only.
        i = env.interaction(officer)
        await players.rewelcome.callback(players, i, "SNOW", kirk)
        assert len(welcome.sent) == 2 and "Kirk" in welcome.sent[1][0]
        assert (await env.db.recent_audit(SERVER, 1))[0]["action"] == "Welcome re-sent"
        with pytest.raises(BotError):
            await players.rewelcome.callback(players, env.interaction(FakeMember(env.guild, 399)), "SNOW", kirk)
        stranger = FakeMember(env.guild, 303)  # not registered
        with pytest.raises(BotError):
            await players.rewelcome.callback(players, env.interaction(env.admin), "SNOW", stranger)
        await env.db.update_guild(snow["id"], welcome_channel_id=None)  # no channel set
        with pytest.raises(BotError):
            await players.rewelcome.callback(players, env.interaction(env.admin), "SNOW", kirk)
        assert len(welcome.sent) == 2

    run(go())


def test_whois_by_name_lists_the_players_other_characters_in_that_game():
    async def go():
        env = await Env().start()
        snow = await setup_guild(env, "Wardens", game="WoW")
        rebels = await setup_guild(env, "Rebels", roles=(11, 21, 31), channels=(50, 51, 52), game="Other")
        players = Players(env.bot)
        thunder, other = FakeMember(env.guild, 300), FakeMember(env.guild, 301)
        add = lambda name, guild, who: players.addplayer.callback(players, env.interaction(env.admin), name, guild, who, None)
        await add("Crysania Storm", "Wardens", thunder)
        await add("Thunder Lowbie", "Rebels", thunder)           # same person, a different game
        await add("Someone Else", "Wardens", other)
        await env.db.add_alt(SERVER, snow["id"], thunder.id, "Alt One", {}, env.admin.id)
        await env.db.add_alt(SERVER, snow["id"], thunder.id, "Alt Two", {}, env.admin.id)
        await env.db.add_alt(SERVER, snow["id"], other.id, "Not Mine", {}, env.admin.id)

        i = env.interaction(env.admin)
        await players.whois.callback(players, i, None, "Crysania Storm")
        text = said(i)
        assert "Players matching **Crysania Storm**:\n- <@300> · **Wardens**" in text
        assert "**Other WoW characters of <@300>:**" in text
        assert "Alt One" in text and "Alt Two" in text
        assert text.count("(alt)") == 2
        assert "Thunder Lowbie" not in text                      # a different game is left out
        assert "Someone Else" not in text and "Not Mine" not in text  # other players are left out

        # A plain member of another guild doesn't get the other guild's characters.
        rebel = FakeMember(env.guild, 310)
        await add("Rebel Pilot", "Rebels", rebel)
        i = env.interaction(rebel)
        await players.whois.callback(players, i, None, "Thunder Lowbie")
        assert "Thunder Lowbie" in said(i) and "characters of" not in said(i) and "Alt One" not in said(i)

        # Nothing extra when the player has no other characters in the game.
        i = env.interaction(env.admin)
        await players.whois.callback(players, i, None, "Someone Else")
        assert "Not Mine" in said(i) and "**Other WoW characters of <@301>:**" in said(i)

    run(go())
