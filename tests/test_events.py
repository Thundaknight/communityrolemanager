"""/event: create, start, refresh, status, end and cancel. Battle.net is faked."""
import json

import pytest

from bot import checkers
from bot.checkers import RosterEntry
from bot.cogs.events import Events
from bot.cogs.guilds import Guilds
from bot.cogs.players import Players
from bot.cogs.settings import ConfigCog
from bot.common import BotError
from bot.events import Gain, board_lines, gains, ranked

from .test_phase1 import SERVER, Env, FakeMember, run
from .test_phase2 import WELCOME, setup_guild

LINK = "eu:frost-wardens"


class FakeBattleNet:
    """chars: slug -> dict(name, surname, level, hk, quests, kills). None for a stat leaves it out."""

    def __init__(self):
        self.chars = {}
        self.calls = []
        self.roster_status = 200
        self.fail = set()   # slugs whose statistics answer 503

    def add(self, name, surname, hk=0, quests=0, kills=0, level=30):
        self.chars[f"{name}-{surname}".lower()] = dict(name=name, surname=surname, level=level, hk=hk, quests=quests, kills=kills)

    def bump(self, slug, **by):
        for k, v in by.items():
            self.chars[slug][k] += v

    async def get(self, region, path):
        self.calls.append(path)
        if path == "/data/wow/guild/frost-wardens/roster":
            if self.roster_status != 200:
                return self.roster_status, None
            members = [{"character": {"name": c["name"], "surname": c["surname"], "slug": s, "level": c["level"]}, "rank": 3}
                       for s, c in self.chars.items()]
            return 200, {"guild": {"name": "Frost Wardens"}, "members": members}
        slug = path.split("/")[4]
        c = self.chars.get(slug)
        if c is None:
            return 404, {}
        if slug in self.fail:
            return 503, None
        stats = []
        for name, key in (("Total Honorable Kills", "hk"), ("Quests completed", "quests"), ("Creatures killed", "kills")):
            if c[key]:   # Battle.net leaves out statistics that haven't been earned
                stats.append({"name": name, "quantity": float(c[key])})
        return 200, {"categories": [{"name": "Stuff", "sub_categories": [{"name": "More", "statistics": stats}]}]}


@pytest.fixture(autouse=True)
def bnet(monkeypatch):
    fake = FakeBattleNet()
    checkers.clear_cache()
    monkeypatch.setattr(checkers.CHECKERS["wowforever"], "_client", fake)
    yield fake
    checkers.clear_cache()


async def world():
    env = await Env().start()
    await env.db.add_game(SERVER, "WoW Forever", "wowforever")
    row = await setup_guild(env, "Wardens", game="WoW Forever")
    await env.db.update_guild(row["id"], ingame_link=LINK)
    plus = FakeMember(env.guild, 50)
    await plus.add_roles(env.guild.role(20), env.guild.role(30))
    return env, await env.db.get_guild(SERVER, "Wardens"), Events(env.bot), plus


def posts(env):
    return env.guild.channel(WELCOME).sent


FUTURE = "2099-01-01 12:00"


async def create(cog, env, user, name="Honor Week", track="honorable_kills", reward="500 gold", guild=None, sponsor=None,
                 ends=FUTURE, start_now=False):
    i = env.interaction(user)
    await cog.create.callback(cog, i, name, track, ends, start_now, reward, guild, sponsor)
    return i


def field(embed, start):
    return next(f.value for f in embed.fields if f.name.startswith(start))


# ---- pure rules ------------------------------------------------------------------
def prow(key, name, start, latest):
    return {"char_key": key, "ingame_name": name, "start": json.dumps(start), "latest": json.dumps(latest)}


