"""Finished applications are deleted from the channel, and only officers and admins can act on them."""
from datetime import datetime, timedelta, timezone

import aiosqlite
import discord
import pytest
from unittest.mock import AsyncMock, MagicMock

from bot.cogs.applications import Applications, ApproveButton, DenyButton, DenyModal
from bot.db import _SCHEMA_V1, _SCHEMA_V2, _SCHEMA_V3, _SCHEMA_V4, OFFICER, Database

from .test_phase1 import SERVER, Env, FakeMember, run, said
from .test_phase2 import APPS, apply, setup_guild


def test_upgrade_adds_reminder_column(tmp_path):
    async def go():
        path = str(tmp_path / "bot.db")
        conn = await aiosqlite.connect(path)
        for script in (_SCHEMA_V1, _SCHEMA_V2, _SCHEMA_V3, _SCHEMA_V4):
            await conn.executescript(script)
        await conn.execute("PRAGMA user_version = 4")
        await conn.executescript(f"""
            INSERT INTO games (id, server_id, name, checker, join_fields, created_at) VALUES (1, {SERVER}, 'STFC', 'stfc', '[]', 'x');
            INSERT INTO guilds (id, server_id, game_id, name, member_role_id, officer_role_id, created_at) VALUES (7, {SERVER}, 1, 'SNOW', 10, 20, 'x');
            INSERT INTO applications (id, server_id, guild_id, user_id, channel_id, message_id, created_at) VALUES (3, {SERVER}, 7, 300, 40, 555, 'x');
        """)
        await conn.commit()
        await conn.close()
        db = await Database.open(path)
        app = await db.get_application(3)
        assert app["reminder_message_id"] is None and app["message_id"] == 555 and app["status"] == "pending"
        await db.close()

    run(go())


def test_reminder_is_deleted_with_the_application():
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        env.bot.get_guild = lambda id: env.guild
        apps = env.guild.channel(APPS)
        player = FakeMember(env.guild, 300)
        _, app = await apply(env, row, player, "Kirk")
        long_ago = (datetime.now(timezone.utc) - timedelta(hours=49)).isoformat(timespec="seconds")
        await env.db._run("UPDATE applications SET created_at = ? WHERE id = ?", (long_ago, app["id"]))
        assert await Applications(env.bot).send_due_reminders() == 1
        reminder_id = (await env.db.get_application(app["id"]))["reminder_message_id"]
        assert reminder_id == app["message_id"] + 900000

        modal = DenyModal(app["id"])
        modal.reason._value = ""
        await modal.on_submit(env.interaction(env.admin))
        apps.messages[app["message_id"]].delete.assert_awaited_once()
        apps.messages[reminder_id].delete.assert_awaited_once()

    run(go())


def test_already_deleted_message_is_not_an_error():
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        player = FakeMember(env.guild, 300)
        _, app = await apply(env, row, player, "Kirk")
        # Someone removed the application message by hand before the decision.
        gone = discord.NotFound(MagicMock(status=404, reason="Not Found"), "Unknown Message")
        env.guild.channel(APPS).messages[app["message_id"]].delete = AsyncMock(side_effect=gone)
        i = env.interaction(env.admin)
        await ApproveButton(app["id"]).callback(i)
        assert player.role_ids() == [10] and "Approved <@300>" in i.followup.send.call_args.args[0]

    run(go())


def test_only_this_guilds_officers_and_admins_can_decide():
    """Even if the application sits in the same channel as the Join button, where everyone can click."""
    async def go():
        env = await Env().start()
        snow = await setup_guild(env)
        ice = await setup_guild(env, "ICE", roles=(11, 21, 31), channels=(50, 51, 52))
        applicant, bystander, ice_officer, snow_officer = (FakeMember(env.guild, n) for n in (300, 301, 302, 303))
        await env.db.set_officer(SERVER, ice["id"], ice_officer.id, OFFICER, 1)   # officer of another guild, same game
        await env.db.set_officer(SERVER, snow["id"], snow_officer.id, OFFICER, 1)
        await bystander.add_roles(env.guild.role(10))                              # an ordinary SNOW member
        _, app = await apply(env, snow, applicant, "Kirk")
        message = env.guild.channel(APPS).messages[app["message_id"]]

        for who in (applicant, bystander, ice_officer):
            for button in (ApproveButton, DenyButton):
                i = env.interaction(who)
                await button(app["id"]).callback(i)
                # A private refusal only they can see; nothing else happens.
                assert "Only officers of **SNOW** and admins" in said(i)
                assert i.response.send_message.call_args.kwargs["ephemeral"] is True
                i.response.send_modal.assert_not_called()
        assert (await env.db.get_application(app["id"]))["status"] == "pending"
        assert applicant.role_ids() == [] and message.delete.await_count == 0

        # A denial form opened by an officer who then lost the post is also refused on submit.
        i = env.interaction(snow_officer)
        await DenyButton(app["id"]).callback(i)
        modal = i.response.send_modal.call_args.args[0]
        await env.db.remove_officer(snow["id"], snow_officer.id)
        modal.reason._value = "x"
        i = env.interaction(snow_officer)
        await modal.on_submit(i)
        assert "Only officers" in said(i) and (await env.db.get_application(app["id"]))["status"] == "pending"

        # The guild's own officer can.
        await env.db.set_officer(SERVER, snow["id"], snow_officer.id, OFFICER, 1)
        await ApproveButton(app["id"]).callback(env.interaction(snow_officer))
        assert applicant.role_ids() == [10]
        message.delete.assert_awaited_once()

    run(go())
