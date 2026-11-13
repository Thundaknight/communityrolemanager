"""Audit entries say which game a guild belongs to, since two games can share a guild name."""
from bot.cogs.applications import ApproveButton
from bot.cogs.officers import Officers
from bot.cogs.players import Players
from bot.db import OFFICER_PLUS

from .test_phase1 import SERVER, Env, FakeMember, run
from .test_phase2 import apply, setup_guild


def test_leaving_the_server_names_each_game():
    async def go():
        env = await Env().start()
        await env.db.add_game(SERVER, "WoW Forever", "wowforever")
        stfc = await setup_guild(env, "The Arctic Academy", game="STFC")
        wow = await setup_guild(env, "The Arctic Academy", roles=(11, 21, 31), channels=(50, 51, 52), game="WoW Forever")
        players = Players(env.bot)
        user = FakeMember(env.guild, 300)
        await players.addplayer.callback(players, env.interaction(env.admin), "Kirk", "The Arctic Academy (STFC)", user, None)
        await players.addplayer.callback(
            players, env.interaction(env.admin), "Thrall", "The Arctic Academy (WoW Forever)", user, "Durotan"
        )
        await env.db.set_officer(SERVER, wow["id"], user.id, OFFICER_PLUS, 1)

        del env.guild.members[user.id]
        await players.on_member_remove(user)

        log = {(r["action"], r["details"]) for r in await env.db.recent_audit(SERVER, 3)}
        assert log == {
            ("Player removed (left the server)", "The Arctic Academy (STFC): Kirk"),
            ("Player removed (left the server)", "The Arctic Academy (WoW Forever): Thrall Durotan"),
            ("Officer removed (left the server)", "The Arctic Academy (WoW Forever) (was Officer+)"),
        }
        assert "**The Arctic Academy** (WoW Forever) roster" in env.guild.channel(52).sent[-1][0]

    run(go())


def test_other_entries_name_the_game_too():
    async def go():
        env = await Env().start()
        snow = await setup_guild(env)
        ice = await setup_guild(env, "ICE", roles=(11, 21, 31), channels=(50, 51, 52))
        players, officers = Players(env.bot), Officers(env.bot)
        user = FakeMember(env.guild, 300)

        async def last():
            row = (await env.db.recent_audit(SERVER, 1))[0]
            return row["action"], row["target"], row["details"]

        _, app = await apply(env, snow, user, "Kirk")
        assert await last() == ("Application submitted", "SNOW (STFC)", "Kirk")
        await ApproveButton(app["id"]).callback(env.interaction(env.admin))
        assert await last() == ("Application approved", "<@300>", "SNOW (STFC): Kirk")
        await players.addplayer.callback(players, env.interaction(env.admin), "Kirk", "ICE", user, None)
        entries = [(r["action"], r["details"]) for r in await env.db.recent_audit(SERVER, 2)]
        assert entries == [("Player added", "ICE (STFC): Kirk"), ("Player moved", "SNOW → ICE (STFC)")]
        await players.removeplayer.callback(players, env.interaction(env.admin), "ICE", user)
        assert await last() == ("Player removed", "<@300>", "ICE (STFC): Kirk")
        await officers.add.callback(officers, env.interaction(env.admin), "SNOW", user)
        assert await last() == ("Officer added", "<@300>", "SNOW (STFC)")

    run(go())
