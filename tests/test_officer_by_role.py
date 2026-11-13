"""Holding a guild's officer role in Discord makes someone an officer, without /officer add."""
import pytest

from bot.cogs.applications import ApproveButton, DenyButton
from bot.cogs.guilds import Guilds
from bot.cogs.officers import Officers
from bot.cogs.players import Players
from bot.cogs.rostercheck import RosterCheck
from bot.common import BotError, officer_level
from bot.db import OFFICER, OFFICER_PLUS

from .test_phase1 import SERVER, Env, FakeMember, run, said
from .test_phase2 import APPS, apply, setup_guild


def test_role_holders_can_act_without_being_added():
    async def go():
        env = await Env().start()
        snow = await setup_guild(env)                                              # roles: member 10, officer 20, Officer+ 30
        ice = await setup_guild(env, "ICE", roles=(11, 21, 31), channels=(50, 51, 52))
        g = env.guild
        officer, lead, member = FakeMember(g, 200), FakeMember(g, 201), FakeMember(g, 202)
        await officer.add_roles(g.role(20))      # given the role in Discord, never /officer add
        await lead.add_roles(g.role(30))         # holds only the Officer+ role
        await member.add_roles(g.role(10))
        assert await env.db.list_officers(snow["id"]) == []

        assert await officer_level(env.bot, officer, snow) == OFFICER
        assert await officer_level(env.bot, lead, snow) == OFFICER_PLUS
        assert await officer_level(env.bot, member, snow) is None
        assert await officer_level(env.bot, officer, ice) is None     # SNOW's role means nothing in ICE

        # Applications: the role holder can approve and deny; a plain member still can't.
        applicant, applicant2 = FakeMember(g, 300), FakeMember(g, 301)
        _, app = await apply(env, snow, applicant, "Kirk")
        i = env.interaction(member)
        await ApproveButton(app["id"]).callback(i)
        assert "Only officers" in said(i)
        await ApproveButton(app["id"]).callback(env.interaction(officer))
        assert applicant.role_ids() == [10]
        _, app2 = await apply(env, snow, applicant2, "Spock")
        i = env.interaction(officer)
        await DenyButton(app2["id"]).callback(i)
        i.response.send_modal.assert_awaited_once()

        # But not in another guild.
        _, app3 = await apply(env, ice, FakeMember(g, 302), "Sulu")
        i = env.interaction(officer)
        await ApproveButton(app3["id"]).callback(i)
        assert "Only officers of **ICE**" in said(i)

        # Officer commands work by role too.
        players, check = Players(env.bot), RosterCheck(env.bot)
        await players.addplayer.callback(players, env.interaction(officer), "Uhura", "SNOW", FakeMember(g, 303), None)
        await players.roster.callback(players, env.interaction(officer), "SNOW")
        await check.rostercheck.callback(check, env.interaction(officer), "SNOW")
        i = env.interaction(officer)
        await players.whois.callback(players, i, applicant)
        assert "SNOW" in said(i)
        with pytest.raises(BotError):
            await players.roster.callback(players, env.interaction(officer), "ICE")
        with pytest.raises(BotError):
            await players.roster.callback(players, env.interaction(member), "SNOW")

        # Officer+ powers follow the Officer+ role; the plain officer role doesn't grant them.
        guilds, officers = Guilds(env.bot), Officers(env.bot)
        with pytest.raises(BotError, match="Officer\\+"):
            await guilds.welcome.callback(guilds, env.interaction(officer), "SNOW")
        await guilds.welcome.callback(guilds, env.interaction(lead), "SNOW")
        await guilds.dailycheck.callback(guilds, env.interaction(lead), "SNOW", False)

        # Taking the role away in Discord ends it immediately.
        await officer.remove_roles(g.role(20))
        _, app4 = await apply(env, snow, FakeMember(g, 304), "Chekov")
        i = env.interaction(officer)
        await ApproveButton(app4["id"]).callback(i)
        assert "Only officers" in said(i)

    run(go())