def test_gains_rank_ties_and_skip_no_progress():
    rows = [
        prow("a-a", "A A", {"quests": 5}, {"quests": 15}),
        prow("b-b", "B B", {}, {"quests": 10}),          # missing at the start = 0
        prow("c-c", "C C", {"quests": 3}, {"quests": 7}),
        prow("d-d", "D D", {"quests": 3}, {"quests": 3}),   # no progress: not ranked
    ]
    board = gains(rows, "quests", {"b b": (9, True)})
    assert [(g.name, g.gain) for g in board] == [("A A", 10), ("B B", 10), ("C C", 4)]
    assert board[1].user_id == 9 and board[1].is_alt
    assert [r for r, _ in ranked(board)] == [1, 1, 3]


def test_board_is_top_five_plus_the_viewers_own_characters():
    board = [Gain(f"k{i}", f"P{i}", 100 - i, user_id=7 if i in (6, 9) else None) for i in range(10)]
    lines = board_lines(board, "honorable_kills", user_id=7)
    assert len(lines) == 5 + 1 + 1 + 1 + 1
    assert lines[0].startswith("🥇 **P0**") and lines[0].endswith("+100 honorable kills")
    assert lines[3].startswith("**#4**")
    assert lines[5] == "⋮" and lines[6].startswith("**#7** **P6** (<@7>)")
    assert lines[7] == "⋮" and lines[8].startswith("**#10** **P9**")
    assert len(board_lines(board, "honorable_kills", user_id=None)) == 5
    # Right below the top five: no gap marker.
    board[5].user_id = 8
    assert board_lines(board, "quests", user_id=8)[5].startswith("**#6**")


def test_event_stats_reads_the_three_statistics_and_missing_ones_are_zero(bnet):
    async def go():
        bnet.add("Ann", "Climber", hk=4, quests=0, kills=12)
        stats = await checkers.CHECKERS["wowforever"].event_stats(LINK, RosterEntry("Ann Climber", key="ann-climber"))
        assert stats == {"honorable_kills": 4, "quests": 0, "creature_kills": 12}
    run(go())


# ---- create -------------------------------------------------------------------------
def test_create_rules(bnet):
    async def go():
        env, row, cog, plus = await world()
        officer = FakeMember(env.guild, 51)
        await officer.add_roles(env.guild.role(20))
        with pytest.raises(BotError, match="Only admins and Officer\\+"):
            await create(cog, env, officer)
        await create(cog, env, plus)   # the only guild they run, so no guild option needed
        ev = await env.db.find_open_event(SERVER, "honor week")
        assert ev["status"] == "created" and ev["reward"] == "500 gold" and json.loads(ev["stats"]) == ["honorable_kills"]
        with pytest.raises(BotError, match="already an event"):
            await create(cog, env, env.admin, name="HONOR WEEK")
        await create(cog, env, env.admin, name="Grind", track="all", reward=None)
        assert json.loads((await env.db.find_open_event(SERVER, "Grind"))["stats"]) == ["honorable_kills", "quests", "creature_kills"]
        # Another guild without a welcome channel or link can't host one; a non-WoW guild never can.
        await setup_guild(env, "Bare", game="WoW Forever", roles=(11, 21, 31), channels=())
        with pytest.raises(BotError, match="isn't linked"):
            await create(cog, env, env.admin, name="X", guild="Bare (WoW Forever)")
        await env.db.update_guild((await env.db.get_guild(SERVER, "Bare"))["id"], ingame_link=LINK)
        with pytest.raises(BotError, match="no welcome channel"):
            await create(cog, env, env.admin, name="X", guild="Bare (WoW Forever)")
        with pytest.raises(BotError, match="Pick the guild"):
            await create(cog, env, env.admin, name="X")   # admin can run both WoW guilds
        await setup_guild(env, "Fleet", game="STFC", roles=(12, 22, 32))
        with pytest.raises(BotError, match="isn't a WoW: Forever guild"):
            await create(cog, env, env.admin, name="X", guild="Fleet (STFC)")
    run(go())


