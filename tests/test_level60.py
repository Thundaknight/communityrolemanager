"""Level-60 announcements, the Hall of Fewest Deaths, and /deathboard.

Battle.net is faked: a mutable roster plus per-character level and statistics.
"""
import json
import random

import pytest

from bot import checkers
from bot.checkers import Roster, RosterEntry
from bot.checkers.wowforever import LevelRecord, parse_deaths
from bot.cogs.alts import Alts
from bot.cogs.guilds import Guilds
from bot.cogs.level60 import Level60
from bot.cogs.player import PlayerStats
from bot.cogs.players import Players
from bot.cogs.settings import ConfigCog
from bot.common import BotError
from bot.level60 import (
    FLAVOR, board_lines, build_announcement, deathboard_lines, find_new_sixties, flavor_line, levels_of,
    questboard_summary, quest_standing_text, honor_standing_text, honorboard_summary, standing_text, tier,
)

from .test_phase1 import SERVER, Env, FakeMember, run
from .test_phase2 import WELCOME, setup_guild

LINK = "eu:frost-wardens"


def stats_body(total, bg=0, quests=500, hk=100):
    cats = [
        {"name": "Deaths", "statistics": [{"id": 1, "name": "Total deaths", "quantity": float(total)}]},
        {"name": "Quests", "statistics": [{"id": 2, "name": "Quests completed", "quantity": float(quests)}]},
        {"name": "Kills", "sub_categories": [
            {"name": "Honorable Kills", "statistics": [{"id": 4, "name": "Total Honorable Kills", "quantity": float(hk)}]}]},
    ]
    if bg is not None:
        cats.append({"name": "Battlegrounds", "sub_categories": [
            {"name": "Warsong Gulch", "statistics": [{"id": 3, "name": "Deaths in Warsong Gulch", "quantity": float(bg)}]}]})
    return {"categories": cats}


class FakeBattleNet:
    """chars: slug -> dict(level, deaths, bg, quests). Roster is built from it."""

    def __init__(self):
        self.chars = {}
        self.calls = []
        self.fail_stats = set()   # slugs whose statistics answer HTTP 503
        self.roster_status = 200

    def add(self, name, surname, level, deaths=10, bg=0, quests=500, hk=100):
        self.chars[f"{name}-{surname}".lower()] = dict(name=name, surname=surname, level=level, deaths=deaths, bg=bg, quests=quests, hk=hk)

    async def get(self, region, path):
        self.calls.append(path)
        if path == "/data/wow/guild/frost-wardens/roster":
            if self.roster_status != 200:
                return self.roster_status, None
            members = [
                {"character": {"name": c["name"], "surname": c["surname"], "slug": slug, "id": 1, "level": c["level"]}, "rank": 3}
                for slug, c in self.chars.items()
            ]
            return 200, {"guild": {"name": "Frost Wardens", "id": 42}, "members": members}
        parts = path.split("/")
        slug, rest = parts[4], "/".join(parts[5:])
        c = self.chars.get(slug)
        if c is None:
            return 404, {}
        if rest == "":
            return 200, {
                "name": c["name"], "surname": c["surname"], "level": c["level"],
                "race": {"name": "Undead"}, "faction": {"type": "HORDE", "name": "Horde"},
                "character_class": {"name": "Priest"},
            }
        if rest == "achievements/statistics":
            if slug in self.fail_stats:
                return 503, None
            return 200, stats_body(c["deaths"], c["bg"], c["quests"], c["hk"])
        return 404, {}


@pytest.fixture(autouse=True)
def bnet(monkeypatch):
    monkeypatch.setattr("bot.cogs.level60.PAUSE_SECONDS", 0)
    fake = FakeBattleNet()
    checkers.clear_cache()
    monkeypatch.setattr(checkers.CHECKERS["wowforever"], "_client", fake)
    yield fake
    checkers.clear_cache()


async def world(bnet):
    env = await Env().start()
    await env.db.add_game(SERVER, "WoW Forever", "wowforever")
    row = await setup_guild(env, "Wardens", game="WoW Forever")
    await env.db.update_guild(row["id"], ingame_link=LINK)
    env.bot.guilds = [env.guild]
    return env, await env.db.get_guild(SERVER, "Wardens"), Level60(env.bot)


def rng():
    return random.Random(1)


def posts(env):
    return env.guild.channel(WELCOME).sent


def embed_text(embed):
    return "\n".join([embed.title or "", embed.description or ""] + [f"{f.name}\n{f.value}" for f in embed.fields] + [embed.footer.text or ""])


class Row(dict):
    """A board row that also answers like a sqlite row."""


def board_row(name, deaths, is_alt=False, bg_known=True, quests=300, uid=None, hk=100, **info):
    return Row(id=sum(map(ord, name)), honorable_kills=hk, ingame_name=name, deaths=deaths, is_alt=int(is_alt), bg_known=int(bg_known), quests=quests,
               user_id=uid, info=json.dumps({"race": "Undead", "class": "Priest", "faction": "Horde", **info}))


# ---- pure rules -------------------------------------------------------------------
def test_tiers_follow_rank_and_board_size():
    assert tier(1, 1) == "first" and tier(1, 20) == "first"
    assert tier(2, 2) == "podium" and tier(3, 3) == "podium" and tier(3, 20) == "podium"
    assert tier(4, 4) == "last"                       # last place only counts from four ranked players
    assert tier(3, 3) == "podium"                     # a three-player board has no last place
    assert tier(5, 9) == "mid" and tier(9, 9) == "last"


