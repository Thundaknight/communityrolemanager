"""The onboarding "initiate" role: set per guild, removed when a player is approved or added."""
import sqlite3

import aiosqlite
import pytest

from bot.cogs.applications import ApproveButton, DenyModal
from bot.cogs.guilds import Guilds
from bot.cogs.players import Players
from bot.common import BotError
from bot.db import Database

from .test_phase1 import SERVER, Env, FakeMember, run, said
from .test_phase2 import apply, setup_guild

INITIATE = 90


def test_upgrade_from_phase_4_database(tmp_path):
    """An existing database gains the new column and keeps its guilds."""
    async def go():
        from bot.db import _SCHEMA_V1

        path = str(tmp_path / "bot.db")
        conn = await aiosqlite.connect(path)
        await conn.executescript(_SCHEMA_V1)
        await conn.execute("PRAGMA user_version = 1")
        await conn.execute(
            "INSERT INTO games (id, server_id, name, checker, join_fields, created_at) VALUES (1, ?, 'STFC', 'stfc', '[]', 'x')",
            (SERVER,),
        )
        await conn.execute(
            "INSERT INTO guilds (server_id, game_id, name, member_role_id, officer_role_id, ingame_link, created_at) "
            "VALUES (?, 1, 'SNOW', 10, 20, '717:2549187814', 'x')",
            (SERVER,),
        )
        await conn.commit()
        await conn.close()

        db = await Database.open(path)
        row = await db.get_guild(SERVER, "SNOW")
        assert row["initiate_role_id"] is None and row["ingame_link"] == "717:2549187814"
        await db.update_guild(row["id"], initiate_role_id=INITIATE)
        await db.close()
        db = await Database.open(path)  # opening again must not try to add the column twice
        assert (await db.get_guild(SERVER, "SNOW"))["initiate_role_id"] == INITIATE
        await db.close()

    run(go())


def test_guild_add_with_initiate_role_and_approval_removes_it():
    async def go():
        env = await Env().start()
        g = env.guild
        guilds = Guilds(env.bot)
        await env.db.add_game(SERVER, "STFC", "stfc")

        with pytest.raises(BotError, match="must be different"):
            await guilds.add.callback(
                guilds, env.interaction(env.admin), "STFC", "SNOW", g.role(10), g.role(20), None, g.role(10)
            )
        await guilds.add.callback(
            guilds, env.interaction(env.admin), "STFC", "SNOW", g.role(10), g.role(20), g.role(30), g.role(INITIATE)
        )
        await guilds.channels.callback(guilds, env.interaction(env.admin), "SNOW", g.channel(40), g.channel(41), g.channel(42))
        row = await env.db.get_guild(SERVER, "SNOW")
        assert row["initiate_role_id"] == INITIATE

        initiate, other = g.role(INITIATE), g.role(77)
        kirk, khan = FakeMember(g, 300), FakeMember(g, 301)
        for m in (kirk, khan):
            await m.add_roles(initiate, other)

        # Approved: gains the member role, loses the initiate role, keeps unrelated roles.
        _, app = await apply(env, row, kirk, "Kirk")
        assert kirk.role_ids() == [77, INITIATE]  # applying alone changes nothing
        i = env.interaction(env.admin)
        await ApproveButton(app["id"]).callback(i)
        assert kirk.role_ids() == [10, 77]
        assert "Needs attention" not in i.followup.send.call_args.args[0]

        # Denied: keeps the initiate role so they can still see the channel and apply again.
        _, app = await apply(env, row, khan, "Khan")
        modal = DenyModal(app["id"])
        modal.reason._value = ""
        await modal.on_submit(env.interaction(env.admin))
        assert khan.role_ids() == [77, INITIATE]

        # A player who never had the initiate role is approved without any warning.
        spock = FakeMember(g, 302)
        _, app = await apply(env, row, spock, "Spock")
        i = env.interaction(env.admin)
        await ApproveButton(app["id"]).callback(i)
        assert spock.role_ids() == [10] and "Needs attention" not in i.followup.send.call_args.args[0]

        # /addplayer removes it too.
        players = Players(env.bot)
        await players.addplayer.callback(players, env.interaction(env.admin), "Khan", "SNOW", khan, None)
        assert khan.role_ids() == [10, 77]

    run(go())


def test_guild_roles_sets_and_clears_initiate_role():
    async def go():
        env = await Env().start()
        row = await setup_guild(env)  # created without an initiate role
        g = env.guild
        guilds = Guilds(env.bot)
        assert row["initiate_role_id"] is None

        i = env.interaction(env.admin)
        await guilds.roles.callback(guilds, i, "SNOW", initiate_role=g.role(INITIATE))
        assert (await env.db.get_guild(SERVER, "SNOW"))["initiate_role_id"] == INITIATE
        assert f"initiate role: <@&{INITIATE}>" in i.followup.send.call_args.args[0]

        with pytest.raises(BotError, match="must be different"):
            await guilds.roles.callback(guilds, env.interaction(env.admin), "SNOW", initiate_role=g.role(10))
        with pytest.raises(BotError, match="must be different"):  # member role changed onto the initiate role
            await guilds.roles.callback(guilds, env.interaction(env.admin), "SNOW", member_role=g.role(INITIATE))
        with pytest.raises(BotError, match="not both"):
            await guilds.roles.callback(
                guilds, env.interaction(env.admin), "SNOW", initiate_role=g.role(91), clear_initiate_role=True
            )

        i = env.interaction(env.admin)
        await guilds.info.callback(guilds, i, "SNOW")
        fields = {f.name: f.value for f in i.response.send_message.call_args.kwargs["embed"].fields}
        assert fields["Initiate role (removed on approval)"] == f"<@&{INITIATE}>"

        await guilds.roles.callback(guilds, env.interaction(env.admin), "SNOW", clear_initiate_role=True)
        assert (await env.db.get_guild(SERVER, "SNOW"))["initiate_role_id"] is None

        # A deleted initiate role is reported at approval, and the approval still completes.
        await guilds.roles.callback(guilds, env.interaction(env.admin), "SNOW", initiate_role=g.role(92))
        del g.roles[92]
        kirk = FakeMember(g, 300)
        _, app = await apply(env, await env.db.get_guild(SERVER, "SNOW"), kirk, "Kirk")
        i = env.interaction(env.admin)
        await ApproveButton(app["id"]).callback(i)
        assert kirk.role_ids() == [10] and "no longer exists" in i.followup.send.call_args.args[0]

    run(go())