# ---- full run -----------------------------------------------------------------------------
def test_start_refresh_status_end(bnet):
    async def go():
        bnet.add("Ann", "Climber", hk=100, quests=50, kills=1000)
        bnet.add("Bob", "Brawler", hk=10)
        bnet.add("Cat", "Quiet", hk=5)
        env, row, cog, plus = await world()
        players = Players(env.bot)
        ann = FakeMember(env.guild, 300)
        await players.addplayer.callback(players, env.interaction(env.admin), "Ann", "Wardens", ann, "Climber")
        await create(cog, env, plus)
        with pytest.raises(BotError, match="hasn't started yet"):
            await cog.status.callback(cog, env.interaction(ann), "Honor Week")

        i = env.interaction(plus)
        await cog.start.callback(cog, i, "Honor Week")
        assert "tracking 3 character(s)" in i.followup.send.call_args.args[0]
        (content, kw), = posts(env)
        assert content == "<@&10> 📣 **Honor Week** has started!"
        assert [r.id for r in kw["allowed_mentions"].roles] == [10]
        assert "Honor Week has started" in kw["embed"].title and "500 gold" in kw["embed"].description
        with pytest.raises(BotError, match="already running"):
            await cog.start.callback(cog, env.interaction(plus), "Honor Week")

        # Progress, a newcomer mid-event (counted from when first seen), and a refresh.
        bnet.bump("ann-climber", hk=7)
        bnet.bump("bob-brawler", hk=20)
        bnet.add("Dee", "Late", hk=900)
        assert await cog.refresh_all() == 1
        bnet.bump("dee-late", hk=3)
        assert await cog.refresh_all() == 1

        s = env.interaction(ann)
        await cog.status.callback(cog, s, "Honor Week")
        embed = s.response.send_message.call_args.kwargs["embed"]
        assert "Current Standings" in embed.title
        assert field(embed, "⚔️").splitlines() == [
            "🥇 **Bob Brawler** — +20 honorable kills",
            "🥈 **Ann Climber** (<@300>) — +7 honorable kills",
            "🥉 **Dee Late** — +3 honorable kills",
        ]
        assert s.response.send_message.call_args.kwargs.get("ephemeral") is not True   # public

        bnet.bump("ann-climber", hk=30)
        e = env.interaction(plus)
        await cog.end.callback(cog, e, "Honor Week")
        content, kw = posts(env)[-1]
        assert content == ("🏁 **Honor Week** is over! Congratulations to the winners!\n"
                           "🏆 ⚔️ Most Honorable Kills: <@300> (Ann Climber) with +37 honorable kills")
        assert [u.id for u in kw["allowed_mentions"].users] == [300]
        assert kw["allowed_mentions"].everyone is False and kw["allowed_mentions"].roles is False
        assert "Final Results" in kw["embed"].title
        assert field(kw["embed"], "⚔️").splitlines()[0] == "🥇 **Ann Climber** (<@300>) — +37 honorable kills"
        # Ended: refreshes no longer write, the name is free again, status no longer finds it.
        calls = len(bnet.calls)
        assert await cog.refresh_all() == 0 and len(bnet.calls) == calls
        with pytest.raises(BotError, match="No event called"):
            await cog.status.callback(cog, env.interaction(ann), "Honor Week")
        await create(cog, env, plus)
    run(go())


def test_start_failures_and_end_falls_back_to_last_refresh(bnet):
    async def go():
        bnet.add("Ann", "Climber", quests=10)
        bnet.add("Bob", "Brawler", quests=10)
        env, row, cog, plus = await world()
        await create(cog, env, plus, name="Quest Rush", track="quests")
        bnet.roster_status = 503
        with pytest.raises(BotError, match="has not started"):
            await cog.start.callback(cog, env.interaction(plus), "Quest Rush")
        assert (await env.db.find_open_event(SERVER, "Quest Rush"))["status"] == "created"
        bnet.roster_status = 200
        bnet.fail.add("bob-brawler")
        i = env.interaction(plus)
        await cog.start.callback(cog, i, "Quest Rush")
        assert "1 character(s) couldn't be read yet" in i.followup.send.call_args.args[0]
        bnet.fail.clear()
        bnet.bump("ann-climber", quests=4)
        bnet.bump("bob-brawler", quests=6)     # baseline taken now, so this doesn't count
        await cog.refresh_all()
        bnet.bump("ann-climber", quests=100)
        bnet.roster_status = 503
        e = env.interaction(plus)
        await cog.end.callback(cog, e, "Quest Rush")
        assert "use the last refresh" in e.followup.send.call_args.args[0]
        _, kw = posts(env)[-1]
        assert field(kw["embed"], "📜").splitlines() == ["🥇 **Ann Climber** — +4 quests"]
    run(go())


