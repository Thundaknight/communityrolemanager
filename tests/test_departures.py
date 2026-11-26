"""The daily check's second half: snapshot the in-game roster, report who joined and who left the game guild."""
import copy

import aiosqlite
import discord
import pytest

from bot import checkers
from bot.cogs.players import Players
from bot.cogs.rostercheck import RosterCheck
from bot.db import MIGRATIONS, Database

from .test_phase1 import SERVER, Env, FakeMember, run
from .test_phase2 import OFFICERS, setup_guild
from .test_phase4 import LINK as STFC_LINK, PLAYERS, Site, make_page, player
from .test_phase6 import LINK, ROSTER, FakeBattleNet


def member(name, surname, level=40, rank=3):
    return {"character": {"name": name, "surname": surname, "slug": f"{name}-{surname}".lower(), "level": level}, "rank": rank}


@pytest.fixture(autouse=True)
def bnet(monkeypatch):
    fake = FakeBattleNet()
    fake.body = copy.deepcopy(ROSTER)
    checkers.clear_cache()
    monkeypatch.setattr(checkers.CHECKERS["wowforever"], "_client", fake)
    yield fake
    checkers.clear_cache()


async def start(env):
    await env.db.add_game(SERVER, "WoW Forever", "wowforever")
    row = await setup_guild(env, "Wardens", game="WoW Forever")
    await env.db.update_guild(row["id"], ingame_link=LINK)
    env.bot.guilds = [env.guild]
    # Jaina Proudmoore is registered; Thunder Starlord and Thunder Bluff are not in Discord at all.
    players = Players(env.bot)
    await players.addplayer.callback(players, env.interaction(env.admin), "Jaina", "Wardens", FakeMember(env.guild, 301), "Proudmoore")
    return await env.db.get_guild(SERVER, "Wardens"), RosterCheck(env.bot)


def left_posts(env):
    texts = [text for text, _ in env.guild.channel(OFFICERS).sent]
    return [t for t in texts if t.startswith("**Daily guild changes")]


def test_first_run_only_takes_a_baseline(bnet):
    async def go():
        env = await Env().start()
        row, cog = await start(env)
        assert await env.db.get_snapshot(row["id"]) is None
        await cog.run_all()
        assert left_posts(env) == []
        snap = await env.db.get_snapshot(row["id"])
        assert snap["link"] == LINK and "Jaina" in snap["entries"] and "Thunder" in snap["entries"]

    run(go())


def test_reports_joins_and_leaves_registered_or_not(bnet):
    async def go():
        env = await Env().start()
        row, cog = await start(env)
        await cog.run_all()                       # baseline: Thunder Starlord, Jaina Proudmoore, Thunder Bluff

        bnet.body["members"] = [bnet.body["members"][0]]   # Jaina and Thunder Bluff left
        bnet.body["members"].append(member("Arthas", "Menethil", level=21))  # a new arrival
        await cog.run_all()
        posts = left_posts(env)
        assert len(posts) == 1
        text = posts[0]
        assert "Daily guild changes: Wardens" in text
        assert "**New in the guild in game (1)**\n- Arthas Menethil (level 21), not registered here" in text
        assert "**No longer in the guild in game (2)**" in text
        assert "- Jaina Proudmoore (level 44), <@301>" in text            # registered: names the Discord user
        assert "- Thunder Bluff (level 12), not registered here" in text  # not in Discord: still listed
        assert "Thunder Starlord" not in text

        await cog.run_all()                       # the snapshot moved on, so nothing is repeated
        assert len(left_posts(env)) == 1

    run(go())


def test_alts_are_named_as_alts(bnet):
    async def go():
        env = await Env().start()
        row, cog = await start(env)
        await env.db.add_alt(SERVER, row["id"], 301, "Thunder Bluff", {}, 1)
        await cog.run_all()
        bnet.body["members"] = [bnet.body["members"][0]]
        await cog.run_all()
        assert "- Thunder Bluff (level 12), alt of <@301>" in left_posts(env)[0]

    run(go())


def test_bad_answers_never_look_like_everyone_leaving(bnet):
    async def go():
        env = await Env().start()
        row, cog = await start(env)
        await cog.run_all()
        before = (await env.db.get_snapshot(row["id"]))["entries"]

        bnet.body["members"] = []                 # empty list: treated as a bad lookup
        await cog.run_all()
        bnet.status = 500                         # API failure
        await cog.run_all()
        assert left_posts(env) == []
        assert (await env.db.get_snapshot(row["id"]))["entries"] == before

        # More than half gone is still reported, with a warning (needs 10+ in the old snapshot).
        bnet.status = 200
        bnet.body["members"] = [member(f"Hero{n}", "Test") for n in range(12)]
        await cog.run_all()
        bnet.body["members"] = bnet.body["members"][:4]
        await cog.run_all()
        assert "Over half the roster" in left_posts(env)[-1]

    run(go())


