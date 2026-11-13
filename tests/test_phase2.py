"""Phase 2 tests: the join flow from panel to approval, denial, leaving and reminders."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from bot.cogs.applications import (
    Applications,
    ApproveButton,
    ConfirmLeave,
    DenyButton,
    DenyModal,
    JoinButton,
    JoinModal,
    LeaveButton,
)
from bot.cogs.guilds import Guilds
from bot.cogs.officers import Officers
from bot.db import OFFICER

from .test_phase1 import SERVER, Env, FakeMember, run, said

APPS, WELCOME, OFFICERS = 40, 41, 42


async def setup_guild(env, name="SNOW", roles=(10, 20, 30), channels=(APPS, WELCOME, OFFICERS), game="STFC"):
    g = env.guild
    guilds = Guilds(env.bot)
    if await env.db.get_game(SERVER, game) is None:
        await env.db.add_game(SERVER, game, {"STFC": "stfc", "SWGOH": "swgoh"}.get(game, "none"))
    await guilds.add.callback(
        guilds, env.interaction(env.admin), game, name, g.role(roles[0]), g.role(roles[1]), g.role(roles[2])
    )
    if channels:
        await guilds.channels.callback(
            guilds, env.interaction(env.admin), f"{name} ({game})", *(g.channel(c) for c in channels)
        )
    return await env.db.get_guild(SERVER, name, game=game)


async def apply(env, row, user, *values):
    """Click Join and submit the form. Returns (interaction, application row or None)."""
    i = env.interaction(user)
    await JoinButton(row["id"]).callback(i)
    if not i.response.send_modal.called:
        return i, None
    modal = i.response.send_modal.call_args.args[0]
    assert isinstance(modal, JoinModal)
    for (_, item), value in zip(modal.inputs, values):
        item._value = value
    i2 = env.interaction(user)
    await modal.on_submit(i2)
    return i2, await env.db.get_pending_application(row["id"], user.id)


async def officer_of(env, row, id=200):
    officer = FakeMember(env.guild, id)
    await env.db.set_officer(SERVER, row["id"], officer.id, OFFICER, 1)
    return officer


def test_join_approve_welcome():
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        player = FakeMember(env.guild, 300)
        officer = await officer_of(env, row)
        apps, welcome = env.guild.channel(APPS), env.guild.channel(WELCOME)

        i, app = await apply(env, row, player, "  Captain   Kirk ")
        assert "was sent" in said(i)
        assert json.loads(app["details"]) == [{"key": "name", "label": "STFC player name", "value": "Captain Kirk"}]
        # The officers got one message with Approve and Deny buttons.
        (_, kwargs), = apps.sent
        assert [c.custom_id for c in kwargs["view"].children] == [f"rb:approve:{app['id']}", f"rb:deny:{app['id']}"]
        assert kwargs["embed"].fields[-1].value == "Pending"

        # A second click while pending is refused, with no second message.
        i, _ = await apply(env, row, player, "Kirk")
        assert "already have an application" in said(i)
        assert len(apps.sent) == 1

        # Someone who isn't an officer can't approve.
        nosy = FakeMember(env.guild, 301)
        i = env.interaction(nosy)
        await ApproveButton(app["id"]).callback(i)
        assert "Only officers" in said(i)
        assert (await env.db.get_application(app["id"]))["status"] == "pending"

        # An officer approves: role, roster entry, welcome message, and the application message is deleted.
        i = env.interaction(officer)
        await ApproveButton(app["id"]).callback(i)
        assert player.role_ids() == [10]
        member = await env.db.get_member(row["id"], player.id)
        assert (member["ingame_name"], member["source"], member["added_by"]) == ("Captain Kirk", "application", officer.id)
        assert welcome.sent[0][0] == "Welcome <@300> to **SNOW**! In-game name: Captain Kirk"
        apps.messages[app["message_id"]].delete.assert_awaited_once()
        assert "Approved <@300>" in i.followup.send.call_args.args[0]
        assert i.followup.send.call_args.kwargs["ephemeral"] is True
        assert "Needs attention" not in i.followup.send.call_args.args[0]

        # Clicking again does nothing more.
        i = env.interaction(officer)
        await ApproveButton(app["id"]).callback(i)
        assert "already approved" in said(i)
        assert len(welcome.sent) == 1

        # Already a member: Join is refused.
        i, _ = await apply(env, row, player, "Kirk")
        assert "already in" in said(i)

    run(go())


def test_custom_welcome_and_missing_welcome_channel():
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        await env.db.update_guild(row["id"], welcome_message="@everyone hi {member} aka {ingame_name}")
        officer = await officer_of(env, row)
        player = FakeMember(env.guild, 300)
        _, app = await apply(env, row, player, "Spock_")
        await ApproveButton(app["id"]).callback(env.interaction(officer))
        text, kwargs = env.guild.channel(WELCOME).sent[0]
        assert text == "@everyone hi <@300> aka Spock\\_"
        assert kwargs["allowed_mentions"].everyone is False  # custom text can't ping everyone

        await env.db.update_guild(row["id"], welcome_channel_id=None)
        p2 = FakeMember(env.guild, 302)
        _, app = await apply(env, row, p2, "Uhura")
        i = env.interaction(officer)
        await ApproveButton(app["id"]).callback(i)
        assert p2.role_ids() == [10]
        assert "No welcome channel" in i.followup.send.call_args.args[0]

    run(go())


def test_deny_is_silent_and_can_reapply():
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        officer = await officer_of(env, row)
        player = FakeMember(env.guild, 300)
        _, app = await apply(env, row, player, "Khan")

        i = env.interaction(officer)
        await DenyButton(app["id"]).callback(i)
        modal = i.response.send_modal.call_args.args[0]
        assert isinstance(modal, DenyModal)
        modal.reason._value = "Not in the alliance"
        i = env.interaction(officer)
        await modal.on_submit(i)

        done = await env.db.get_application(app["id"])
        assert (done["status"], done["reason"], done["decided_by"]) == ("denied", "Not in the alliance", officer.id)
        # The message is deleted; the reason lives on in the audit log, for officers only.
        env.guild.channel(APPS).messages[app["message_id"]].delete.assert_awaited_once()
        assert "Denied" in said(i) and i.response.send_message.call_args.kwargs["ephemeral"] is True
        logged = (await env.db.recent_audit(SERVER, 1))[0]
        assert logged["action"] == "Application denied" and "Reason: Not in the alliance" in logged["details"]
        assert player.role_ids() == [] and await env.db.get_member(row["id"], player.id) is None
        assert env.guild.channel(WELCOME).sent == []

        # No reason is fine too, and the player may apply again.
        _, app2 = await apply(env, row, player, "Khan")
        assert app2 is not None and app2["id"] != app["id"]
        modal = DenyModal(app2["id"])
        modal.reason._value = ""
        await modal.on_submit(env.interaction(officer))
        assert (await env.db.get_application(app2["id"]))["reason"] is None

    run(go())


def test_one_guild_per_game_moves_player():
    async def go():
        env = await Env().start()
        snow = await setup_guild(env)
        ice = await setup_guild(env, "ICE", roles=(11, 21, 31), channels=(50, 51, 52))
        other_game = await setup_guild(env, "Rebels", roles=(12, 22, 32), channels=(60, 61, 62), game="Other")
        admin = env.admin
        player = FakeMember(env.guild, 300)

        for row in (snow, other_game):
            _, app = await apply(env, row, player, "Kirk")
            await ApproveButton(app["id"]).callback(env.interaction(admin))
        assert player.role_ids() == [10, 12]

        # Applying to a second STFC guild is allowed, and the officers are told about the move.
        _, app = await apply(env, ice, player, "Kirk")
        note = env.guild.channel(50).sent[0][1]["embed"].fields[-1]
        assert note.name == "Note" and "SNOW" in note.value
        await ApproveButton(app["id"]).callback(env.interaction(admin))

        assert player.role_ids() == [11, 12]  # SNOW role gone, other game untouched
        assert await env.db.get_member(snow["id"], player.id) is None
        assert await env.db.get_member(ice["id"], player.id) is not None
        assert await env.db.get_member(other_game["id"], player.id) is not None
        assert "removed from **SNOW**" in env.guild.channel(OFFICERS).sent[-1][0]

    run(go())


def test_leave_and_withdraw():
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        player = FakeMember(env.guild, 300)

        # Nothing to leave.
        i = env.interaction(player)
        await LeaveButton(row["id"]).callback(i)
        assert "not in" in said(i)

        # Pending application: Leave offers to withdraw it.
        _, app = await apply(env, row, player, "Kirk")
        i = env.interaction(player)
        await LeaveButton(row["id"]).callback(i)
        view = i.response.send_message.call_args.kwargs["view"]
        assert isinstance(view, ConfirmLeave) and view.kind == "withdraw"
        i = env.interaction(player)
        await view.confirm.callback(i)
        assert (await env.db.get_application(app["id"]))["status"] == "withdrawn"
        message = env.guild.channel(APPS).messages[app["message_id"]]
        message.delete.assert_awaited_once()
        # An officer clicking the stale button afterwards is told it's handled.
        i = env.interaction(env.admin)
        await ApproveButton(app["id"]).callback(i)
        assert "already withdrawn" in said(i)
        assert player.role_ids() == []

        # Member: Leave removes the role and roster entry and tells the officers.
        _, app = await apply(env, row, player, "Kirk")
        await ApproveButton(app["id"]).callback(env.interaction(env.admin))
        i = env.interaction(player)
        await LeaveButton(row["id"]).callback(i)
        view = i.response.send_message.call_args.kwargs["view"]
        assert view.kind == "leave"
        await view.confirm.callback(env.interaction(player))
        assert player.role_ids() == [] and await env.db.get_member(row["id"], player.id) is None
        assert "left **SNOW**" in env.guild.channel(OFFICERS).sent[-1][0]

    run(go())


def test_join_guards():
    async def go():
        env = await Env().start()
        player = FakeMember(env.guild, 300)

        # No applications channel yet.
        bare = await setup_guild(env, "BARE", roles=(13, 23, 33), channels=None)
        i, _ = await apply(env, bare, player, "Kirk")
        assert "isn't accepting applications" in said(i)

        # The officers' channel can't be posted to: nothing is left half-created.
        row = await setup_guild(env)
        env.guild.channel(APPS).fail = True
        i, app = await apply(env, row, player, "Kirk")
        assert "couldn't post your application" in said(i) and app is None
        env.guild.channel(APPS).fail = False

        # Applicant left the server before a decision.
        _, app = await apply(env, row, player, "Kirk")
        del env.guild.members[player.id]
        i = env.interaction(env.admin)
        await ApproveButton(app["id"]).callback(i)
        assert (await env.db.get_application(app["id"]))["status"] == "withdrawn"
        assert "left the server" in said(i)
        env.guild.channel(APPS).messages[app["message_id"]].delete.assert_awaited_once()

        # Deleted guild: old panel buttons answer politely.
        await env.db.remove_guild(row["id"])
        i = env.interaction(FakeMember(env.guild, 303))
        await JoinButton(row["id"]).callback(i)
        assert "no longer exists" in said(i)

    run(go())


def test_swgoh_form_and_ally_code():
    async def go():
        env = await Env().start()
        row = await setup_guild(env, "Rogue", game="SWGOH")
        player = FakeMember(env.guild, 300)
        i, app = await apply(env, row, player, "Wedge", "12345")
        assert "9 digits" in said(i) and app is None
        _, app = await apply(env, row, player, "Wedge", "123-456-789")
        assert [d["value"] for d in json.loads(app["details"])] == ["Wedge", "123456789"]
        await ApproveButton(app["id"]).callback(env.interaction(env.admin))
        member = await env.db.get_member(row["id"], player.id)
        assert member["ingame_name"] == "Wedge" and json.loads(member["extra"]) == {"ally_code": "123456789"}

    run(go())


def test_panel_post_and_replace():
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        guilds = Guilds(env.bot)
        first, second = env.guild.channel(70), env.guild.channel(71)
        i = env.interaction(env.admin)
        await guilds.panel.callback(guilds, i, "SNOW", first)
        _, kwargs = first.sent[0]
        assert [c.custom_id for c in kwargs["view"].children] == [f"rb:join:{row['id']}", f"rb:leave:{row['id']}"]
        assert kwargs["view"].timeout is None
        old_id = (await env.db.get_guild(SERVER, "SNOW"))["panel_message_id"]
        await guilds.panel.callback(guilds, env.interaction(env.admin), "SNOW", second)
        first.messages[old_id].delete.assert_awaited_once()  # only one panel per guild
        assert (await env.db.get_guild(SERVER, "SNOW"))["panel_channel_id"] == 71

    run(go())


def test_reminder_once_after_48_hours():
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        env.bot.get_guild = lambda id: env.guild
        cog = Applications(env.bot)
        old, fresh, decided = (FakeMember(env.guild, n) for n in (300, 301, 302))
        apps = {}
        for p in (old, fresh, decided):
            _, apps[p.id] = await apply(env, row, p, f"P{p.id}")
        long_ago = (datetime.now(timezone.utc) - timedelta(hours=49)).isoformat(timespec="seconds")
        for p in (old, decided):
            await env.db._run("UPDATE applications SET created_at = ? WHERE id = ?", (long_ago, apps[p.id]["id"]))
        await env.db.decide_application(apps[302]["id"], "denied", 1)

        assert await cog.send_due_reminders() == 1
        reply = env.guild.channel(APPS).messages[apps[300]["message_id"]].reply
        text = reply.call_args.args[0]
        assert "<@&20>" in text and "<@300>" in text
        assert reply.call_args.kwargs["allowed_mentions"].roles is True
        assert await cog.send_due_reminders() == 0  # never twice

    run(go())


def test_buttons_survive_restart():
    """After a restart the bot rebuilds each button from its custom_id alone."""
    async def go():
        from bot.main import Config, RoleBot

        bot = RoleBot(Config(token="x", db_path=":memory:"))
        await bot.load_all()
        registered = {cls.__name__ for cls in bot._connection._view_store._dynamic_items.values()}
        assert registered == {"JoinButton", "LeaveButton", "ApproveButton", "DenyButton"}
        for cls, cid, attr in [(JoinButton, "rb:join:7", "guild_id"), (ApproveButton, "rb:approve:12", "app_id")]:
            match = cls.__discord_ui_compiled_template__.fullmatch(cid)
            item = await cls.from_custom_id(None, None, match)
            assert getattr(item, attr) == int(cid.rsplit(":", 1)[1]) and item.custom_id == cid
        await bot.close()

    run(go())