def test_relinked_guild_is_not_refreshed_and_cancel(bnet):
    async def go():
        bnet.add("Ann", "Climber", kills=1)
        env, row, cog, plus = await world()
        await create(cog, env, plus, name="Cull", track="creature_kills", reward=None)
        await cog.start.callback(cog, env.interaction(plus), "Cull")
        await env.db.update_guild(row["id"], ingame_link="eu:someone-else")
        assert await cog.refresh_all() == 0
        member = FakeMember(env.guild, 77)
        with pytest.raises(BotError, match="Only admins and Officer\\+"):
            await cog.cancel.callback(cog, env.interaction(member), "Cull")
        await cog.cancel.callback(cog, env.interaction(plus), "Cull")
        assert await env.db.find_open_event(SERVER, "Cull") is None
    run(go())


def test_status_follows_the_stats_channel(bnet):
    async def go():
        bnet.add("Ann", "Climber", hk=1)
        env, row, cog, plus = await world()
        await create(cog, env, plus)
        await cog.start.callback(cog, env.interaction(plus), "Honor Week")
        cfg = ConfigCog(env.bot)
        env.guild.channels[77] = env.guild.channel(77)
        await cfg.statschannel.callback(cfg, env.interaction(env.admin), env.guild.channel(77))
        i = env.interaction(plus)
        i.channel_id = 5
        with pytest.raises(BotError, match="/event status` in <#77>"):
            await cog.status.callback(cog, i, "Honor Week")
        i.channel_id = 77
        await cog.status.callback(cog, i, "Honor Week")
        assert "Nobody has gained any yet." in field(i.response.send_message.call_args.kwargs["embed"], "⚔️")
    run(go())


def test_sponsor_is_plain_in_game_name_text_and_rules_are_shown(bnet):
    async def go():
        bnet.add("Ann", "Climber", hk=1)
        env, row, cog, plus = await world()
        await create(cog, env, plus, sponsor="  Goldy   Bags ")
        assert (await env.db.find_open_event(SERVER, "Honor Week"))["sponsor"] == "Goldy Bags"

        await cog.start.callback(cog, env.interaction(plus), "Honor Week")
        (content, kw), = posts(env)
        embed = kw["embed"]
        assert "🤝 **Sponsored by** Goldy Bags" in embed.description
        assert kw["allowed_mentions"].users is False and kw["allowed_mentions"].everyone is False
        assert [r.id for r in kw["allowed_mentions"].roles] == [10]   # only the member role is pinged
        assert embed.fields[-1].name == "📋 Rules" and "level 10" in embed.fields[-1].value and "relog" in embed.fields[-1].value

        s = env.interaction(plus)
        await cog.status.callback(cog, s, "Honor Week")
        status = s.response.send_message.call_args.kwargs["embed"]
        assert "Sponsored by** Goldy Bags" in status.description
        assert status.fields[-1].name == "📋 Rules"

        await cog.end.callback(cog, env.interaction(plus), "Honor Week")
        content, kw = posts(env)[-1]
        assert "Sponsored by** Goldy Bags" in kw["embed"].description
        assert all(f.name != "📋 Rules" for f in kw["embed"].fields)   # rules no longer apply once it's over

        # Markdown and mention-like text in a sponsor name is shown literally.
        await create(cog, env, plus, name="Two", sponsor="*Bold* @everyone")
        ev = await env.db.find_open_event(SERVER, "Two")
        from bot.events import standings_embed
        await env.db.start_event(ev["id"], LINK, {})
        assert "\\*Bold\\* @everyone" in standings_embed(await env.db.get_event(ev["id"]), [], {}).description
    run(go())