def test_relinking_starts_a_fresh_baseline(bnet):
    async def go():
        env = await Env().start()
        row, cog = await start(env)
        await cog.run_all()
        bnet.body["members"] = [member("Other", "Guild")]
        await env.db.update_guild(row["id"], ingame_link="eu:other-guild")
        bnet_get = bnet.get

        async def get(region, path):
            return await bnet_get(region, "/data/wow/guild/frost-wardens/roster")
        bnet.get = get
        await cog.run_all()
        assert left_posts(env) == []
        assert (await env.db.get_snapshot(row["id"]))["link"] == "eu:other-guild"

    run(go())


def test_respects_the_daily_switch_and_other_games(bnet):
    async def go():
        env = await Env().start()
        row, cog = await start(env)
        await env.db.update_guild(row["id"], daily_check_enabled=0)
        await cog.run_all()
        assert await env.db.get_snapshot(row["id"]) is None   # switched off: no snapshot either

        # A guild whose game has no in-game check is left alone.
        other = await setup_guild(env, "SNOW", roles=(11, 21, 31), channels=(50, 51, 52), game="Other")
        await cog.run_all()
        assert await env.db.get_snapshot(other["id"]) is None

    run(go())


def test_failed_post_keeps_the_old_snapshot(bnet, monkeypatch):
    async def go():
        env = await Env().start()
        row, cog = await start(env)
        await cog.run_all()
        old = (await env.db.get_snapshot(row["id"]))["entries"]
        bnet.body["members"] = [bnet.body["members"][0]]

        channel = env.guild.channel(OFFICERS)
        channel.fail = True
        await cog.run_all()
        assert (await env.db.get_snapshot(row["id"]))["entries"] == old   # tomorrow reports them again

        channel.fail = False
        await cog.run_all()
        assert len(left_posts(env)) == 1

    run(go())