def test_flavor_fills_in_the_death_count():
    last = flavor_line(9, 9, 212, random.Random(0))
    assert "212" in last and "{" not in last and "💀" in last
    assert "Died 1 time and" in flavor_line(5, 5, 1, _Pick(0, "last"))
    assert flavor_line(1, 5, 3, _Pick(0)) == "A new record! Untouchable. 👑"
    assert flavor_line(2, 5, 3, _Pick(0)) == "On the podium, with the leaders in sight."
    assert flavor_line(4, 9, 3, _Pick(0)) == "Respectable. The graveyard knows you well."
    assert flavor_line(9, 9, 212, _Pick(0)) == "Died 212 times and still made it. That's dedication. 💀"


class _Pick:
    """A stand-in random source that always takes the first line of a tier."""

    def __init__(self, index, _unused=None):
        self.index = index

    def choice(self, items):
        return items[self.index]


def test_only_characters_seen_below_60_count_as_new_sixties():
    roster = Roster("g", None, [
        RosterEntry("Ann One", key="ann-one", level=60),     # was 59 -> new 60
        RosterEntry("Bob Two", key="bob-two", level=60),     # was already 60
        RosterEntry("Cy Three", key="cy-three", level=60),   # not seen before (joined, or tracking began at 60)
        RosterEntry("Di Four", key="di-four", level=59),     # still climbing
    ])
    previous = {"ann-one": 59, "bob-two": 60, "di-four": 58}
    assert [e.name for e in find_new_sixties(previous, roster)] == ["Ann One"]
    assert levels_of(roster) == {"ann-one": 60, "bob-two": 60, "cy-three": 60, "di-four": 59}


def test_standing_and_top_three_plus_own_spot():
    board = [board_row("Thunder", 44), board_row("Crysania", 45), board_row("Dark", 51), board_row("Eve", 60), board_row("Fay", 212)]
    assert standing_text(board, 2) == "You're currently **#2** of **5** level 60s!\nJust 1 death behind Thunder (44)"
    assert standing_text(board, 1).endswith("Just 1 death ahead of Crysania (45)")
    assert standing_text([board_row("Solo", 5)], 1).endswith("First to reach 60!")
    assert board_lines(board, 2) == ["🥇 Thunder: 44", "🥈 Crysania: 45", "🥉 Dark: 51"]
    assert board_lines(board, 5) == ["🥇 Thunder: 44", "🥈 Crysania: 45", "🥉 Dark: 51", "⋮", "**#5** Fay: 212"]
    assert board_lines(board, 4)[-1] == "**#4** Eve: 60" and "⋮" not in board_lines(board, 4)
    tied = [board_row("First", 50), board_row("Second", 50)]
    assert "Tied with First (50), who got there first" in standing_text(tied, 2)
    assert "Tied with Second (50), but you got there first" in standing_text(tied, 1)


def test_announcement_layout():
    board = [board_row("Thunder", 44), board_row("Crysania Storm", 45), board_row("Dark", 51)]
    embed = build_announcement(board, 2, "The Arctic Academy", _Pick(0))
    text = embed_text(embed)
    assert embed.title == "🎉 LEVEL 60 REACHED"
    assert "**Crysania Storm**\nHorde · Undead Priest" in text
    assert "☠️ Deaths on the way up\n**45** (not counting battlegrounds)" in text
    assert "You're currently **#2** of **3** level 60s!\nJust 1 death behind Thunder (44)" in text
    assert "🥇 Thunder: 44\n🥈 Crysania Storm: 45\n🥉 Dark: 51" in text
    assert "📜 Quests completed\n**300**" in text
    assert "*On the podium, with the leaders in sight.*" in text
    assert embed.footer.text == "Rankings are locked in at level 60 · The Arctic Academy"
    unsure = build_announcement([board_row("Solo", 9, bg_known=False)], 1, "G", _Pick(0))
    assert "(includes battleground deaths)" in embed_text(unsure)


def test_deathboard_lines():
    board = [board_row("A", 1), board_row("B", 2), board_row("C", 3), board_row("D", 4, is_alt=True, bg_known=False)]
    assert deathboard_lines(board) == [
        "🥇 A — 1 death", "🥈 B — 2 deaths", "🥉 C — 3 deaths", "**4.** D (alt) — 4 deaths *(incl. BGs)*",
    ]


# ---- statistics parsing -----------------------------------------------------------------
def test_deaths_exclude_battlegrounds(monkeypatch):
    d = parse_deaths(stats_body(80, bg=12))
    assert (d.total, d.battleground, d.bg_known, d.outside_battlegrounds) == (80, 12, True, 68)
    # No battleground statistic at all: Battle.net lists a statistic only once it is earned, so there
    # were no battleground deaths and the total is already outside them.
    d = parse_deaths(stats_body(80, bg=None))
    assert d.bg_known is True and d.battleground == 0 and d.outside_battlegrounds == 80
    assert parse_deaths({"categories": []}).outside_battlegrounds is None
    # An overall battleground statistic already includes the per-battleground ones: never subtract both.
    both = stats_body(80, bg=5)
    both["categories"].append({"name": "Deaths", "statistics": [{"name": "Deaths in Battlegrounds", "quantity": 9.0}]})
    assert parse_deaths(both).battleground == 9
    # Deaths outside battlegrounds are left alone.
    other = stats_body(80, bg=0)
    other["categories"].append({"name": "Deaths", "statistics": [{"name": "Deaths from drowning", "quantity": 4.0}]})
    assert parse_deaths(other).outside_battlegrounds == 80
    monkeypatch.setenv("DEATHS_BG_STATS", "Deaths from drowning")
    assert parse_deaths(other).outside_battlegrounds == 76
    monkeypatch.setenv("DEATHS_STAT", "Nope")
    assert parse_deaths(other).total is None