def test_results_tag_each_winner_and_name_unregistered_or_absent_ones():
    from bot.events import winners
    ev = {"stats": json.dumps(["honorable_kills", "quests", "creature_kills"])}
    rows = [
        prow("a-a", "Ann Alt", {"honorable_kills": 0, "quests": 0}, {"honorable_kills": 9, "quests": 4}),
        prow("b-b", "Bob B", {"honorable_kills": 0, "quests": 0}, {"honorable_kills": 9, "quests": 1}),
        prow("c-c", "Cat C", {"quests": 0}, {"quests": 4}),
    ]
    owners = {"ann alt": (300, True), "cat c": (301, False)}
    lines, ids = winners(ev, rows, owners, present=lambda i: i != 301)   # 301 has left the server
    assert lines == [
        "⚔️ Most Honorable Kills: <@300> (Ann Alt), **Bob B** with +9 honorable kills",
        "📜 Most Quests Completed: <@300> (Ann Alt), **Cat C** with +4 quests",
    ]   # nobody killed creatures: no line
    assert ids == [300]


# ---- end times ------------------------------------------------------------------------------
from datetime import datetime, timezone

from bot.events import parse_end


def utc_of(local):
    """What a Pacific wall-clock time is in UTC, by the bot's own time zone data (BC's rules can change)."""
    from bot.events import event_zone
    return datetime.fromisoformat(local).replace(tzinfo=event_zone()).astimezone(timezone.utc).isoformat(timespec="seconds")


def test_parse_end_reads_pacific_time_and_refuses_the_past(monkeypatch):
    monkeypatch.delenv("EVENT_TIMEZONE", raising=False)
    now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    assert parse_end("2025-12-10 20:00", datetime(2025, 1, 1, tzinfo=timezone.utc)) == "2025-12-11T04:00:00+00:00"   # PST then
    assert parse_end("2026-12-10 20:00", now) == utc_of("2026-12-10 20:00")
    assert parse_end("2026-12-10 8:00 pm", now) == utc_of("2026-12-10 20:00")
    assert parse_end(" 2026-12-10   8pm ", now) == utc_of("2026-12-10 20:00")
    assert parse_end("2027-07-01 20:00", now) == "2027-07-02T03:00:00+00:00"        # UTC-7 in summer either way
    with pytest.raises(ValueError, match="couldn't read"):
        parse_end("next friday", now)
    with pytest.raises(ValueError, match="in the future"):
        parse_end("2026-12-03 03:00", now)
    monkeypatch.setenv("EVENT_TIMEZONE", "UTC")
    assert parse_end("2026-12-10 20:00", now) == "2026-12-10T20:00:00+00:00"


def test_create_needs_a_future_end_and_can_start_now(bnet):
    async def go():
        bnet.add("Ann", "Climber", hk=1)
        env, row, cog, plus = await world()
        with pytest.raises(BotError, match="in the future"):
            await create(cog, env, plus, ends="2020-01-01 10:00")
        assert await env.db.find_open_event(SERVER, "Honor Week") is None
        i = await create(cog, env, plus, start_now=True)
        assert i.response.defer.called
        text = i.followup.send.call_args.args[0]
        ends = int(datetime.fromisoformat(utc_of("2099-01-01 12:00")).timestamp())
        assert f"Ends <t:{ends}:f>" in text and "has started, tracking 1 character(s)" in text
        ev = await env.db.find_open_event(SERVER, "Honor Week")
        assert ev["status"] == "running" and ev["ends_at"] == utc_of("2099-01-01 12:00")
        (content, kw), = posts(env)
        assert f"⏰ Ends <t:{ends}:f>" in kw["embed"].description
        # Battle.net down: still created, told to start it later.
        bnet.roster_status = 503
        i = await create(cog, env, plus, name="Later", start_now=True)
        assert "created but not started" in i.followup.send.call_args.args[0]
        assert (await env.db.find_open_event(SERVER, "Later"))["status"] == "created"
    run(go())