def test_lists_and_removal_cover_role_holders():
    async def go():
        env = await Env().start()
        snow = await setup_guild(env)
        g = env.guild
        officers, guilds = Officers(env.bot), Guilds(env.bot)
        by_role, by_list, lead = FakeMember(g, 200), FakeMember(g, 201), FakeMember(g, 202)
        await by_role.add_roles(g.role(20))
        await officers.add.callback(officers, env.interaction(env.admin), "SNOW", by_list)
        await lead.add_roles(g.role(20), g.role(30))

        i = env.interaction(env.admin)
        await officers.list_.callback(officers, i, "SNOW")
        lines = i.response.send_message.call_args.kwargs["embed"].description.split("\n")
        assert lines == ["<@202>: Officer+ (by role)", "<@201>: Officer", "<@200>: Officer (by role)"]
        i = env.interaction(by_role)   # an officer by role may view the list
        await officers.list_.callback(officers, i, "SNOW")
        i = env.interaction(env.admin)
        await guilds.info.callback(guilds, i, "SNOW")
        fields = {f.name: f.value for f in i.response.send_message.call_args.kwargs["embed"].fields}
        assert "<@200>: Officer (by role)" in fields["Officers"]

        # /officer remove works on someone who is an officer only by role: the role is taken away.
        # An Officer+ by role is protected like any other: another Officer+ can't remove them.
        other_plus = await _plus(env, snow)
        with pytest.raises(BotError, match="Only admins can remove an Officer\\+"):
            await officers.remove.callback(officers, env.interaction(other_plus), "SNOW", lead)
        await officers.remove.callback(officers, env.interaction(env.admin), "SNOW", by_role)
        assert by_role.role_ids() == [] and await officer_level(env.bot, by_role, snow) is None
        outsider = FakeMember(g, 250)
        with pytest.raises(BotError, match="is not an officer"):
            await officers.remove.callback(officers, env.interaction(env.admin), "SNOW", outsider)

    run(go())


async def _plus(env, guild_row):
    """A second Officer+, who must not be able to remove another Officer+."""
    other = FakeMember(env.guild, 260)
    await env.db.set_officer(SERVER, guild_row["id"], other.id, OFFICER_PLUS, 1)
    return other


def test_member_role_can_never_double_as_officer_role():
    async def go():
        env = await Env().start()
        g = env.guild
        guilds = Guilds(env.bot)
        await env.db.add_game(SERVER, "STFC", "stfc")
        with pytest.raises(BotError, match="must be different from the member role"):
            await guilds.add.callback(guilds, env.interaction(env.admin), "STFC", "SNOW", g.role(10), g.role(10), None, None)
        with pytest.raises(BotError, match="must be different from the member role"):
            await guilds.add.callback(guilds, env.interaction(env.admin), "STFC", "SNOW", g.role(10), g.role(20), g.role(10), None)

        snow = await setup_guild(env)
        with pytest.raises(BotError, match="must be different from the member role"):
            await guilds.roles.callback(guilds, env.interaction(env.admin), "SNOW", member_role=g.role(20))
        with pytest.raises(BotError, match="must be different from the member role"):
            await guilds.roles.callback(guilds, env.interaction(env.admin), "SNOW", officer_plus_role=g.role(10))

        # A guild that was already set up that way before this rule: the shared role is ignored,
        # so its ordinary members do not become officers.
        await env.db.update_guild(snow["id"], officer_role_id=10)
        snow = await env.db.get_guild(SERVER, "SNOW")
        member = FakeMember(g, 300)
        await member.add_roles(g.role(10))
        assert await officer_level(env.bot, member, snow) is None
        _, app = await apply(env, snow, FakeMember(g, 301), "Kirk")
        i = env.interaction(member)
        await ApproveButton(app["id"]).callback(i)
        assert "Only officers" in said(i)
        # Someone added with /officer add still works there.
        await env.db.set_officer(SERVER, snow["id"], member.id, OFFICER, 1)
        assert await officer_level(env.bot, member, snow) == OFFICER

    run(go())