# ---- the scan -------------------------------------------------------------------------------
def test_first_scan_is_a_silent_baseline_and_existing_60s_are_not_ranked(bnet):
    async def go():
        bnet.add("Old", "Sixty", 60, deaths=3)
        bnet.add("Ann", "Climber", 58)
        env, row, cog = await world(bnet)
        assert await cog.scan_guild(env.guild, row["id"]) == 0
        assert posts(env) == []
        scan = await env.db.get_level_scan(row["id"])
        assert json.loads(scan["levels"]) == {"old-sixty": 60, "ann-climber": 58}
        # Old Sixty stays at 60 and is never announced; Ann reaches 60 and is.
        bnet.chars["ann-climber"]["level"] = 60
        assert await cog.scan_guild(env.guild, row["id"], rng()) == 1
        assert [r["ingame_name"] for r in await env.db.level60_board(row["id"])] == ["Ann Climber"]
        # Nothing new on the next scan: no repeat.
        assert await cog.scan_guild(env.guild, row["id"]) == 0
        assert len(posts(env)) == 1

    run(go())


def test_announcement_posts_to_the_welcome_channel_and_pings_registered_players(bnet):
    async def go():
        bnet.add("Ann", "Climber", 59, deaths=45, bg=7, quests=612)
        bnet.add("Zed", "Stranger", 59, deaths=20)
        env, row, cog = await world(bnet)
        players, alts = Players(env.bot), Alts(env.bot)
        ann = FakeMember(env.guild, 300)
        await players.addplayer.callback(players, env.interaction(env.admin), "Ann", "Wardens", ann, "Climber")
        await cog.scan_guild(env.guild, row["id"])
        for slug in bnet.chars:
            bnet.chars[slug]["level"] = 60
        assert await cog.scan_guild(env.guild, row["id"], rng()) == 2
        sent = posts(env)
        by_who = {kw["embed"].description.split("\n")[0]: (content, kw) for content, kw in sent}
        content, kw = by_who["**Ann Climber**"]
        assert content == "🎉 Congratulations <@300>!"
        assert [u.id for u in kw["allowed_mentions"].users] == [300]
        text = embed_text(kw["embed"])
        assert "**38** (not counting battlegrounds)" in text      # 45 total - 7 in battlegrounds
        assert "📜 Quests completed\n**612**" in text
        # The stranger isn't in Discord: announced, nobody pinged.
        content, kw = by_who["**Zed Stranger**"]
        assert content is None and kw["allowed_mentions"].users is False

    run(go())


def test_alt_ping_goes_to_the_owner_and_is_ranked_separately(bnet):
    async def go():
        bnet.add("Ann", "Climber", 30)
        bnet.add("Ann", "Alt", 59, deaths=8)
        env, row, cog = await world(bnet)
        players, alts = Players(env.bot), Alts(env.bot)
        ann = FakeMember(env.guild, 300)
        await players.addplayer.callback(players, env.interaction(env.admin), "Ann", "Wardens", ann, "Climber")
        await alts.add.callback(alts, env.interaction(ann), "Wardens", "Ann Alt", None, None)
        await cog.scan_guild(env.guild, row["id"])
        bnet.chars["ann-alt"]["level"] = 60
        assert await cog.scan_guild(env.guild, row["id"]) == 1
        content, kw = posts(env)[0]
        assert content == "🎉 Congratulations <@300>!"
        board = await env.db.level60_board(row["id"])
        assert board[0]["is_alt"] == 1 and board[0]["user_id"] == 300

    run(go())


def test_ranking_uses_fewest_deaths_then_who_got_there_first(bnet):
    async def go():
        for n, d in [("Aa", 50), ("Bb", 44), ("Cc", 50)]:
            bnet.add(n, "X", 59, deaths=d)
        env, row, cog = await world(bnet)
        await cog.scan_guild(env.guild, row["id"])
        for n in ("aa-x", "bb-x", "cc-x"):          # reach 60 on separate scans, in this order
            bnet.chars[n]["level"] = 60
            await cog.scan_guild(env.guild, row["id"], rng())
            await env.db.conn.execute("UPDATE level60 SET reached_at = ? WHERE char_key = ?",
                                      (f"2026-11-2{['aa-x','bb-x','cc-x'].index(n) + 1}T10:00:00+00:00", n))
        assert [r["ingame_name"] for r in await env.db.level60_board(row["id"])] == ["Bb X", "Aa X", "Cc X"]
        last = posts(env)[-1][1]["embed"]
        assert "You're currently **#1** of **1**" in embed_text(posts(env)[0][1]["embed"])
        # Cc ties Aa on 50 deaths but got there later, so it is third, not second.
        assert "You're currently **#3** of **3** level 60s!\nTied with Aa X (50), who got there first" in embed_text(last)

    run(go())