def test_events_end_automatically_at_their_end_time(bnet):
    async def go():
        bnet.add("Ann", "Climber", hk=1)
        env, row, cog, plus = await world()
        env.bot.get_guild = lambda gid: env.guild if gid == SERVER else None
        await create(cog, env, plus, start_now=True)
        await create(cog, env, plus, name="Other", start_now=True)
        assert await cog.end_due() == 0
        bnet.bump("ann-climber", hk=5)
        ev = await env.db.find_open_event(SERVER, "Honor Week")
        await env.db.set_event_end(ev["id"], "2020-01-01T00:00:00+00:00")
        assert await cog.end_due() == 1
        content, kw = posts(env)[-1]
        assert content.startswith("🏁 **Honor Week** is over!") and "Final Results" in kw["embed"].title
        assert "+5 honorable kills" in content
        assert (await env.db.get_event(ev["id"]))["status"] == "ended"
        assert await cog.end_due() == 0                       # not ended twice
        assert (await env.db.find_open_event(SERVER, "Other"))["status"] == "running"
    run(go())


def test_edit_changes_the_end_time_and_start_refuses_a_passed_end(bnet):
    async def go():
        bnet.add("Ann", "Climber", hk=1)
        env, row, cog, plus = await world()
        await create(cog, env, plus)
        ev = await env.db.find_open_event(SERVER, "Honor Week")
        await env.db.set_event_end(ev["id"], "2020-01-01T00:00:00+00:00")
        with pytest.raises(BotError, match="end time has passed"):
            await cog.start.callback(cog, env.interaction(plus), "Honor Week")
        member = FakeMember(env.guild, 77)
        with pytest.raises(BotError, match="Only admins and Officer\\+"):
            await cog.edit.callback(cog, env.interaction(member), "Honor Week", "2099-02-01 09:00")
        with pytest.raises(BotError, match="in the future"):
            await cog.edit.callback(cog, env.interaction(plus), "Honor Week", "2020-02-01 09:00")
        i = env.interaction(plus)
        await cog.edit.callback(cog, i, "Honor Week", "2099-02-01 9:00 AM")
        assert "now ends" in i.response.send_message.call_args.args[0]
        assert (await env.db.get_event(ev["id"]))["ends_at"] == utc_of("2099-02-01 09:00")
        await cog.start.callback(cog, env.interaction(plus), "Honor Week")
        assert (await env.db.get_event(ev["id"]))["status"] == "running"
        await cog.edit.callback(cog, env.interaction(env.admin), "Honor Week", "2099-03-01 09:00")   # running: still editable
    run(go())


def test_schema_v14_adds_the_end_time_to_existing_events(tmp_path):
    import sqlite3

    from bot.db import MIGRATIONS, Database
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    for v in range(1, 14):
        conn.executescript(MIGRATIONS[v])
    conn.execute("PRAGMA user_version = 13")
    conn.execute("INSERT INTO games (server_id, name, checker, join_fields, created_at) VALUES (1, 'W', 'wowforever', '[]', 'x')")
    conn.execute("INSERT INTO guilds (server_id, game_id, name, member_role_id, officer_role_id, created_at) VALUES (1, 1, 'G', 2, 3, 'x')")
    conn.execute("INSERT INTO events (server_id, guild_id, name, stats, status, created_by, created_at) VALUES (1, 1, 'Old', '[]', 'running', 5, 'x')")
    conn.commit()
    conn.close()

    async def go():
        db = await Database.open(str(path))
        ev = await db.find_open_event(1, "Old")
        assert ev["ends_at"] is None                         # old events only end by hand
        assert await db.due_events() == []
        await db.close()
    run(go())