def test_upgrade_from_v7_adds_snapshots(tmp_path):
    async def go():
        path = str(tmp_path / "bot.db")
        conn = await aiosqlite.connect(path)
        for n in range(1, 8):
            await conn.executescript(MIGRATIONS[n])
        await conn.execute("PRAGMA user_version = 7")
        await conn.commit()
        await conn.close()
        db = await Database.open(path)
        tables = {r[0] for r in await db._all("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "roster_snapshots" in tables
        await db.close()

    run(go())


def test_arrivals_alone_are_reported(bnet):
    async def go():
        env = await Env().start()
        row, cog = await start(env)
        await cog.run_all()
        bnet.body["members"].append(member("Sylvanas", "Windrunner", level=10))
        await cog.run_all()
        text = left_posts(env)[0]
        assert "New in the guild in game (1)" in text and "No longer" not in text
        await cog.run_all()
        assert len(left_posts(env)) == 1

    run(go())


def test_stfc_guilds_get_the_same_report(monkeypatch):
    async def go():
        env = await Env().start()
        row = await setup_guild(env)              # SNOW, STFC
        await env.db.update_guild(row["id"], ingame_link=STFC_LINK)
        env.bot.guilds = [env.guild]
        cog, players = RosterCheck(env.bot), Players(env.bot)
        await players.addplayer.callback(players, env.interaction(env.admin), "[SNOW]StarlordThunder", "SNOW", FakeMember(env.guild, 300), None)
        site = Site()
        checkers.clear_cache()
        monkeypatch.setattr(checkers.CHECKERS["stfc"], "_sources", [site])

        await cog.run_all()                       # baseline
        assert left_posts(env) == []

        # Wanderer and LBoogie0823 leave, a new player joins.
        site.html = make_page([PLAYERS[0], PLAYERS[2], player("NewRecruit", "Agent", 12)])
        await cog.run_all()
        text = left_posts(env)[0]
        assert "Daily guild changes: SNOW" in text
        assert "- NewRecruit (level 12), not registered here" in text
        assert "No longer in the guild in game (2)" in text
        assert "- LBoogie0823 (level 46), not registered here" in text and "- Wanderer (level 30)" in text
        assert "StarlordThunder" not in text
        checkers.clear_cache()

    run(go())


def test_roster_and_rostercheck_post_publicly(bnet):
    from unittest.mock import AsyncMock, MagicMock

    from bot.cogs.players import PAGE_SIZE, RosterView

    async def go():
        env = await Env().start()
        row, cog = await start(env)
        players = Players(env.bot)

        i = env.interaction(env.admin)
        await players.roster.callback(players, i, "Wardens")
        assert i.response.send_message.call_args.kwargs.get("ephemeral") in (None, False)

        i = env.interaction(env.admin)
        await cog.rostercheck.callback(cog, i, "Wardens")
        assert not i.response.defer.call_args.kwargs.get("ephemeral")
        assert not i.followup.send.call_args.kwargs.get("ephemeral")

        # Still restricted: outsiders and ordinary players are refused (privately, by the error handler);
        # officers of this guild are allowed.
        from bot.common import BotError
        from bot.db import OFFICER

        outsider = FakeMember(env.guild, 399)
        for command in (players.roster, cog.rostercheck):
            i = env.interaction(outsider)
            with pytest.raises(BotError, match="Only officers"):
                await command.callback(command.binding, i, "Wardens")
            assert not i.response.defer.called and not i.response.send_message.called
        officer = FakeMember(env.guild, 200)
        await env.db.set_officer(SERVER, row["id"], officer.id, OFFICER, 1)
        for command in (players.roster, cog.rostercheck):
            await command.callback(command.binding, env.interaction(officer), "Wardens")

        # Anyone can read the public roster, but only the person who ran it can turn its pages.
        view = RosterView("x", [f"line {n}" for n in range(PAGE_SIZE + 1)], owner_id=env.admin.id)
        other, owner = MagicMock(), MagicMock()
        other.user.id, owner.user.id = 999, env.admin.id
        other.response.send_message = AsyncMock()
        assert await view.interaction_check(other) is False
        assert other.response.send_message.call_args.kwargs["ephemeral"] is True
        assert await view.interaction_check(owner) is True

    run(go())


def test_rostercheck_lists_every_unregistered_name_with_pages(bnet):
    from bot.cogs.players import RosterView

    async def go():
        env = await Env().start()
        row, cog = await start(env)
        bnet.body["members"] = [member(f"Hero{n:03d}", "Test") for n in range(75)]
        i = env.interaction(env.admin)
        await cog.rostercheck.callback(cog, i, "Wardens")
        kwargs = i.followup.send.call_args.kwargs
        text = i.followup.send.call_args.args[0]
        assert "not registered here:** 75 (full list below)" in text and "Hero000" not in text
        view = kwargs["view"]
        assert isinstance(view, RosterView) and view.pages == 3 and view.owner_id == env.admin.id
        assert kwargs["embed"].description.split("\n")[0] == "- Hero000 Test"
        assert "75 player(s) · page 1 of 3" == kwargs["embed"].footer.text

        # A short list fits on one page: no buttons.
        bnet.body["members"] = [member(f"Hero{n:03d}", "Test") for n in range(5)]
        checkers.clear_cache()
        i = env.interaction(env.admin)
        await cog.rostercheck.callback(cog, i, "Wardens")
        assert i.followup.send.call_args.kwargs["view"] is discord.utils.MISSING

    run(go())


def test_departures_say_how_long_they_were_in_the_guild(bnet, monkeypatch):
    import datetime

    from bot.cogs import rostercheck

    day = {"now": datetime.date(2026, 11, 1)}
    monkeypatch.setattr(rostercheck, "_today", lambda: day["now"])

    async def go():
        env = await Env().start()
        row, cog = await start(env)
        await cog.run_all()                                   # 11-01: baseline, three characters already there

        day["now"] = datetime.date(2026, 11, 11)
        bnet.body["members"].append(member("Arthas", "Menethil", level=21))
        await cog.run_all()                                   # 11-11: Arthas joins (we saw it happen)

        day["now"] = datetime.date(2026, 11, 14)
        bnet.body["members"].append(member("Sylvanas", "Windrunner", level=10))
        await cog.run_all()                                   # 11-14: Sylvanas joins

        day["now"] = datetime.date(2026, 11, 14)
        bnet.body["members"] = [m for m in bnet.body["members"] if m["character"]["name"] not in ("Jaina", "Arthas", "Sylvanas")]
        await cog.run_all()                                   # same day: Sylvanas left within hours
        day["now"] = datetime.date(2026, 11, 21)
        await cog.run_all()                                   # nothing new; the earlier report was the same day

        posts = left_posts(env)
        # 11-14 run (Sylvanas joined): arrival only. Then the departures report.
        leave = [t for t in posts if "No longer in the guild" in t][0]
        assert "- Jaina Proudmoore (level 44), <@301>, in the guild at least 13 days (tracked since 2026-11-01)" in leave
        assert "- Arthas Menethil (level 21), not registered here, in the guild 3 days" in leave
        assert "- Sylvanas Windrunner (level 10), not registered here, in the guild under a day" in leave

    run(go())


def test_tenure_text_wording():
    import datetime

    from bot.cogs.rostercheck import tenure_text

    today = datetime.date(2026, 12, 1)
    assert tenure_text({"first_seen": "2026-11-30", "joined_seen": True}, today) == "in the guild 1 day"
    assert tenure_text({"first_seen": "2026-09-01", "joined_seen": True}, today) == "in the guild 3 months"
    assert tenure_text({"first_seen": "2026-11-20"}, today) == "in the guild at least 11 days (tracked since 2026-11-20)"
    assert tenure_text({}, today) == ""


def test_lookup_baseline_follows_the_daily_check_rules(bnet):
    from bot.tenure import guild_tenure

    async def go():
        env = await Env().start()
        row, cog = await start(env)
        await env.db.update_guild(row["id"], daily_check_enabled=0)
        assert await guild_tenure(env.db, row["id"], "Jaina Proudmoore") == ""
        assert await env.db.get_snapshot(row["id"]) is None          # switched off: no snapshot

        await env.db.update_guild(row["id"], daily_check_enabled=1)
        assert (await guild_tenure(env.db, row["id"], "Jaina Proudmoore")).startswith("since tracking began")
        assert await guild_tenure(env.db, row["id"], "Nobody Here") == ""   # not in the guild: nothing

        other = await setup_guild(env, "SNOW", roles=(11, 21, 31), channels=(50, 51, 52), game="Other")
        assert await guild_tenure(env.db, other["id"], "Anyone") == ""
        assert await env.db.get_snapshot(other["id"]) is None        # game without tracking

    run(go())


def test_swgoh_guilds_report_joins_and_leaves_with_owners_by_ally_code(monkeypatch):
    import copy

    from bot.cogs.applications import ApproveButton
    from bot.checkers.swgoh import SwgohChecker

    from .test_phase2 import APPS, apply
    from .test_phase5 import GUILD_ID, MEMBERS, Comlink

    async def go():
        env = await Env().start()
        row = await setup_guild(env, "Rogue", game="SWGOH")
        await env.db.update_guild(row["id"], ingame_link=GUILD_ID)
        env.bot.guilds = [env.guild]
        fake = Comlink()
        members = copy.deepcopy(MEMBERS)
        base = fake.__call__

        async def post(path, payload):
            out = await base(path, payload)
            if path == "/guild" and out is not None:
                out = dict(out, member=members)
            return out
        checker = checkers.CHECKERS["swgoh"]
        checkers.clear_cache()
        monkeypatch.setattr(checker, "_post", post)
        monkeypatch.setattr(checker, "_player_ids", {})
        monkeypatch.setattr(checker, "_retry_delay", 0)
        cog = RosterCheck(env.bot)

        # Kidori registers under a nickname, with an ally code: the ally code is what ties them to Discord.
        kidori = FakeMember(env.guild, 300)
        _, app = await apply(env, await env.db.get_guild(SERVER, "Rogue"), kidori, "Kid", "596-966-614")
        await ApproveButton(app["id"]).callback(env.interaction(env.admin))

        await cog.run_all()                                   # baseline, silent
        assert left_posts(env) == []

        members[:] = [m for m in members if m["playerName"] != "Kidori"]   # Kidori leaves the game guild
        members.append({"playerId": "eeeeeeeeeeeeeeeeeeeeee", "playerName": "Leia", "playerLevel": 80,
                        "memberLevel": 2, "galacticPower": "3000000"})
        checkers.clear_cache()
        await cog.run_all()
        texts = [t for t, _ in env.guild.channel(OFFICERS).sent if t.startswith("**Daily guild changes")]
        assert len(texts) == 1
        assert "**New in the guild in game (1)**\n- Leia (level 80), not registered here" in texts[0]
        assert "- Kidori (level 85), <@300>, in the guild since tracking began" in texts[0]   # owner found by ally code

    run(go())