def test_new_to_the_guild_at_60_is_not_announced(bnet):
    async def go():
        bnet.add("Ann", "Climber", 40)
        env, row, cog = await world(bnet)
        await cog.scan_guild(env.guild, row["id"])
        bnet.add("New", "Arrival", 60, deaths=1)       # joins the guild already at 60
        assert await cog.scan_guild(env.guild, row["id"]) == 0
        assert await env.db.level60_board(row["id"]) == []
        bnet.chars["new-arrival"]["level"] = 60
        assert await cog.scan_guild(env.guild, row["id"]) == 0   # stays unannounced on later scans too

    run(go())


def test_unavailable_stats_are_retried_on_the_next_scan(bnet):
    async def go():
        bnet.add("Ann", "Climber", 59, deaths=10)
        env, row, cog = await world(bnet)
        await cog.scan_guild(env.guild, row["id"])
        bnet.chars["ann-climber"]["level"] = 60
        bnet.fail_stats.add("ann-climber")
        assert await cog.scan_guild(env.guild, row["id"]) == 0
        assert await env.db.level60_board(row["id"]) == []
        assert json.loads((await env.db.get_level_scan(row["id"]))["levels"])["ann-climber"] == 59   # still pending
        bnet.fail_stats.clear()
        assert await cog.scan_guild(env.guild, row["id"]) == 1

    run(go())


def test_a_failed_post_is_retried_not_lost(bnet):
    async def go():
        bnet.add("Ann", "Climber", 59, deaths=10)
        env, row, cog = await world(bnet)
        await cog.scan_guild(env.guild, row["id"])
        bnet.chars["ann-climber"]["level"] = 60
        env.guild.channel(WELCOME).fail = True
        assert await cog.scan_guild(env.guild, row["id"]) == 0
        assert len(await env.db.unannounced_level60(row["id"])) == 1
        env.guild.channel(WELCOME).fail = False
        assert await cog.scan_guild(env.guild, row["id"]) == 1
        assert await env.db.unannounced_level60(row["id"]) == []
        assert await cog.scan_guild(env.guild, row["id"]) == 0     # and it is not posted a third time

    run(go())


def test_bad_roster_answers_change_nothing(bnet):
    async def go():
        bnet.add("Ann", "Climber", 59)
        env, row, cog = await world(bnet)
        await cog.scan_guild(env.guild, row["id"])
        bnet.roster_status = 503
        assert await cog.scan_guild(env.guild, row["id"]) == 0
        assert json.loads((await env.db.get_level_scan(row["id"]))["levels"]) == {"ann-climber": 59}

    run(go())


def test_guilds_without_a_welcome_channel_or_link_are_not_scanned(bnet):
    async def go():
        bnet.add("Ann", "Climber", 59)
        env, row, cog = await world(bnet)
        await env.db.update_guild(row["id"], welcome_channel_id=None)
        await cog.scan_guild(env.guild, row["id"])
        assert await env.db.get_level_scan(row["id"]) is None
        await env.db.update_guild(row["id"], welcome_channel_id=WELCOME, ingame_link=None)
        await cog.scan_guild(env.guild, row["id"])
        assert await env.db.get_level_scan(row["id"]) is None

    run(go())


def test_relinking_resets_the_baseline(bnet):
    async def go():
        bnet.add("Ann", "Climber", 59)
        env, row, cog = await world(bnet)
        await cog.scan_guild(env.guild, row["id"])
        await env.db.save_level_scan(row["id"], "eu:another-guild", {"ann-climber": 40})
        bnet.chars["ann-climber"]["level"] = 60
        assert await cog.scan_guild(env.guild, row["id"]) == 0      # different link: baseline only
        assert (await env.db.get_level_scan(row["id"]))["link"] == LINK

    run(go())


# ---- /deathboard --------------------------------------------------------------------------------
async def board_world(bnet):
    env, row, cog = await world(bnet)
    players = Players(env.bot)
    user = FakeMember(env.guild, 300)
    await players.addplayer.callback(players, env.interaction(env.admin), "Ann", "Wardens", user, "Climber")
    for i in range(25):
        await env.db.add_level60(row["id"], f"c{i}", f"Char {i:02d}", i, 100, True, None, False, {})
    return env, row, cog, user


def test_deathboard_shows_the_whole_ranking_publicly(bnet):
    async def go():
        env, row, cog, user = await board_world(bnet)
        i = env.interaction(user)
        await cog.deathboard.callback(cog, i, None)
        kwargs = i.response.send_message.call_args.kwargs
        embed = kwargs["embed"]
        assert "Hall of Fewest Deaths · Wardens" in embed.title
        assert embed.description.splitlines()[0] == "🥇 Char 00 — 0 deaths"
        assert len(embed.description.splitlines()) == 20             # first page
        assert kwargs["view"] is not discord_missing()                # 25 entries: two pages
        assert "25 level 60(s)" in embed.footer.text

    run(go())


def discord_missing():
    import discord
    return discord.utils.MISSING


def test_deathboard_empty_and_access_rules(bnet):
    async def go():
        env, row, cog = await world(bnet)
        players = Players(env.bot)
        user = FakeMember(env.guild, 300)
        stranger = FakeMember(env.guild, 399)
        with pytest.raises(BotError, match="members of a WoW: Forever guild"):
            await cog.deathboard.callback(cog, env.interaction(stranger), None)
        await players.addplayer.callback(players, env.interaction(env.admin), "Ann", "Wardens", user, "Climber")
        i = env.interaction(user)
        await cog.deathboard.callback(cog, i, None)
        assert "Nobody has reached level 60" in i.response.send_message.call_args.kwargs["embed"].description
        # A member can't read another guild's board by naming it; an admin can.
        await env.db.add_game(SERVER, "Other", "none")
        other = await setup_guild(env, "Elsewhere", game="Other", roles=(11, 21, 31))
        with pytest.raises(BotError, match="isn't a WoW: Forever guild"):
            await cog.deathboard.callback(cog, env.interaction(user), "Elsewhere (Other)")

    run(go())


