"""The daily roster check can be switched on and off per guild."""
from types import SimpleNamespace

import aiosqlite
import pytest

from bot.cogs.guilds import Guilds
from bot.cogs.rostercheck import RosterCheck
from bot.common import BotError
from bot.db import _SCHEMA_V1, _SCHEMA_V2, _SCHEMA_V3, OFFICER, OFFICER_PLUS, Database

from .test_phase1 import SERVER, Env, FakeMember, run, said
from .test_phase2 import setup_guild


def test_upgrade_leaves_existing_guilds_on(tmp_path):
    async def go():
        path = str(tmp_path / "bot.db")
        conn = await aiosqlite.connect(path)
        for script in (_SCHEMA_V1, _SCHEMA_V2, _SCHEMA_V3):
            await conn.executescript(script)
        await conn.execute("PRAGMA user_version = 3")
        await conn.executescript(f"""
            INSERT INTO games (id, server_id, name, checker, join_fields, created_at) VALUES (1, {SERVER}, 'STFC', 'stfc', '[]', 'x');
            INSERT INTO guilds (id, server_id, game_id, name, member_role_id, officer_role_id, officer_channel_id, created_at)
              VALUES (7, {SERVER}, 1, 'SNOW', 10, 20, 42, 'x');
        """)
        await conn.commit()
        await conn.close()
        db = await Database.open(path)
        row = await db.get_guild(SERVER, "SNOW")
        assert row["daily_check_enabled"] == 1 and row["officer_channel_id"] == 42
        await db.close()

    run(go())


def test_toggle_per_guild():
    async def go():
        env = await Env().start()
        snow = await setup_guild(env)
        ice = await setup_guild(env, "ICE", roles=(11, 21, 31), channels=(50, 51, 52))
        env.bot.guilds = [env.guild]
        guilds, cog = Guilds(env.bot), RosterCheck(env.bot)
        assert snow["daily_check_enabled"] == 1  # new guilds start with it on

        # Give both guilds something to report: a role holder who isn't registered.
        await FakeMember(env.guild, 300).add_roles(env.guild.role(10))
        await FakeMember(env.guild, 301).add_roles(env.guild.role(11))
        assert await cog.run_all() == 2

        # Permissions: ordinary officers and outsiders can't change it; Officer+ can, for their guild only.
        officer, lead = FakeMember(env.guild, 200), FakeMember(env.guild, 201)
        await env.db.set_officer(SERVER, snow["id"], officer.id, OFFICER, 1)
        await env.db.set_officer(SERVER, snow["id"], lead.id, OFFICER_PLUS, 1)
        for who, target in ((officer, "SNOW"), (FakeMember(env.guild, 399), "SNOW"), (lead, "ICE")):
            with pytest.raises(BotError):
                await guilds.dailycheck.callback(guilds, env.interaction(who), target, False)

        i = env.interaction(lead)
        await guilds.dailycheck.callback(guilds, i, "SNOW", False)
        assert "is off" in said(i) and "`/rostercheck` still works" in said(i)
        with pytest.raises(BotError, match="already off"):
            await guilds.dailycheck.callback(guilds, env.interaction(env.admin), "SNOW", False)

        # Only ICE reports now.
        snow_channel, ice_channel = env.guild.channel(42), env.guild.channel(52)
        before = (len(snow_channel.sent), len(ice_channel.sent))
        assert await cog.run_all() == 1
        assert (len(snow_channel.sent), len(ice_channel.sent)) == (before[0], before[1] + 1)

        # Running it by hand still works for the switched-off guild.
        i = env.interaction(officer)
        await cog.rostercheck.callback(cog, i, "SNOW")
        assert "<@300>" in i.followup.send.call_args.args[0]

        i = env.interaction(env.admin)
        await guilds.info.callback(guilds, i, "SNOW")
        fields = {f.name: f.value for f in i.response.send_message.call_args.kwargs["embed"].fields}
        assert fields["Daily roster check"] == "off"

        # Back on.
        i = env.interaction(env.admin)
        await guilds.dailycheck.callback(guilds, i, "SNOW", True)
        assert "Mismatches will be posted in <#42>" in said(i)
        assert await cog.run_all() == 2
        assert [r["action"] for r in await env.db.recent_audit(SERVER, 2)] == [
            "Daily roster check turned on", "Daily roster check turned off",
        ]

    run(go())


def test_turning_on_without_an_officer_channel_says_so():
    async def go():
        env = await Env().start()
        await setup_guild(env, channels=None)
        guilds = Guilds(env.bot)
        await guilds.dailycheck.callback(guilds, env.interaction(env.admin), "SNOW", False)
        i = env.interaction(env.admin)
        await guilds.dailycheck.callback(guilds, i, "SNOW", True)
        assert "no officer channel yet" in said(i)

    run(go())