def test_deathboard_follows_the_stats_channel(bnet):
    async def go():
        env, row, cog, user = await board_world(bnet)
        cfg = ConfigCog(env.bot)
        channel = env.guild.channel(77)
        env.guild.channels[77] = channel
        await cfg.statschannel.callback(cfg, env.interaction(env.admin), channel)
        i = env.interaction(user)
        i.channel_id = 5
        with pytest.raises(BotError, match="<#77>"):
            await cog.deathboard.callback(cog, i, None)
        i.channel_id = 77
        await cog.deathboard.callback(cog, i, None)
        assert i.response.send_message.called

    run(go())


def test_schema_v9_migrates_an_old_database(tmp_path):
    import sqlite3
    from bot.db import Database, MIGRATIONS

    async def go():
        path = str(tmp_path / "old.db")
        con = sqlite3.connect(path)
        for v in range(1, 9):
            con.executescript(MIGRATIONS[v])
            con.execute(f"PRAGMA user_version = {v}")
        con.commit()
        con.close()
        db = await Database.open(path)
        tables = {r[0] for r in await db._all("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"level_scans", "level60"} <= tables
        await db.close()

    run(go())


# ---- quests leaderboard ---------------------------------------------------------------------------
def test_quest_standing_and_lines():
    board = [board_row("Q1", 9, quests=900), board_row("Q2", 9, quests=850), board_row("Q3", 9, quests=700), board_row("Q4", 9, quests=100)]
    assert quest_standing_text(board, 2) == "You're currently **#2** of **4** for most quests!\n50 quests behind Q1 (900)"
    assert quest_standing_text(board, 1).endswith("50 quests ahead of Q2 (850)")
    assert quest_standing_text([board_row("S", 1, quests=5)], 1) == "You're currently **#1** of **1** for most quests!"
    assert board_lines(board, 4, "quests") == ["🥇 Q1: 900", "🥈 Q2: 850", "🥉 Q3: 700", "**#4** Q4: 100"]
    assert questboard_summary(board[:2], None) == ["🥇 Q1 — 900 quests", "🥈 Q2 — 850 quests"]
    tied = [board_row("T1", 1, quests=500), board_row("T2", 1, quests=500)]
    assert "Tied with T1 (500), who got there first" in quest_standing_text(tied, 2)


def test_questboard_summary_is_top_three_plus_the_caller():
    board = [board_row(f"P{i}", 1, quests=1000 - i, uid=100 + i) for i in range(1, 9)]   # P1..P8, ranks 1..8
    top = ["🥇 P1 — 999 quests", "🥈 P2 — 998 quests", "🥉 P3 — 997 quests"]
    assert questboard_summary(board, 102) == top                                        # already in the top three
    assert questboard_summary(board, 999) == top and questboard_summary(board, None) == top   # not on the board
    assert questboard_summary(board, 104) == top + ["**#4** P4 — 996 quests"]           # no gap marker
    assert questboard_summary(board, 107) == top + ["⋮", "**#7** P7 — 993 quests"]
    board[7]["user_id"] = 107                                                           # an alt too: two spots
    assert questboard_summary(board, 107) == top + ["⋮", "**#7** P7 — 993 quests", "**#8** P8 — 992 quests"]


def test_announcement_includes_the_quest_board():
    deaths = [board_row("Thunder", 44, quests=200), board_row("Crysania Storm", 45, quests=244), board_row("Dark", 51, quests=900)]
    quests = sorted(deaths, key=lambda r: -r["quests"])
    text = embed_text(build_announcement(deaths, 2, "G", _Pick(0), quests))
    assert "You're currently **#2** of **3** for most quests!\n656 quests behind Dark (900)" in text
    assert "🥇 Dark: 900\n🥈 Crysania Storm: 244\n🥉 Thunder: 200" in text
    # Without a quest board only the count is shown, as before.
    assert "📜 Quests completed\n**244**" in embed_text(build_announcement(deaths, 2, "G", _Pick(0)))


def test_scan_stores_deaths_and_quests_and_ranks_both(bnet):
    async def go():
        bnet.add("Ann", "Climber", 59, deaths=45, bg=7, quests=612)
        bnet.add("Bob", "Climber", 59, deaths=20, quests=900)
        env, row, cog = await world(bnet)
        await cog.scan_guild(env.guild, row["id"])
        bnet.chars["ann-climber"]["level"] = 60
        await cog.scan_guild(env.guild, row["id"], rng())
        bnet.chars["bob-climber"]["level"] = 60
        await cog.scan_guild(env.guild, row["id"], rng())
        by_deaths = [(r["ingame_name"], r["deaths"], r["quests"]) for r in await env.db.level60_board(row["id"])]
        assert by_deaths == [("Bob Climber", 20, 900), ("Ann Climber", 38, 612)]
        by_quests = [r["ingame_name"] for r in await env.db.level60_quest_board(row["id"])]
        assert by_quests == ["Bob Climber", "Ann Climber"]
        await env.db.add_level60(row["id"], "noq", "No Quests", 1, None, True, None, False, {})   # unknown quest count
        assert "No Quests" not in [r["ingame_name"] for r in await env.db.level60_quest_board(row["id"])]
        last = embed_text(posts(env)[-1][1]["embed"])
        assert "You're currently **#1** of **2** for most quests!\n288 quests ahead of Ann Climber (612)" in last

    run(go())


def test_questboard_command(bnet):
    async def go():
        env, row, cog, user = await board_world(bnet)
        i = env.interaction(user)
        await cog.questboard.callback(cog, i, None)
        embed = i.response.send_message.call_args.kwargs["embed"]
        assert "Most Quests Completed · Wardens" in embed.title
        assert "most quests first" in embed.footer.text
        assert i.response.send_message.call_args.kwargs.get("view") is None   # no paging: top three and you
        assert len(embed.description.splitlines()) == 3                          # 25 on the board, only the top three shown
        cfg = ConfigCog(env.bot)
        channel = env.guild.channel(77)
        env.guild.channels[77] = channel
        await cfg.statschannel.callback(cfg, env.interaction(env.admin), channel)
        j = env.interaction(user)
        j.channel_id = 5
        with pytest.raises(BotError, match="/questboard` in <#77>"):
            await cog.questboard.callback(cog, j, None)

    run(go())


def test_questboard_shows_the_caller_when_not_in_the_top_three(bnet):
    async def go():
        env, row, cog = await world(bnet)
        players = Players(env.bot)
        user = FakeMember(env.guild, 300)
        await players.addplayer.callback(players, env.interaction(env.admin), "Ann", "Wardens", user, "Climber")
        i = env.interaction(user)
        await cog.questboard.callback(cog, i, None)
        assert i.response.send_message.call_args.kwargs["embed"].description == "Nobody has reached level 60 since the bot started tracking."
        for n, uid, q in (("A", None, 900), ("B", None, 800), ("C", None, 700), ("D", None, 600), ("Ann Climber", 300, 100)):
            await env.db.add_level60(row["id"], n, n, 5, q, True, uid, False, {})
        k = env.interaction(user)
        await cog.questboard.callback(cog, k, None)
        lines = k.response.send_message.call_args.kwargs["embed"].description.splitlines()
        assert lines == ["🥇 A — 900 quests", "🥈 B — 800 quests", "🥉 C — 700 quests", "⋮", "**#5** Ann Climber — 100 quests"]
        other = FakeMember(env.guild, 301)   # a viewer with no character on the board sees only the top three
        await players.addplayer.callback(players, env.interaction(env.admin), "Zed", "Wardens", other, "Other")
        m = env.interaction(other)
        await cog.questboard.callback(cog, m, None)
        assert len(m.response.send_message.call_args.kwargs["embed"].description.splitlines()) == 3

    run(go())


# ---- honorable kills leaderboard -------------------------------------------------------------------------
def test_honor_standing_and_summary():
    board = [board_row("H1", 1, hk=900, uid=1), board_row("H2", 1, hk=850, uid=2), board_row("H3", 1, hk=700, uid=3),
             board_row("H4", 1, hk=100, uid=4)]
    assert honor_standing_text(board, 2) == "You're currently **#2** of **4** for most honorable kills!\n50 honorable kills behind H1 (900)"
    assert honor_standing_text(board, 1).endswith("50 honorable kills ahead of H2 (850)")
    assert honorboard_summary(board, 4)[-1] == "**#4** H4 — 100 honorable kills"
    assert honorboard_summary(board, 1) == ["🥇 H1 — 900 honorable kills", "🥈 H2 — 850 honorable kills", "🥉 H3 — 700 honorable kills"]


def test_announcement_shows_honorable_kills_before_60():
    deaths = [board_row("Thunder", 44, hk=300), board_row("Crysania Storm", 45, hk=158), board_row("Dark", 51, hk=900)]
    honor = sorted(deaths, key=lambda r: -r["honorable_kills"])
    text = embed_text(build_announcement(deaths, 2, "G", _Pick(0), None, honor))
    assert "⚔️ Honorable kills before 60\n**158**\nYou're currently **#3** of **3** for most honorable kills!" in text
    assert "142 honorable kills behind Thunder (300)" in text
    assert "🥇 Dark: 900\n🥈 Thunder: 300\n🥉 Crysania Storm: 158" in text
    # No board (or no count): the number or "unknown" only.
    assert "⚔️ Honorable kills before 60\n**158**" in embed_text(build_announcement(deaths, 2, "G", _Pick(0)))
    unknown = [board_row("Old", 1, hk=None)]
    assert "⚔️ Honorable kills before 60\nunknown" in embed_text(build_announcement(unknown, 1, "G", _Pick(0)))


def test_scan_stores_honorable_kills_and_honorboard_command(bnet):
    async def go():
        bnet.add("Ann", "Climber", 59, hk=158)
        bnet.add("Bob", "Climber", 59, hk=400)
        env, row, cog = await world(bnet)
        players = Players(env.bot)
        user = FakeMember(env.guild, 300)
        await players.addplayer.callback(players, env.interaction(env.admin), "Ann", "Wardens", user, "Climber")
        await cog.scan_guild(env.guild, row["id"])
        for slug in ("bob-climber", "ann-climber"):
            bnet.chars[slug]["level"] = 60
            await cog.scan_guild(env.guild, row["id"], rng())
        assert [(r["ingame_name"], r["honorable_kills"]) for r in await env.db.level60_honor_board(row["id"])] == [
            ("Bob Climber", 400), ("Ann Climber", 158)]
        text = embed_text(posts(env)[-1][1]["embed"])
        assert "⚔️ Honorable kills before 60\n**158**\nYou're currently **#2** of **2** for most honorable kills!\n242 honorable kills behind Bob Climber (400)" in text
        # Characters recorded before honorable kills were stored (NULL) stay off the board.
        await env.db.add_level60(row["id"], "old", "Old One", 1, 5, True, None, False, {})
        assert "Old One" not in [r["ingame_name"] for r in await env.db.level60_honor_board(row["id"])]
        i = env.interaction(user)
        await cog.honorboard.callback(cog, i, None)
        embed = i.response.send_message.call_args.kwargs["embed"]
        assert "Most Honorable Kills Before 60 · Wardens" in embed.title
        assert embed.description.splitlines() == ["🥇 Bob Climber — 400 honorable kills", "🥈 Ann Climber — 158 honorable kills"]
        assert "most honorable kills first" in embed.footer.text

    run(go())


def test_schema_v10_adds_the_column_to_an_old_database(tmp_path):
    import sqlite3
    from bot.db import Database, MIGRATIONS

    async def go():
        path = str(tmp_path / "v9.db")
        con = sqlite3.connect(path)
        for v in range(1, 10):
            con.executescript(MIGRATIONS[v])
            con.execute(f"PRAGMA user_version = {v}")
        con.commit()
        con.close()
        db = await Database.open(path)
        cols = {r[1] for r in await db._all("PRAGMA table_info(level60)")}
        assert "honorable_kills" in cols
        await db.close()

    run(go())


def test_schema_v11_corrects_the_battleground_flag(tmp_path):
    import sqlite3
    from bot.db import Database, MIGRATIONS

    async def go():
        path = str(tmp_path / "old.db")
        con = sqlite3.connect(path)
        for v in range(1, 11):
            con.executescript(MIGRATIONS[v])
            con.execute(f"PRAGMA user_version = {v}")
        con.execute("INSERT INTO games (server_id, name, checker, join_fields, created_at) VALUES (1, 'WoW', 'wowforever', '[]', 'x')")
        con.execute("INSERT INTO guilds (server_id, game_id, name, member_role_id, officer_role_id, created_at) VALUES (1, 1, 'G', 1, 2, 'x')")
        con.execute(
            "INSERT INTO level60 (guild_id, char_key, ingame_name, deaths, bg_known, reached_at) "
            "VALUES (1, 'a-b', 'A B', 12, 0, 'x')"
        )
        con.commit()
        con.close()
        db = await Database.open(path)
        assert (await db.get_level60(1, "a-b"))["bg_known"] == 1
        await db.close()

    run(go())


# ---- champion roles ---------------------------------------------------------------------------------
DEATH_ROLE, QUEST_ROLE, HONOR_ROLE = 501, 502, 503


def champs(member):
    """The champion roles a member holds (ignores the guild's member role)."""
    return [r for r in member.role_ids() if r >= 500]


async def champion_world(bnet):
    env, row, cog = await world(bnet)
    guilds, players = Guilds(env.bot), Players(env.bot)
    users = {}
    for uid, (n, sn) in {300: ("Ann", "Climber"), 301: ("Bob", "Climber"), 302: ("Cy", "Climber")}.items():
        users[uid] = FakeMember(env.guild, uid)
        bnet.add(n, sn, 59, deaths={300: 10, 301: 30, 302: 20}[uid], quests={300: 100, 301: 300, 302: 200}[uid],
                 hk={300: 5, 301: 50, 302: 500}[uid])
        await players.addplayer.callback(players, env.interaction(env.admin), n, "Wardens", users[uid], sn)
    g = env.guild
    await guilds.champions.callback(
        guilds, env.interaction(env.admin), "Wardens (WoW Forever)", g.role(DEATH_ROLE), g.role(QUEST_ROLE), g.role(HONOR_ROLE)
    )
    await cog.scan_guild(env.guild, row["id"])       # baseline: everyone is 59
    return env, row, cog, users


def test_champion_roles_follow_the_top_spot(bnet):
    async def go():
        env, row, cog, users = await champion_world(bnet)
        # Ann reaches 60 first: she leads all three boards, gets all three roles, and the announcement says so.
        bnet.chars["ann-climber"]["level"] = 60
        await cog.scan_guild(env.guild, row["id"], rng())
        assert champs(users[300]) == [DEATH_ROLE, QUEST_ROLE, HONOR_ROLE]
        text = embed_text(posts(env)[-1][1]["embed"])
        assert "👑 Champion" in text
        for title, role in (("WoW Champion of Death", DEATH_ROLE), ("WoW Questing Champion", QUEST_ROLE), ("WoW PVP Champion", HONOR_ROLE)):
            assert f"You're now the current **{title}** <@&{role}>" in text
        # Bob reaches 60 with more quests and more honorable kills: he takes those two roles from Ann, who keeps death.
        bnet.chars["bob-climber"]["level"] = 60
        await cog.scan_guild(env.guild, row["id"], rng())
        assert champs(users[300]) == [DEATH_ROLE]
        assert champs(users[301]) == [QUEST_ROLE, HONOR_ROLE]
        text = embed_text(posts(env)[-1][1]["embed"])
        assert "<@&502>" in text and "WoW Questing Champion" in text and "WoW PVP Champion" in text
        assert "WoW Champion of Death" not in text
        # Cy has the most honorable kills: that role moves again.
        bnet.chars["cy-climber"]["level"] = 60
        await cog.scan_guild(env.guild, row["id"], rng())
        assert champs(users[302]) == [HONOR_ROLE]
        assert champs(users[301]) == [QUEST_ROLE]
        assert champs(users[300]) == [DEATH_ROLE]

    run(go())


def test_champion_who_is_not_registered_or_left_discord_holds_no_role(bnet):
    async def go():
        env, row, cog, users = await champion_world(bnet)
        bnet.add("Zed", "Stranger", 59, deaths=1, quests=999, hk=999)      # in the guild, not registered
        await cog.scan_guild(env.guild, row["id"])
        bnet.chars["ann-climber"]["level"] = 60
        await cog.scan_guild(env.guild, row["id"], rng())
        assert champs(users[300]) == [DEATH_ROLE, QUEST_ROLE, HONOR_ROLE]
        bnet.chars["zed-stranger"]["level"] = 60                              # takes every board, but has no Discord user
        await cog.scan_guild(env.guild, row["id"], rng())
        assert champs(users[300]) == []                                    # Ann was dethroned, nobody takes the roles
        text = embed_text(posts(env)[-1][1]["embed"])
        assert "You're now the current **WoW Champion of Death** <@&501>" in text   # still announced
        # An announcement without configured roles still names the title but tags nothing.
        await env.db.update_guild(row["id"], death_champion_role_id=None)
        full = await env.db.get_guild_by_id(row["id"])
        assert full["death_champion_role_id"] is None

    run(go())


def test_alt_champion_gives_the_role_to_its_owner(bnet):
    async def go():
        env, row, cog, users = await champion_world(bnet)
        alts = Alts(env.bot)
        bnet.add("Ann", "Alt", 59, deaths=0, quests=5000, hk=0)
        await alts.add.callback(alts, env.interaction(users[300]), "Wardens", "Ann Alt", None, None)
        await cog.scan_guild(env.guild, row["id"])
        bnet.chars["ann-alt"]["level"] = 60
        await cog.scan_guild(env.guild, row["id"], rng())
        assert champs(users[300]) == [DEATH_ROLE, QUEST_ROLE, HONOR_ROLE]   # the alt is alone on every board

    run(go())


def test_champions_command_checks_and_reports(bnet):
    async def go():
        env, row, cog, users = await champion_world(bnet)
        guilds = Guilds(env.bot)
        i = env.interaction(env.admin)
        # Setting the roles reports who holds them now.
        await guilds.champions.callback(guilds, i, "Wardens (WoW Forever)", env.guild.role(DEATH_ROLE), None, None)
        text = i.followup.send.call_args.args[0]
        assert "**WoW Champion of Death**: <@&501>, held by nobody yet" in text
        # Roles that mean something else are refused, so the bot can never strip a member or officer role.
        for role in (10, 20, 30):
            with pytest.raises(BotError, match="already used"):
                await guilds.champions.callback(guilds, env.interaction(env.admin), "Wardens (WoW Forever)", env.guild.role(role), None, None)
        with pytest.raises(BotError, match="own role"):
            await guilds.champions.callback(guilds, env.interaction(env.admin), "Wardens (WoW Forever)", env.guild.role(510), env.guild.role(510), None)
        with pytest.raises(BotError, match="at least one"):
            await guilds.champions.callback(guilds, env.interaction(env.admin), "Wardens (WoW Forever)", None, None, None)
        with pytest.raises(BotError, match="Only server admins"):
            await guilds.champions.callback(guilds, env.interaction(users[300]), "Wardens (WoW Forever)", env.guild.role(DEATH_ROLE), None, None)
        # clear stops all three.
        await guilds.champions.callback(guilds, env.interaction(env.admin), "Wardens (WoW Forever)", None, None, None, True)
        full = await env.db.get_guild_by_id(row["id"])
        assert [full[c] for c in ("death_champion_role_id", "quest_champion_role_id", "honor_champion_role_id")] == [None] * 3

    run(go())


def test_setting_roles_hands_them_to_the_current_champions(bnet):
    async def go():
        env, row, cog, users = await champion_world(bnet)
        guilds = Guilds(env.bot)
        await guilds.champions.callback(guilds, env.interaction(env.admin), "Wardens (WoW Forever)", None, None, None, True)
        bnet.chars["ann-climber"]["level"] = 60
        await cog.scan_guild(env.guild, row["id"], rng())
        assert champs(users[300]) == []                                    # no roles configured: nothing handed out
        assert "👑 Champion" not in embed_text(posts(env)[-1][1]["embed"]) or "<@&" not in embed_text(posts(env)[-1][1]["embed"])
        await guilds.champions.callback(guilds, env.interaction(env.admin), "Wardens (WoW Forever)", env.guild.role(DEATH_ROLE), env.guild.role(QUEST_ROLE), None)
        assert champs(users[300]) == [DEATH_ROLE, QUEST_ROLE]

    run(go())


def test_schema_v12_adds_the_champion_columns(tmp_path):
    import sqlite3
    from bot.db import Database, MIGRATIONS

    async def go():
        path = str(tmp_path / "v11.db")
        con = sqlite3.connect(path)
        for v in range(1, 12):
            con.executescript(MIGRATIONS[v])
            con.execute(f"PRAGMA user_version = {v}")
        con.commit()
        con.close()
        db = await Database.open(path)
        cols = {r[1] for r in await db._all("PRAGMA table_info(guilds)")}
        assert {"death_champion_role_id", "quest_champion_role_id", "honor_champion_role_id"} <= cols
        await db.close()

    run(go())
