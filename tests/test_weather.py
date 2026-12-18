"""The daily Weather Report (numbers, lines, quips, Gemini, posting), the roster check's new time and saved
changes, and the web Settings page (server settings, Weather Report options, guild roles, channels and panel)."""
import datetime
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import weather
from bot.cogs import rostercheck
from bot.cogs.weather import WeatherReport, gather, pictures_in, videos_in
from bot.events import daily_time, event_zone
from bot.web import WebApp, WebConfig, csrf_token, plain, unsign
from bot import web

from .test_departures import bnet, member as wow_member, start as wow_start  # noqa: F401  (bnet is autouse)
from .test_phase1 import SERVER, Env, FakeChannel, FakeMember, run
from .test_phase2 import APPS, OFFICERS, WELCOME, setup_guild

PT = event_zone()
NOW = datetime.datetime(2026, 12, 11, 8, 30, tzinfo=PT)          # Friday morning
YESTERDAY = datetime.datetime(2026, 12, 10, 12, 0, tzinfo=PT)
SECRET = "s" * 40


# ---- fakes ----------------------------------------------------------------------------------------
def msg(when=YESTERDAY, bot=False, reactions=0, files=(), content="", system=False, mid=1):
    return SimpleNamespace(
        author=SimpleNamespace(bot=bot), is_system=lambda: system, created_at=when, content=content,
        reactions=[SimpleNamespace(count=reactions)] if reactions else [],
        attachments=[SimpleNamespace(filename=f, content_type=None) for f in files],
        jump_url=f"https://discord.com/channels/{SERVER}/x/{mid}",
    )


class Text(FakeChannel):
    """A text channel with a name, visibility for @everyone, readable history and a position."""

    def __init__(self, guild, id, name, public=True, messages=(), readable=True):
        super().__init__(id)
        self.guild, self.name, self.public, self.readable = guild, name, public, readable
        self.position, self.category, self.category_id = id, None, None
        self.type = discord.ChannelType.text
        self.archived = []          # archived threads, newest first
        self.history_messages = list(messages)
        guild.channels[id] = self
        guild.text_channels.append(self)

    def permissions_for(self, who):
        if who is self.guild.default_role:
            return SimpleNamespace(view_channel=self.public)
        if who is not self.guild.me and getattr(who, "id", None) is not None:   # another role
            return SimpleNamespace(view_channel=self.public or who.id in getattr(self, "roles_can_see", ()))
        return SimpleNamespace(view_channel=self.readable, send_messages=True, embed_links=True,
                               read_message_history=self.readable)

    def history(self, limit=None, after=None, before=None):
        async def gen():
            for m in self.history_messages:
                if after <= m.created_at < before:
                    yield m
        return gen()

    def archived_threads(self, limit=None, private=False):
        async def gen():
            for t in self.archived:
                if (t.type == discord.ChannelType.private_thread) == private:
                    yield t
        return gen()


class Thread(FakeChannel):
    """A thread (or forum post) under `parent`; open unless `archived_at` is given."""

    def __init__(self, parent, id, name, messages=(), archived_at=None, private=False):
        super().__init__(id)
        self.guild, self.name, self.parent, self.parent_id = parent.guild, name, parent, parent.id
        self.type = discord.ChannelType.private_thread if private else discord.ChannelType.public_thread
        self.archive_timestamp, self.history_messages = archived_at, list(messages)
        self.category_id = None
        parent.guild.channels[id] = self       # so the page can look it up by id
        if archived_at is None:
            parent.guild.threads.append(self)
        else:
            parent.archived.append(self)

    def permissions_for(self, who):
        return self.parent.permissions_for(who)

    history = Text.history


class Voice(Text):
    """A voice channel: its own text chat, people sitting in it, no threads."""

    def __init__(self, guild, id, name, public=True, messages=(), members=(), stage=False):
        super().__init__(guild, id, name, public=public, messages=messages)
        guild.text_channels.remove(self)
        self.type = discord.ChannelType.stage_voice if stage else discord.ChannelType.voice
        self.members = list(members)
        guild.voice_channels.append(self)


def category(guild, id, name, channels):
    cat = SimpleNamespace(id=id, name=name, type=discord.ChannelType.category, text_channels=list(channels), position=0)
    for channel in channels:
        channel.category_id = id
    guild.channels[id] = cat
    guild.categories.append(cat)
    return cat


def weather_env():
    env = Env()
    g = env.guild
    g.name = "Arctic Academy"
    g.text_channels = []
    g.default_role = SimpleNamespace(id=SERVER)
    g.categories, g.threads, g.forums, g.voice_channels = [], [], [], []
    g.afk_channel = None
    return env


# ---- pure parts ----------------------------------------------------------------------------------------
def test_window_dates_and_reading():
    day, start, end = weather.report_window(NOW.astimezone(datetime.timezone.utc))
    assert day == datetime.date(2026, 12, 10)
    assert start == datetime.datetime(2026, 12, 10, tzinfo=PT) and end == datetime.datetime(2026, 12, 11, tzinfo=PT)
    assert start.utcoffset() == datetime.timedelta(hours=-7)        # BC: UTC-7 all year
    assert weather.long_date(datetime.date(2026, 12, 11)) == "Friday December 11th 2026"
    assert [weather.ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 23)] == \
        ["1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "23rd"]
    # Busier is warmer: each step slides from its low to its high, and Thaw stops at +5°C.
    assert weather.reading(0) == (-35, "Deep freeze", "🥶")
    assert weather.reading(24)[:2] == (-25, "Deep freeze") and weather.reading(25)[:2] == (-25, "Frigid")
    assert weather.reading(100)[:2] == (-15, "Crisp") and weather.reading(300)[:2] == (-5, "Mild")
    assert weather.reading(412) == (-3, "Mild", "☁️")
    assert weather.reading(750) == (2, "Thaw", "☀️") and weather.reading(1125)[0] == 4
    assert weather.reading(1500)[0] == 5 and weather.reading(100000)[0] == 5
    assert weather.reading(10, (1, 2, 3, 4)) == (5, "Thaw", "☀️")
    temps = [weather.reading(n)[0] for n in range(0, 2000, 5)]
    assert temps == sorted(temps)                                   # never colder on a busier day
    assert [weather.degrees(t) for t in (-3, 0, 4)] == ["-3°C", "0°C", "+4°C"]


def test_thresholds_are_checked():
    assert weather.parse_thresholds(" 10, 20,30 ,40") == (10, 20, 30, 40)
    for bad in ("1,2,3", "a,b,c,d", "0,1,2,3", "5,5,6,7", "1,2,3,4,5"):
        with pytest.raises(ValueError):
            weather.parse_thresholds(bad)
    assert weather.thresholds_of({"thresholds": "junk"}) == weather.DEFAULT_THRESHOLDS


def test_lines_leave_out_empty_numbers():
    assert weather.build_lines(weather.Stats()) == []
    watches = [
        weather.WatchCount("pictures", 5, "glacial", count=3),
        weather.WatchCount("videos", 6, "music", count=0),                                   # nothing: left out
        weather.WatchCount("messages", 700, "Glacial Garden", True, 5, {1: 3, 2: 2}),
        weather.WatchCount("messages", 701, "LFG", True, 4, {1: 2, 2: 2}),                   # a tie: nobody named
    ]
    stats = weather.Stats(messages=120, new_members=1, guild_joins=[("SNOW (STFC)", 2)],
                          livestreams=3, watches=watches,
                          busiest=(7, 80), top_message=("https://x/1", 4, 7))
    lines = weather.build_lines(stats)
    assert [l.key for l in lines] == ["activity", "new_members", "guild_joins", "livestreams", "watch1", "watch3", "watch4",
                                      "busiest", "top_message"]
    text = "\n".join(l.text for l in lines)
    assert "🌨️ **-14°C, Crisp**: 120 messages" in text and "120 messages" in text
    assert "**1** new member joined" in text and "**2** players officially joined a guild: SNOW (STFC) 2" in text
    assert "🔴 **3** live streams" in text and "roster changes" not in text
    assert "📸 **3** new images in <#5>\n" in text and "<#7> was the busiest channel (80 messages)" in text
    # A category is a small block: its name, the counts under it, then its busiest channel (none on a tie).
    assert "📂 **Glacial Garden**\n\u2003└ 💬 **5** messages\n\u2003└ most active: <#1>\n" in text
    assert "📂 **LFG**\n\u2003└ 💬 **4** messages\n🔥" in text
    assert "(4 reactions) in <#7>: [jump to it](https://x/1)" in text
    every = weather.WatchCount("all", 700, "Glacial Garden", True, 40, {1: 30, 2: 10},
                               {"pictures": 7, "videos": 0, "messages": 40})
    pics = weather.WatchCount("pictures", 700, "Glacial Garden", True, 9, {1: 2, 2: 7})       # same category: one block
    line = weather.build_lines(weather.Stats(watches=[pics, every]))[0]
    assert line.text == ("📂 **Glacial Garden**\n\u2003└ 📸 **9** images\n\u2003└ 💬 **40** messages\n"   # no videos: left out
                         "\u2003└ most active: <#1>")                                              # by messages
    deco = weather.WatchCount("messages", 9, "🎮═══ GAMING LOBBY ═══", True, 3, {1: 3})
    assert weather.build_lines(weather.Stats(watches=[deco]))[0].text.startswith("**🎮 GAMING LOBBY**\n")
    assert weather.tidy_name("━━ Raids ━━") == "Raids" and weather.tidy_name("═══") == "═══"
    single = weather.WatchCount("all", 6, "music", count=1, parts={"pictures": 0, "videos": 1, "messages": 1})
    assert weather.build_lines(weather.Stats(watches=[single]))[0].text == \
        "❄️ <#6>: 🎬 **1** video or link · 💬 **1** message"
    chan = weather.WatchCount("messages", 10, "swgoh", False, 7, {10: 3, 11: 4})
    assert weather.build_lines(weather.Stats(watches=[chan]))[0].text == "💬 **7** messages in <#10> (most active: <#11>)"
    chan.per_channel = {10: 5, 11: 2}                                       # the channel itself leads: not named
    assert weather.build_lines(weather.Stats(watches=[chan]))[0].text == "💬 **7** messages in <#10>"
    one = weather.WatchCount("videos", 6, "music", count=1)
    assert weather.build_lines(weather.Stats(watches=[one]))[0].text == "🎬 **1** video shared in <#6>"


def test_builtin_text_fits_the_day_and_repeats_per_day():
    lines = [weather.Line("new_members", "x", 1), weather.Line("activity", "x", 4)]
    friday = datetime.date(2026, 12, 11)
    a, b = weather.builtin_quips(lines, friday), weather.builtin_quips(lines, friday)
    assert a == b and set(a) == {"opener", "summary", "signoff"} and a["opener"].startswith("It's Friday")
    assert a["summary"] in weather.DAY_QUIPS[4]                                 # a Thaw quip for the top step
    assert weather.builtin_quips([weather.Line("activity", "x", 0)], friday)["summary"] in weather.DAY_QUIPS[0]
    assert weather.builtin_quips([weather.Line("new_members", "x", 1)], friday)["summary"] in weather.DAY_QUIPS[0]
    assert weather.builtin_quips(lines, datetime.date(2026, 12, 14))["opener"].startswith("Monday")


def test_ai_text_is_cleaned():
    dirty = "Hey @everyone <@123> check https://evil.example **now** [here](x) #general`rm`_x_ " + "snow " * 60
    out = weather.clean(dirty)
    assert "@" not in out and "http" not in out and "<" not in out and "*" not in out and "`" not in out
    assert len(out) <= weather.QUIP_MAX and out.endswith("…")
    assert weather.clean(None) == "" and weather.clean(42) == ""
    assert weather.parse_ai("not json") is None and weather.parse_ai("[1]") is None
    assert weather.parse_ai('{"opener": "", "summary": 5}') is None
    parsed = weather.parse_ai(json.dumps({"opener": "Morning @here!", "signoff": "Bye",
                                          "summary": "The mercury sat at -23°C as 40 messages fell."}))
    assert parsed == {"opener": "Morning here!", "summary": "", "signoff": "Bye"}     # numbers: thrown out
    merged = weather.merge_quips(parsed, weather.builtin_quips([], datetime.date(2026, 12, 11)))
    assert merged["opener"] == "Morning here!" and merged["summary"] in weather.DAY_QUIPS[0]   # gap filled


def test_gemini_is_told_numbers_only():
    stats = weather.Stats(messages=50, busiest=(7, 30), top_message=("https://x/1", 4, 7), channel_names={7: "general-chat"})
    lines = weather.build_lines(stats)
    facts = weather.facts_for_ai(lines, stats, datetime.date(2026, 12, 25))
    assert facts["holiday_today"] == "Christmas Day"
    assert facts["facts"]["busiest"] == {"channel": "general-chat", "messages": 30}
    assert "https" not in json.dumps(facts)              # no links, no message text, no people


class FakeHttp:
    def __init__(self, status=200, body=None, error=None):
        self.status, self.body, self.error, self.calls = status, body, error, []

    def post(self, url, json=None, headers=None):
        self.calls.append((url, json, headers))
        outer = self

        class Resp:
            status = outer.status

            async def __aenter__(self):
                if outer.error:
                    raise outer.error
                return self

            async def __aexit__(self, *a):
                return False

            async def json(self):
                return outer.body
        return Resp()


def test_gemini_call_and_fallbacks(monkeypatch):
    async def go():
        stats = weather.Stats(messages=50)
        lines = weather.build_lines(stats)
        day = datetime.date(2026, 12, 11)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        assert await weather.gemini_quips(lines, stats, day, session=FakeHttp()) is None        # no key: no call
        monkeypatch.setenv("GEMINI_API_KEY", "k")
        monkeypatch.delenv("GEMINI_MODEL", raising=False)
        answer = {"opener": "Brr!", "signoff": "Stay warm", "summary": "Chilly chatter all round."}
        http = FakeHttp(body={"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}]})
        assert await weather.gemini_quips(lines, stats, day, session=http) == answer
        url, body, headers = http.calls[0]
        assert "gemini-3.5-flash-lite:generateContent" in url and headers["x-goog-api-key"] == "k"
        assert "key=" not in url                                        # key in a header, not the address
        assert await weather.gemini_quips(lines, stats, day, session=FakeHttp(status=429)) is None
        assert await weather.gemini_quips(lines, stats, day, session=FakeHttp(body={"candidates": []})) is None
        assert await weather.gemini_quips(lines, stats, day, session=FakeHttp(error=TimeoutError())) is None
    run(go())


def test_counting_pictures_and_videos():
    assert pictures_in(msg(files=("a.PNG", "b.jpg", "notes.txt"))) == 2
    assert videos_in(msg(content="look https://youtu.be/x and https://open.spotify.com/y", files=("clip.mp4",))) == 3


# ---- gathering and posting ---------------------------------------------------------------------------
async def report_world():
    env = await weather_env().start()
    g = env.guild
    g.members = {}
    joined = [YESTERDAY, YESTERDAY, NOW, YESTERDAY - datetime.timedelta(days=3)]
    members = [SimpleNamespace(bot=False, joined_at=j) for j in joined] + [SimpleNamespace(bot=True, joined_at=YESTERDAY)]
    general = Text(g, 501, "general-chat", messages=[
        msg(mid=1, reactions=2), msg(mid=2, reactions=5), msg(mid=3, reactions=5), msg(bot=True, reactions=9),
        msg(system=True), msg(when=NOW),
    ])
    Text(g, 502, "staff", public=False, messages=[msg(reactions=50)] * 4)
    snaps = Text(g, 503, "snowscapes", messages=[msg(files=("a.png", "b.png")), msg(files=("c.gif",))])
    pets = Text(g, 506, "frosty-pets", messages=[msg(files=("d.jpg",))])
    category(g, 700, "Glacial Garden", [snaps, pets])
    Text(g, 504, "music-and-videos", public=False, messages=[msg(content="https://youtu.be/a https://youtu.be/b")])
    Text(g, 505, "locked", messages=[msg()] * 9, readable=False)
    hidden = Text(g, 507, "___hidden___", messages=[msg()] * 5)          # Discord hides it from the bot
    hidden.flags = SimpleNamespace(value=1 << 17)
    # Threads count as channels of their own: an open one under general, one in the Garden that archived
    # yesterday, one that archived days ago (never read), and a private one (counted, never named).
    Thread(general, 801, "Raids", messages=[msg(mid=81, reactions=9), msg(), msg(), msg()])
    Thread(snaps, 802, "TB", messages=[msg(files=("e.png",))], archived_at=YESTERDAY)
    Thread(snaps, 803, "Old", messages=[msg()] * 7, archived_at=YESTERDAY - datetime.timedelta(days=3))
    Thread(general, 804, "Officers only", messages=[msg(reactions=20), msg()], private=True)
    await env.db.add_watch(SERVER, 700, "pictures")
    await env.db.add_watch(SERVER, 504, "videos")
    await env.db.add_watch(SERVER, 700, "all")
    env.bot.intents = SimpleNamespace(message_content=True)
    env.bot.get_cog = lambda name: None
    server = SimpleNamespace(**{**g.__dict__, "members": members, "get_channel": g.get_channel, "get_role": g.get_role})
    env.bot.guilds = [server]
    return env, g, server, general


def test_gather_counts_everything_but_staff_channels():
    async def go():
        env, g, server, general = await report_world()
        _, start, end = weather.report_window(NOW)
        stats = await gather(env.bot, server, await env.db.get_weather(SERVER), start, end)
        assert stats.new_members == 2                               # bots, today and last week left out
        # Every readable channel and thread: general 3, staff 4, Garden 2 + 1, videos 1, threads Raids 4, TB 1 and
        # the private one 2. Not the locked or hidden channel, nor the thread that archived days ago.
        assert stats.messages == 3 + 4 + 3 + 1 + 4 + 1 + 2
        assert stats.busiest == (801, 4)                            # a thread can be the busiest channel
        assert stats.top_message == (f"https://discord.com/channels/{SERVER}/x/81", 9, 801)   # not the private thread's 20
        assert 502 not in stats.channel_names and 504 not in stats.channel_names
        garden, videos, everything = stats.watches
        assert everything.parts == {"pictures": 5, "videos": 0, "messages": 4} and everything.busiest == 503
        assert (garden.name, garden.is_category, garden.count, garden.busiest) == ("Glacial Garden", True, 5, 503)
        assert garden.per_channel[802] == 1                          # the archived thread's image
        assert (videos.count, videos.is_category, videos.busiest) == (2, False, None)   # private, still watched
        assert stats.livestreams == 0                               # no live stream channel set: no such line
        await env.db.set_weather(SERVER, livestream_channel_id=502)  # the staff channel: 4 messages yesterday
        stats = await gather(env.bot, server, await env.db.get_weather(SERVER), start, end)
        assert stats.livestreams == 4 and "🔴 **4** live streams" in "\n".join(l.text for l in weather.build_lines(stats))
        await env.db.set_weather(SERVER, livestream_channel_id=None)

        # Officer and applications channels, the audit log and the exclude list are left out of the total,
        # but a watched channel is still counted for its own line.
        await env.db.add_game(SERVER, "STFC", "stfc")
        game = (await env.db.get_game(SERVER, "STFC"))["id"]
        gid = await env.db.add_guild(SERVER, game, "SNOW", 10, 20)
        await env.db.update_guild(gid, officer_channel_id=502, applications_channel_id=506)
        await env.db.set_setting(SERVER, "audit_channel_id", 504)
        await env.db.set_weather(SERVER, excluded=json.dumps([700]))           # a category: all its channels
        stats = await gather(env.bot, server, await env.db.get_weather(SERVER), start, end)
        assert stats.messages == 3 + 4 + 2                           # general and its two threads
        assert [w.count for w in stats.watches] == [5, 2, 4]
        # Excluding a channel takes its threads with it; a single thread can be excluded too.
        await env.db.set_weather(SERVER, excluded=json.dumps([700, 801]))
        assert (await gather(env.bot, server, await env.db.get_weather(SERVER), start, end)).messages == 3 + 2
        await env.db.set_weather(SERVER, excluded=json.dumps([700, 501]))
        assert (await gather(env.bot, server, await env.db.get_weather(SERVER), start, end)).messages == 0
    run(go())


def test_daily_post_and_test_post(monkeypatch):
    async def go():
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        env, g, server, general = await report_world()
        cog = WeatherReport(env.bot)
        assert await cog.post(server, now=NOW) == "The Weather Report is off."
        await env.db.set_weather(SERVER, enabled=1, channel_id=501)
        assert "Posted the report in #general-chat" in await cog.post(server, now=NOW)
        content, kwargs = general.sent[-1]
        embed = kwargs["embed"]
        assert content is None and kwargs["allowed_mentions"].everyone is False and kwargs["allowed_mentions"].users is False
        assert embed.title == weather.TITLE and "Today is **Friday December 11th 2026**" in embed.description
        assert "📂 **Glacial Garden**\n\u2003└ 📸 **5** images\n\u2003└ 💬 **4** messages\n\u2003└ most active: <#503>" in embed.description
        assert "🎬 **2** videos shared in <#504>" in embed.description
        # The facts stand on their own: one quip about the day, then the sign-off.
        rows = embed.description.split("\n")
        quips = [r for r in rows if r.startswith("*") and not r.startswith("**")]
        assert len(quips) == 1 and quips[0][1:-1] in sum(weather.DAY_QUIPS, ())
        assert rows[-3:] == [quips[0], "", rows[-1]] and rows[-1] in weather.SIGNOFFS
        assert "Report for Thursday, December 10" in embed.footer.text and embed.colour.value == 0x7FD3F7

        # A quiet day: nothing is posted.
        for ch in g.text_channels:
            ch.history_messages = []
            for thread in ch.archived:
                thread.history_messages = []
        for thread in g.threads:
            thread.history_messages = []
        server.members = []
        sent = len(general.sent)
        assert await cog.post(server, now=NOW) == "Nothing to report for yesterday."
        assert len(general.sent) == sent

        # The test button posts in the audit channel, even on a quiet day.
        assert "Set an audit log channel first" in await cog.post(server, test=True, now=NOW)
        await env.db.set_setting(SERVER, "audit_channel_id", 503)
        assert "Nothing to report" in await cog.post(server, test=True, now=NOW)
        assert "nothing happened yesterday" in g.channels[503].sent[-1][0]
    run(go())


def test_guild_joins_counted_from_approvals_and_officer_adds():
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        for uid, source in ((1, "application"), (2, "manual"), (3, "self")):
            await env.db.add_member(SERVER, row["id"], uid, f"P{uid}", {}, source, None)
        _, start, end = weather.report_window(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1))
        rows = await env.db.new_guild_members(SERVER, weather.utc_iso(start), weather.utc_iso(end))
        assert [(r["name"], r["game_name"], r["joined"]) for r in rows] == [("SNOW", "STFC", 2)]   # /linkname left out
        _, start, end = weather.report_window()
        assert await env.db.new_guild_members(SERVER, weather.utc_iso(start), weather.utc_iso(end)) == []
    run(go())


# ---- the roster check ----------------------------------------------------------------------------------
def test_roster_check_time(monkeypatch):
    monkeypatch.delenv("ROSTER_CHECK_TIME", raising=False)
    t = rostercheck._check_time()
    assert (t.hour, t.minute) == (8, 0) and t.tzinfo is not None
    monkeypatch.setenv("ROSTER_CHECK_TIME", "07:45")
    assert (rostercheck._check_time().hour, rostercheck._check_time().minute) == (7, 45)
    monkeypatch.setenv("ROSTER_CHECK_TIME", "nonsense")
    assert rostercheck._check_time().hour == 8
    assert (daily_time("WEATHER_REPORT_TIME_UNSET", "08:30").hour, daily_time("X_UNSET", "08:30").minute) == (8, 30)


def test_roster_check_saves_changes_for_the_report(bnet):
    async def go():
        env = await Env().start()
        row, cog = await wow_start(env)
        await cog.run_all()                                        # first run: baseline only
        assert await env.db.list_roster_changes(SERVER, rostercheck.local_today().isoformat()) == []
        bnet.body["members"] = [bnet.body["members"][0], wow_member("Arthas", "Menethil")]
        await cog.run_all()
        rows = await env.db.list_roster_changes(SERVER, rostercheck.local_today().isoformat())
        assert [(r["name"], r["arrivals"], r["departures"]) for r in rows] == [("Wardens", 1, 2)]
        await cog.run_all()                                        # no change today: nothing to report
        assert await env.db.list_roster_changes(SERVER, rostercheck.local_today().isoformat()) == []
    run(go())


# ---- the Settings page ---------------------------------------------------------------------------------
async def settings_world():
    env = await weather_env().start()
    row = await setup_guild(env)                                   # roles 10/20/30, channels 40/41/42
    g = env.guild
    for cid, name in ((APPS, "apps"), (WELCOME, "welcome"), (OFFICERS, "officers")):
        ch = g.channels[cid]
        ch.name, ch.position, ch.category, ch.guild = name, cid, None, g
        ch.public, ch.readable, ch.history_messages = False, True, []
        ch.permissions_for = Text.permissions_for.__get__(ch)
        ch.history = Text.history.__get__(ch)
        ch.archived_threads = Text.archived_threads.__get__(ch)
        ch.archived, ch.category_id, ch.type = [], None, discord.ChannelType.text
        g.text_channels.append(ch)
    Text(g, 600, "general-chat")
    garden = Text(g, 601, "glacial-garden")
    Text(g, 602, "new-panel")
    category(g, 700, "Glacial Garden", [garden])
    for cid in (603, 604):
        Text(g, cid, "___hidden___").flags = SimpleNamespace(value=1 << 17)
    roles = {10: ("Member", 3), 20: ("Officer", 4), 30: ("Officer+", 5), 11: ("New Member", 2), 77: ("Admins", 6)}
    for rid, (name, pos) in roles.items():
        r = g.role(rid)
        r.name, r.position = name, pos
    everyone = g.default_role
    everyone.is_default, everyone.managed = (lambda: True), False

    class Server:
        """The guild as the page sees it: roles as a list, get_role/get_channel as usual."""
        def __getattr__(self, name):
            return getattr(g, name)
    server = Server()
    server.roles = [g.roles[r] for r in roles]
    server.id = SERVER
    server.members = []
    env.bot.guilds = [server]
    env.bot.intents = SimpleNamespace(message_content=True)
    cog = WeatherReport(env.bot)
    env.bot.get_cog = lambda name: cog if name == "WeatherReport" else None
    return env, row, g, server


async def logged_in(env, user):
    app = WebApp(env.bot, WebConfig("http://test", "1", "x", SECRET))

    async def fake_exchange(code):
        return {"id": str(user), "username": f"name{user}"}
    app.exchange_code = fake_exchange
    client = TestClient(TestServer(app.app))
    await client.start_server()
    r = await client.get("/login", allow_redirects=False)
    state = re.search(r"state=([^&]+)", r.headers["Location"])[1]
    await client.get(f"/callback?code=good&state={state}", allow_redirects=False)
    cookie = next(c for c in client.session.cookie_jar if c.key == web.SESSION_COOKIE)
    return client, csrf_token(SECRET, unsign(SECRET, cookie.value))


def test_settings_page_access_and_tabs(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    async def go():
        env, row, g, server = await settings_world()
        FakeMember(g, 70)                                          # an ordinary member
        client, _ = await logged_in(env, 70)
        assert (await client.get(f"/settings/{SERVER}")).status == 403
        await client.close()
        client, csrf = await logged_in(env, env.admin.id)
        assert f'/settings/{SERVER}">Server settings' in await (await client.get("/")).text()
        text = await (await client.get(f"/settings/{SERVER}")).text()
        assert 'class="tabs"' in text and "Audit log channel" in text and "Weather Report" in text
        assert 'href="/settings" class="on"' in text                                  # header nav marks Settings
        text = await (await client.get(f"/settings/{SERVER}?tab=weather")).text()
        assert "Activity thresholds" in text and "25, 100, 300, 750" in text and "GEMINI_API_KEY" in text
        text = await (await client.get(f"/settings/{SERVER}?tab=guilds")).text()
        assert "SNOW (STFC)" in text and 'name="member_role"' in text and '<option value="10" selected>@Member' in text
        assert (await client.get("/settings/nope")).status == 404
        assert (await client.post(f"/settings/{SERVER}/server", data={"audit_channel": "600"})).status == 403   # no CSRF
        await client.close()
    run(go())


def test_settings_save_server_and_weather():
    async def go():
        env, row, g, server = await settings_world()
        client, csrf = await logged_in(env, env.admin.id)
        r = await client.post(f"/settings/{SERVER}/server",
                              data={"csrf": csrf, "audit_channel": "600", "stats_channel": "", "admin_role": "77"})
        text = await r.text()
        assert "Audit log: #general-chat" in text and "Admin role: @Admins" in text
        s = await env.db.get_settings(SERVER)
        assert s["audit_channel_id"] == 600 and s["admin_role_id"] == 77
        assert "(via the web page)" in (await env.db.recent_audit(SERVER, 1))[0]["target"]

        base = {"csrf": csrf, "channel": "", "thresholds": "25,100,300,750"}
        r = await client.post(f"/settings/{SERVER}/weather", data={**base, "enabled": "1"})
        assert "Pick a report channel" in await r.text() and not (await env.db.get_weather(SERVER))["enabled"]
        r = await client.post(f"/settings/{SERVER}/weather", data={**base, "thresholds": "5,4,3,2"})
        assert "bigger than the one before" in await r.text()
        r = await client.post(f"/settings/{SERVER}/weather", data={**base, "enabled": "1", "channel": "600",
                                                                   "ai_quips": "1", "thresholds": "10, 50, 200, 500"})
        text = await r.text()
        assert "Saved." in text and "Report channel: #general-chat" in text
        w = await env.db.get_weather(SERVER)
        assert (w["enabled"], w["channel_id"], w["ai_quips"], w["thresholds"]) == (1, 600, 1, "10,50,200,500")
        r = await client.post(f"/settings/{SERVER}/weather", data={**base, "enabled": "1", "channel": "600",
                                                                   "ai_quips": "1", "thresholds": "10,50,200,500"})
        assert "Nothing changed." in await r.text()
        r = await client.post(f"/settings/{SERVER}/weather/livestream", data={"csrf": csrf, "channel": "600"})
        assert "Live stream channel: #general-chat" in await r.text()
        assert (await env.db.get_weather(SERVER))["livestream_channel_id"] == 600
        r = await client.post(f"/settings/{SERVER}/weather/livestream", data={"csrf": csrf, "channel": ""})
        assert "not set" in await r.text() and (await env.db.get_weather(SERVER))["livestream_channel_id"] is None
        r = await client.post(f"/settings/{SERVER}/weather/test", data={"csrf": csrf})
        assert "Nothing to report" in await r.text() or "Posted the report" in await r.text()
        await client.close()
    run(go())


async def post_raw(client, csrf, path, **data):
    return await client.post(f"/settings/{SERVER}/weather/{path}", data={"csrf": csrf, **data})


def test_settings_threads_and_forums():
    async def go():
        env, row, g, server = await settings_world()
        Thread(g.channels[600], 801, "Raids")
        forum = Text(g, 650, "lfg")
        g.text_channels.remove(forum)
        forum.type = discord.ChannelType.forum
        g.forums.append(forum)
        Thread(forum, 851, "Need a healer")
        g.voice_channels, g.afk_channel = [], None
        Voice(g, 660, "Raid Comms").guild = g
        client, csrf = await logged_in(env, env.admin.id)
        text = await (await client.get(f"/settings/{SERVER}?tab=weather")).text()
        assert "💬 lfg (forum)</option>" in text and "› Need a healer</option>" in text and "› Raids</option>" in text
        assert text.index("#general-chat") < text.index("› Raids")                       # listed under its channel
        # The forum sits among the channels in the server's order (not in a group of its own at the top).
        assert text.index("#glacial-garden") < text.index("💬 lfg (forum)") < text.index("› Need a healer")
        text = await (await post_raw(client, csrf, "watch", target="801", kind="messages")).text()
        assert "Watching #general-chat › Raids: messages." in text
        assert "Watching 💬 lfg (forum): all." in await (await post_raw(client, csrf, "watch", target="650", kind="all")).text()
        assert "💬 lfg (forum) is now left out" in await (await post_raw(client, csrf, "exclude", target="650")).text()
        assert "#general-chat › Need a healer" not in text
        assert "💬 lfg › Need a healer is now left out" in await (await post_raw(client, csrf, "exclude", target="851")).text()
        assert json.loads((await env.db.get_weather(SERVER))["excluded"]) == [650, 851]
        text = await (await client.get(f"/settings/{SERVER}?tab=weather")).text()
        assert "🔊 Raid Comms (voice)</option>" in text
        assert "Watching 🔊 Raid Comms: voice." in await (await post_raw(client, csrf, "watch", target="660", kind="voice")).text()
        assert '<input type="checkbox" name="kind" value="voice"> Voice' in text
        await client.close()
    run(go())


def test_settings_watches_and_exclusions():
    async def go():
        env, row, g, server = await settings_world()
        client, csrf = await logged_in(env, env.admin.id)
        text = await (await client.get(f"/settings/{SERVER}?tab=weather")).text()
        assert "📁 Glacial Garden (category)" in text and "Nothing watched yet." in text
        assert "___hidden___</option>" not in text and "The bot can't see 2 text channels" in text
        # The tick box lists them (marked, told apart by the end of their id) and is remembered after that.
        text = await (await client.get(f"/settings/{SERVER}?tab=weather&hidden=0&hidden=1")).text()   # as the form sends it
        assert "🔒 hidden channel 603 (Discord hides it from the bot)" in text and " checked" in text
        assert "🔒 hidden channel 604" in await (await client.get(f"/settings/{SERVER}?tab=guilds")).text()
        # A watch on one is kept for when the bot can see it; a channel the bot must post in is refused.
        text = await (await post_raw(client, csrf, "watch", target="603", kind="all")).text()
        assert "Watching 🔒 hidden channel 603" in text and "counts nothing until its role" in text
        r = await client.post(f"/settings/{SERVER}/weather", data={"csrf": csrf, "channel": "604", "thresholds": "25,100,300,750"})
        assert "The bot can&#x27;t see that channel" in await r.text()
        await post_raw(client, csrf, "watch/remove", id=str((await env.db.list_watches(SERVER))[-1]["id"]))
        text = await (await client.get(f"/settings/{SERVER}?tab=weather&hidden=0")).text()
        assert "🔒 hidden channel" not in text
        assert "#officers (SNOW officer)" in text and "#apps (SNOW applications)" in text      # always left out

        post = lambda path, **data: client.post(f"/settings/{SERVER}/weather/{path}", data={"csrf": csrf, **data})
        assert "Pick a channel or category" in await (await post("watch", target="", kind="pictures")).text()
        assert "Pick what to count" in await (await post("watch", target="700", kind="smiles")).text()
        text = await (await post("watch", target="700", kind="pictures")).text()
        assert "Watching 📁 Glacial Garden: images." in text
        assert "already counts images" in await (await post("watch", target="700", kind="pictures")).text()
        assert "Watching #general-chat: messages." in await (await post("watch", target="600", kind="messages")).text()
        assert "Watching 📁 Glacial Garden: all." in await (await post("watch", target="700", kind="all")).text()
        watches = await env.db.list_watches(SERVER)
        assert [(w["target_id"], w["kind"]) for w in watches] == [(700, "pictures"), (600, "messages"), (700, "all")]
        text = await (await client.get(f"/settings/{SERVER}?tab=weather")).text()
        assert "📁 Glacial Garden</td>" in text and 'value="pictures" checked> Images' in text   # a row's ticked boxes
        assert 'value="all"' not in text and "<summary>All</summary>" in text                      # "all" = all four ticked
        # Change what a watch counts: messages -> all -> videos; a clash with another watch is refused.
        gc = str(watches[1]["id"])
        assert "#general-chat now counts all (was messages)." in await (await post("watch/change", id=gc, kind="all")).text()
        assert "now counts videos and links (was all)" in await (await post("watch/change", id=gc, kind="videos")).text()
        assert "already counts videos and links" in await (await post("watch/change", id=gc, kind="videos")).text()
        assert "Pick what to count" in await (await post("watch/change", id=gc, kind="nope")).text()
        garden_pics = str(watches[0]["id"])
        text = await (await post("watch/change", id=garden_pics, kind="all")).text()
        assert "already has another watch counting all. Remove one of the two instead." in text
        assert [(w["target_id"], w["kind"]) for w in await env.db.list_watches(SERVER)] == \
            [(700, "pictures"), (600, "videos"), (700, "all")]
        assert "Weather Report watch changed" in [a["action"] for a in await env.db.recent_audit(SERVER, 5)]
        await post("watch/change", id=gc, kind="messages")
        text = await (await post("watch/remove", id=str(watches[1]["id"]))).text()
        assert "Stopped watching #general-chat (messages)." in text
        assert "already removed" in await (await post("watch/remove", id=str(watches[1]["id"]))).text()

        assert "now left out" in await (await post("exclude", target="602")).text()
        assert "already left out" in await (await post("exclude", target="602")).text()
        assert "now left out" in await (await post("exclude", target="700")).text()
        assert json.loads((await env.db.get_weather(SERVER))["excluded"]) == [602, 700]
        assert "counts towards the overall count again" in await (await post("exclude/remove", target="602")).text()
        assert json.loads((await env.db.get_weather(SERVER))["excluded"]) == [700]
        actions = [a["action"] for a in await env.db.recent_audit(SERVER, 10)]
        assert "Weather Report watch added" in actions and "Weather Report: left out of the count" in actions
        await client.close()
    run(go())


def test_admin_role_needs_manage_server():
    async def go():
        env, row, g, server = await settings_world()
        await env.db.set_setting(SERVER, "admin_role_id", 77)
        helper = FakeMember(g, 71)
        await helper.add_roles(g.role(77))                         # a bot admin by role, without Manage Server
        client, csrf = await logged_in(env, 71)
        r = await client.post(f"/settings/{SERVER}/server", data={"csrf": csrf, "audit_channel": "", "stats_channel": "",
                                                                  "admin_role": ""})
        assert "Only members with Manage Server" in await r.text()
        assert (await env.db.get_settings(SERVER))["admin_role_id"] == 77
        await client.close()
    run(go())


def test_settings_save_guild_roles_channels_and_panel():
    async def go():
        env, row, g, server = await settings_world()
        player = FakeMember(g, 80)
        await player.add_roles(g.role(10))
        await env.db.add_member(SERVER, row["id"], 80, "Player", {}, "application", None)
        g.channels[602].sent.clear()
        await env.db.update_guild(row["id"], panel_channel_id=OFFICERS, panel_message_id=4242)
        client, csrf = await logged_in(env, env.admin.id)
        form = {"csrf": csrf, "member_role": "11", "officer_role": "20", "officer_plus_role": "30", "initiate_role": "",
                "applications_channel": str(APPS), "welcome_channel": "601", "officer_channel": str(OFFICERS),
                "panel_channel": "602"}
        text = await (await client.post(f"/settings/{SERVER}/guild/{row['id']}", data=form)).text()
        assert "Member role: @New Member" in text and "Role swaps applied to existing holders: 1" in text
        assert "Welcome channel: #glacial-garden" in text and "Join/Leave panel moved to #new-panel" in text
        assert player.role_ids() == [11]                           # moved from the old member role
        fresh = await env.db.get_guild_by_id(row["id"])
        assert (fresh["member_role_id"], fresh["welcome_channel_id"], fresh["panel_channel_id"]) == (11, 601, 602)
        assert g.channels[602].sent and "embed" in g.channels[602].sent[-1][1]
        g.channels[OFFICERS].messages[4242].delete.assert_awaited()   # old panel removed
        # Unsafe combinations are refused and nothing changes.
        bad = {**form, "member_role": "20"}
        text = await (await client.post(f"/settings/{SERVER}/guild/{row['id']}", data=bad)).text()
        assert "Roles not saved" in text and (await env.db.get_guild_by_id(row["id"]))["member_role_id"] == 11
        text = await (await client.post(f"/settings/{SERVER}/guild/{row['id']}", data=form)).text()
        assert "Nothing changed." in text
        # A guild of another server can't be edited from this one.
        other = await env.db.add_guild(999, row["game_id"], "Elsewhere", 1, 2)
        assert (await client.post(f"/settings/{SERVER}/guild/{other}", data=form)).status == 404
        await client.close()
    run(go())


def test_plain_turns_mentions_into_names():
    g = SimpleNamespace(get_channel=lambda i: SimpleNamespace(name="general") if i == 1 else None,
                        get_role=lambda i: SimpleNamespace(name="Officer"), get_member=lambda i: None)
    assert plain("**Hi** <#1> <@&2> <#9> `x`", g) == "Hi #general @Officer #9 x"


def test_upgrade_from_the_first_weather_report(tmp_path):
    """A database made by the first Weather Report (v18: one Garden and one videos channel) gets the watch table,
    its two channels as watches, and the exclude list."""
    import aiosqlite
    from bot.db import MIGRATIONS, Database

    async def go():
        path = str(tmp_path / "bot.db")
        async with aiosqlite.connect(path) as conn:
            for version in range(1, 19):
                await conn.executescript(MIGRATIONS[version])
                await conn.execute(f"PRAGMA user_version = {version}")
            await conn.execute("INSERT INTO weather (server_id, enabled, channel_id, garden_channel_id, videos_channel_id) "
                               "VALUES (?, 1, 501, 503, 504)", (SERVER,))
            await conn.commit()
        db = await Database.open(path)
        assert [(w["target_id"], w["kind"]) for w in await db.list_watches(SERVER)] == [(503, "pictures"), (504, "videos")]
        w = await db.get_weather(SERVER)
        assert (w["enabled"], w["channel_id"], w["excluded"]) == (1, 501, "[]")
        await db.set_weather(SERVER, excluded="[502]")
        assert (await db.get_weather(SERVER))["excluded"] == "[502]"
        await db.close()
    run(go())


def test_upgrade_lets_older_watch_tables_count_all(tmp_path):
    """A database whose watch table was made before "all" existed (v19) accepts "all" after the upgrade,
    and keeps its watches."""
    import aiosqlite
    import sqlite3
    from bot.db import MIGRATIONS, Database

    async def go():
        path = str(tmp_path / "bot.db")
        async with aiosqlite.connect(path) as conn:
            for version in range(1, 20):
                await conn.executescript(MIGRATIONS[version])
                await conn.execute(f"PRAGMA user_version = {version}")
            await conn.execute("INSERT INTO weather_watches (server_id, target_id, kind) VALUES (?, 700, 'pictures')",
                               (SERVER,))
            with pytest.raises(sqlite3.IntegrityError):
                await conn.execute("INSERT INTO weather_watches (server_id, target_id, kind) VALUES (?, 700, 'all')",
                                   (SERVER,))
            await conn.commit()
        db = await Database.open(path)
        await db.add_watch(SERVER, 700, "all")
        assert [(w["target_id"], w["kind"]) for w in await db.list_watches(SERVER)] == [(700, "pictures"), (700, "all")]
        await db.close()
    run(go())


def test_hidden_channels_are_spotted_on_real_discord_objects():
    """discord.py 2.7 keeps no flags on text channels, so a channel Discord hides from the bot must be spotted by
    its placeholder name or by the bot's own permissions, on real discord.py objects (fakes once hid this)."""
    from unittest.mock import MagicMock
    from bot.cogs.weather import is_hidden

    guild = MagicMock(spec=discord.Guild)
    guild.id, guild.owner_id = 1, 0
    guild.default_role = SimpleNamespace(id=1, permissions=discord.Permissions(view_channel=True, read_message_history=True))
    me = MagicMock()
    me.id, me._roles, me.guild_permissions = 9, [], discord.Permissions(view_channel=True, read_message_history=True)
    guild.me = me
    deny_everyone = [{"id": "1", "type": 0, "allow": "0", "deny": str(1 << 10)}]

    def channel(name, overwrites=(), flags=0, kind=0):
        data = {"id": "500", "type": kind, "name": name, "position": 1, "flags": flags,
                "permission_overwrites": list(overwrites)}
        cls = discord.CategoryChannel if kind == 4 else discord.TextChannel
        return cls(state=MagicMock(), guild=guild, data=data)

    obfuscated = channel("___hidden___", deny_everyone, flags=1 << 17)
    assert not hasattr(obfuscated, "flags")                               # why the flag alone isn't enough
    assert is_hidden(obfuscated)                                          # placeholder name
    assert is_hidden(channel("staff-only", deny_everyone))                # the bot's permissions say no
    assert is_hidden(channel("___hidden___", deny_everyone, flags=1 << 17, kind=4))   # a hidden category
    assert not is_hidden(channel("general"))


# ---- voice ------------------------------------------------------------------------------------------
from bot.cogs.voice import VoiceTracker  # noqa: E402


def vstate(channel):
    return SimpleNamespace(channel=channel)


def iso(moment):
    return weather.utc_iso(moment)


def test_voice_tracker_logs_stays_and_catches_up_after_a_restart():
    async def go():
        env = await weather_env().start()
        g = env.guild
        lobby = Voice(g, 901, "Lobby")
        raid = Voice(g, 902, "Raid Comms")
        stage = Voice(g, 903, "Town Hall", stage=True)
        afk = Voice(g, 904, "AFK")
        g.afk_channel = afk
        for vc in (lobby, raid, stage, afk):
            vc.guild = g
        env.bot.guilds = [g]
        cog = VoiceTracker(env.bot)
        ann = FakeMember(g, 70)
        await cog.on_voice_state_update(ann, vstate(None), vstate(lobby))
        await cog.on_voice_state_update(ann, vstate(lobby), vstate(lobby))      # mute/deafen: nothing new
        await cog.on_voice_state_update(ann, vstate(lobby), vstate(raid))       # move: one closes, one opens
        await cog.on_voice_state_update(ann, vstate(raid), vstate(stage))       # stage: not logged
        rows = await env.db._all("SELECT channel_id, ended_at FROM voice_sessions ORDER BY id")
        assert [r["channel_id"] for r in rows] == [901, 902] and all(r["ended_at"] for r in rows)
        await cog.on_voice_state_update(ann, vstate(stage), vstate(afk))        # AFK: not logged
        assert await env.db.open_voice_sessions(SERVER) == []
        bots = SimpleNamespace(bot=True, id=72, guild=g)
        await cog.on_voice_state_update(bots, vstate(None), vstate(lobby))      # bots: never
        assert await env.db.open_voice_sessions(SERVER) == []

        # A restart: Ann is still in the Lobby (her stay carries on), Bo left while the bot was down (closed at
        # the last heartbeat), Cy joined while it was down (opened now).
        await env.db.open_voice(SERVER, 901, 70, "2026-12-10T10:00:00+00:00")
        await env.db.open_voice(SERVER, 902, 80, "2026-12-10T10:00:00+00:00")
        await env.db.touch_voice("2026-12-10T11:00:00+00:00")
        lobby.members = [ann, SimpleNamespace(bot=False, id=81)]
        await cog.reconcile(g)
        stays = {(r["user_id"], r["channel_id"]): r for r in await env.db._all("SELECT * FROM voice_sessions WHERE started_at LIKE '2026%' OR ended_at IS NULL")}
        assert stays[(70, 901)]["ended_at"] is None
        assert stays[(80, 902)]["ended_at"] == "2026-12-10T11:00:00+00:00"
        assert stays[(81, 901)]["ended_at"] is None
    run(go())


def test_voice_time_in_the_report():
    async def go():
        env = await weather_env().start()
        g = env.guild
        g.members = {}
        open_vc = Voice(g, 901, "Lobby", messages=[msg(), msg()])                      # @everyone sees it
        guild_vc = Voice(g, 902, "Raid Comms", public=False)                           # only the guild's members
        guild_vc.roles_can_see = {10}
        staff_vc = Voice(g, 903, "Officer Comms", public=False, messages=[msg()] * 3)  # private: never counted
        left_out = Voice(g, 904, "Music Bot", )
        for vc in (open_vc, guild_vc, staff_vc, left_out):
            vc.guild = g
        await env.db.add_game(SERVER, "SWGOH", "swgoh")
        game = (await env.db.get_game(SERVER, "SWGOH"))["id"]
        await env.db.add_guild(SERVER, game, "Frost", 10, 20)
        g.role(10)
        await env.db.set_weather(SERVER, excluded=json.dumps([904]))
        await env.db.add_watch(SERVER, 903, "messages")                                # a watch counts it anyway
        await env.db.add_watch(SERVER, 903, "voice")
        day = datetime.datetime(2026, 12, 10, tzinfo=PT)
        at = lambda h, m=0: iso(day + datetime.timedelta(hours=h, minutes=m))
        for user, vc, a, b in [
            (1, 901, at(-1), at(1)),          # started the night before: only the hour after midnight counts
            (2, 901, at(20), at(21, 30)),
            (1, 902, at(19), at(23)),         # 4h in a channel only the guild role sees: public
            (3, 903, at(10), at(12)),         # private: not in the totals
            (4, 904, at(10), at(12)),         # left out
        ]:
            await env.db.open_voice(SERVER, vc, user, a)
            await env.db.close_voice(SERVER, user, b)
        server = SimpleNamespace(**{**g.__dict__, "members": [], "get_channel": g.get_channel, "get_role": g.get_role})
        _, start, end = weather.report_window(NOW)
        stats = await gather(env.bot, server, await env.db.get_weather(SERVER), start, end)
        assert stats.voice_seconds == (60 + 90 + 240) * 60 and stats.voice_people == 2
        assert stats.voice_busiest == (902, 240 * 60)
        assert stats.messages == 2                                  # the Lobby's chat; not the private channel's
        assert stats.watches[1].voice_seconds == 120 * 60 and stats.watches[1].voice_people == 1   # watched staff channel
        lines = {l.key: l.text for l in weather.build_lines(stats)}
        assert lines["voice"] == "🎙️ **2** people spent **6h 30m** in voice\n └ busiest: <#902> (4h)"
        assert "2 messages and 6h 30m in voice across the Academy" in lines["activity"]
        # Voice warms the reading: 2 messages alone are Deep freeze; 390 voice minutes add 78, so 80: Frigid.
        assert weather.activity_units(2, stats.voice_seconds) == 80
        assert lines["activity"].startswith("❄️ **") and "Frigid" in lines["activity"]
        assert lines["watch1"] == "💬 **3** messages in <#903>"                     # Messages: messages only
        assert lines["watch2"] == "🎙️ **2h** in voice in <#903> (1 person)"
    run(go())


def test_voice_durations_and_watch_lines():
    assert [weather.duration(s) for s in (30, 60, 3600, 5400, 34800)] == ["under a minute", "1m", "1h", "1h 30m", "9h 40m"]
    voice = weather.WatchCount("voice", 5, "raid", False, 0, voice_seconds=1500, voice_people=2)
    assert weather.build_lines(weather.Stats(watches=[voice]))[0].text == "🎙️ **25m** in voice in <#5> (2 people)"
    talk = weather.WatchCount("messages", 5, "raid", False, 0, voice_seconds=1500)      # Messages ignores voice
    assert weather.build_lines(weather.Stats(watches=[talk])) == []
    every = weather.WatchCount("all", 9, "Lobby", True, 4, {1: 4}, {"messages": 4}, voice_seconds=600, voice_people=3)
    assert "\u2003└ 🎙️ **10m** in voice (3 people)" in weather.build_lines(weather.Stats(watches=[every]))[0].text
    pics = weather.WatchCount("pictures", 5, "raid", False, 0, voice_seconds=1500)   # an images watch ignores voice
    assert weather.build_lines(weather.Stats(watches=[pics])) == []


def test_upgrade_adds_voice_time_and_keeps_everything(tmp_path):
    """A database at v20 (watches with "all") gets the voice table; its watches are untouched."""
    import aiosqlite
    from bot.db import MIGRATIONS, Database

    async def go():
        path = str(tmp_path / "bot.db")
        async with aiosqlite.connect(path) as conn:
            for version in range(1, 21):
                await conn.executescript(MIGRATIONS[version])
                await conn.execute(f"PRAGMA user_version = {version}")
            await conn.execute("INSERT INTO weather_watches (server_id, target_id, kind) VALUES (?, 700, 'all')", (SERVER,))
            await conn.commit()
        db = await Database.open(path)
        assert [(w["target_id"], w["kind"]) for w in await db.list_watches(SERVER)] == [(700, "all")]
        await db.open_voice(SERVER, 901, 1, "2026-12-10T10:00:00+00:00")
        assert len(await db.open_voice_sessions(SERVER)) == 1
        await db.close_voice(SERVER, 1, "2026-12-10T11:00:00+00:00")
        assert await db.prune_voice("2026-12-11T00:00:00+00:00") == 1
        await db.close()
    run(go())



def test_upgrade_lets_watches_count_voice(tmp_path):
    """A database at v21 (voice log, watches without "voice") accepts voice watches after the upgrade."""
    import aiosqlite
    import sqlite3
    from bot.db import MIGRATIONS, Database

    async def go():
        path = str(tmp_path / "bot.db")
        async with aiosqlite.connect(path) as conn:
            for version in range(1, 22):
                await conn.executescript(MIGRATIONS[version])
                await conn.execute(f"PRAGMA user_version = {version}")
            await conn.execute("INSERT INTO weather_watches (server_id, target_id, kind) VALUES (?, 700, 'all')", (SERVER,))
            with pytest.raises(sqlite3.IntegrityError):
                await conn.execute("INSERT INTO weather_watches (server_id, target_id, kind) VALUES (?, 700, 'voice')", (SERVER,))
            await conn.execute("INSERT INTO voice_sessions (server_id, channel_id, user_id, started_at, last_seen) "
                               "VALUES (?, 901, 1, 'a', 'a')", (SERVER,))
            await conn.commit()
        db = await Database.open(path)
        await db.add_watch(SERVER, 700, "voice")
        assert [(w["target_id"], w["kind"]) for w in await db.list_watches(SERVER)] == [(700, "all"), (700, "voice")]
        assert len(await db.open_voice_sessions(SERVER)) == 1          # the voice log is untouched
        await db.close()
    run(go())


def test_watch_kinds_can_be_combined():
    from bot.db import join_kinds, parse_kinds
    assert join_kinds(["voice", "messages"]) == "messages,voice" and join_kinds(["messages"]) == "messages"
    assert join_kinds(["voice", "pictures", "videos", "messages"]) == "all" and parse_kinds("all") == (
        "pictures", "videos", "messages", "voice")
    for bad in ("", "smiles", "messages,smiles"):
        with pytest.raises(ValueError):
            parse_kinds(bad)
    # One line per watch, shaped like the old "all" line but with only the ticked parts.
    both = weather.WatchCount("messages,voice", 5, "raid", False, 7, {5: 7}, {"messages": 7}, voice_seconds=1500, voice_people=2)
    assert weather.build_lines(weather.Stats(watches=[both]))[0].text == "❄️ <#5>: 💬 **7** messages · 🎙️ **25m** in voice"
    quiet = weather.WatchCount("messages,voice", 5, "raid", False, 0, voice_seconds=1500)
    assert weather.build_lines(weather.Stats(watches=[quiet]))[0].text == "❄️ <#5>: 🎙️ **25m** in voice"
    no_images = weather.WatchCount("videos,messages", 5, "raid", False, 4, {5: 4}, {"pictures": 9, "videos": 1, "messages": 4})
    assert weather.build_lines(weather.Stats(watches=[no_images]))[0].text == "❄️ <#5>: 🎬 **1** video or link · 💬 **4** messages"


def test_settings_tick_several_kinds():
    async def go():
        env, row, g, server = await settings_world()
        client, csrf = await logged_in(env, env.admin.id)
        post = lambda path, **data: client.post(f"/settings/{SERVER}/weather/{path}", data={"csrf": csrf, **data})
        # Boxes ticked in any order make one watch holding the set; none ticked is refused.
        assert "Watching #general-chat: messages and voice." in await (await post("watch", target="600", kind=["voice", "messages"])).text()
        assert "Pick what to count" in await (await client.post(f"/settings/{SERVER}/weather/watch",
                                                                 data={"csrf": csrf, "target": "700"})).text()
        watches = await env.db.list_watches(SERVER)
        assert [(w["target_id"], w["kind"]) for w in watches] == [(600, "messages,voice")]
        text = await (await client.get(f"/settings/{SERVER}?tab=weather")).text()
        assert 'value="messages" checked' in text and 'value="voice" checked' in text and 'value="pictures" checked' not in text
        assert "<summary>Messages and voice</summary>" in text
        wid = str(watches[0]["id"])
        assert "already counts messages and voice" in await (await post("watch/change", id=wid, kind=["messages", "voice"])).text()
        assert "now counts images and messages (was messages and voice)" in await (
            await post("watch/change", id=wid, kind=["pictures", "messages"])).text()
        assert "now counts all (was images and messages)" in await (
            await post("watch/change", id=wid, kind=["pictures", "videos", "messages", "voice"])).text()
        assert [w["kind"] for w in await env.db.list_watches(SERVER)] == ["all"]
        await client.close()
    run(go())


def test_blank_line_before_the_watched_channels():
    from datetime import date
    lines = [weather.Line("livestreams", "🔴 **3** live streams", 3), weather.Line("watch1", "📂 **Hall**", 1),
             weather.Line("watch2", "📂 **Garden**", 1), weather.Line("busiest", "🔥 busiest", 1)]
    quips = {"opener": "Hi", "summary": "s", "signoff": "bye"}
    text = weather.build_embed(lines, quips, date(2026, 12, 16), date(2026, 12, 15)).description
    assert "live streams\n\n📂 **Hall**\n📂 **Garden**\n🔥 busiest" in text


# ---- promotions and top emotes -----------------------------------------------------------------------------
TITLED = ("❄️ Ding!\n<@111> is now Rank 4 in The Arctic Academy.\n📜 By frosty decree, <@111> has earned the title of "
          "**Tundra Thief**!\n*But the meme vault remains sealed until you reach **Shiver Sentinel**.*")
UNTITLED = "❄️ Ding!\n<@222> is now Rank 23 in The Arctic Academy.\nThe Academy doors creak open to deeper knowledge."


def test_promotions_are_read_from_rank_up_embeds():
    assert weather.parse_promotion(TITLED) == (111, "Tundra Thief")          # the title, not the later bold text
    assert weather.parse_promotion(UNTITLED) == (222, "23")                  # no title: the rank number
    assert weather.parse_promotion("Ding! <@5> got something") is None       # neither title nor rank
    assert weather.parse_promotion("Rank 4 **Thing**") is None               # nobody mentioned
    assert weather.parse_promotion(None) is None
    stats = weather.Stats(promotions=[(111, "Tundra Thief"), (222, "23")])
    assert weather.build_lines(stats)[0].text == "🏅 **Promotions:** <@111> > Tundra Thief, <@222> > 23"
    many = weather.Stats(promotions=[(i, "2") for i in range(1, 9)])
    assert weather.build_lines(many)[0].text.endswith("<@6> > 2 and 2 more")


def test_top_emotes_count_text_and_reactions():
    text = "❄️ hi 😂😂 → ™ ✔ <:poggers:123456789012345678> 👍🏽 ❤️‍🔥 🇨🇦 1️⃣ ✨"
    assert weather.emotes_in(text) == ["❄️", "😂", "😂", "<:poggers:123456789012345678>", "👍🏽", "❤️\u200d🔥", "🇨🇦",
                                       "1️⃣", "✨️"]
    from bot.cogs.weather import count_emotes
    custom = SimpleNamespace(id=123456789012345678, name="poggers", animated=False)
    message = SimpleNamespace(content="😂 ❄ ❄️", reactions=[SimpleNamespace(emoji="👌", count=3),
                                                             SimpleNamespace(emoji=custom, count=2),
                                                             SimpleNamespace(count=9)])           # no emoji: ignored
    tally = {}
    count_emotes(message, tally)
    assert tally == {"😂": 1, "❄️": 1, "👌": 3, "<:poggers:123456789012345678>": 2}
    tally.update({"❄️": 5, "😂": 5})
    assert weather.top_emotes(tally, [123456789012345678]) == ["😂", "❄️", "👌"]      # a tie: first seen wins
    assert weather.top_emotes(tally, []) == ["😂", "❄️", "👌"] and "<:poggers" not in "".join(weather.top_emotes(tally, []))
    assert weather.top_emotes({"😂": 1}, []) == ["😂"]
    assert weather.build_lines(weather.Stats(emotes=["❄️", "😂", "👌"]))[0].text == "🎭 **Top Emotes:** ❄️😂👌"


def test_gemini_is_not_told_the_emotes():
    stats = weather.Stats(messages=5, emotes=["❄️"], promotions=[(1, "Tundra Thief")])
    facts = weather.facts_for_ai(weather.build_lines(stats), stats, datetime.date(2026, 12, 11))["facts"]
    assert "emotes" not in facts and facts["promotions"] == 1 


def test_read_promotions_only_takes_the_rank_up_bot():
    from bot.cogs.weather import read_promotions

    def post(author, text, when=YESTERDAY, app=None):
        return SimpleNamespace(author=SimpleNamespace(id=author, bot=True, name=f"bot{author}"), created_at=when,
                               application_id=app, content="", components=[], webhook_id=None,
                               embeds=[SimpleNamespace(description=text)] if text else [])

    async def go():
        env = await weather_env().start()
        g = env.guild
        g.members = {}
        g.get_member = lambda i: object() if i in (111, 222) else None          # 333 has left
        Text(g, 900, "rank-ups", messages=[
            post(42, TITLED), post(42, UNTITLED), post(43, UNTITLED.replace("222", "111")),   # 43: another bot
            post(99, UNTITLED.replace("222", "333"), app=42),   # user id 99, application id 42: still the bot
            post(42, TITLED.replace("Tundra Thief", "Frost Sage")),
            post(42, None), post(42, UNTITLED, when=NOW),                                       # no embed; today
        ])
        _, start, end = weather.report_window(NOW)
        off = {"rankup_channel_id": None, "rankup_bot_id": 42}
        assert await read_promotions(g, off, start, end) == ([], "")                   # needs a channel and a bot
        on = {"rankup_channel_id": 900, "rankup_bot_id": 42}
        people, note = await read_promotions(g, on, start, end)
        assert people == [(111, "Frost Sage"), (222, "23")]
        assert "6 messages" in note and "5 from the rank-up bot" in note and "bot43 (43) x1" in note and "3 promotions read, 2 shown" in note
    run(go())


def test_settings_save_rankups():
    async def go():
        env, row, g, server = await settings_world()
        client, csrf = await logged_in(env, env.admin.id)
        url = f"/settings/{SERVER}/weather/rankups"
        r = await client.post(url, data={"csrf": csrf, "channel": "601", "bot_id": "12ab"})
        assert "17 to 19 digits" in await r.text() and (await env.db.get_weather(SERVER))["rankup_bot_id"] is None
        r = await client.post(url, data={"csrf": csrf, "channel": "601", "bot_id": ""})
        assert "stays off until both are set" in await r.text()
        r = await client.post(url, data={"csrf": csrf, "channel": "601", "bot_id": "1234567890123456789"})
        text = await r.text()
        assert "Saved." in text and "Rank-up channel: #glacial-garden" in text
        w = await env.db.get_weather(SERVER)
        assert (w["rankup_channel_id"], w["rankup_bot_id"]) == (601, 1234567890123456789)
        r = await client.post(url, data={"csrf": csrf, "channel": "601", "bot_id": "1234567890123456789"})
        assert "Nothing changed." in await r.text()
        await client.close()
    run(go())


# ---- change from the day before ----------------------------------------------------------------------------
def test_temperature_change_text():
    assert weather.change_text(-8, None) == ""
    assert weather.change_text(-5, -8) == " (+3° from the day before)"
    assert weather.change_text(-12, -8) == " (-4° from the day before)"
    assert weather.change_text(-8, -8) == " (same as the day before)"
    stats = weather.Stats(messages=120)
    assert weather.day_temperature(stats) == -14 and weather.day_temperature(weather.Stats()) is None
    assert weather.build_lines(stats, previous=-20)[0].text.startswith("🌨️ **-14°C, Crisp** (+6° from the day before): 120")
    assert weather.build_lines(stats)[0].text.startswith("🌨️ **-14°C, Crisp**: 120")


def test_report_compares_with_the_last_real_report_only():
    from bot.cogs.weather import make_report

    async def go():
        env, g, server, general = await report_world()
        server.id = SERVER

        async def report(test=False):
            embed = await make_report(env.bot, server, await env.db.get_weather(SERVER), now=NOW, test=test)
            return embed.description

        assert "from the day before" not in await report()                 # nothing saved yet
        w = await env.db.get_weather(SERVER)
        assert w["last_temp_date"] == "2026-12-10" and isinstance(w["last_temp"], int)   # yesterday's date and temperature
        await env.db.set_weather(SERVER, last_temp=-30, last_temp_date="2026-12-09")     # the day before yesterday
        text = await report(test=True)
        assert "from the day before)" in text and "(+" in text
        assert (await env.db.get_weather(SERVER))["last_temp_date"] == "2026-12-09"      # a test report saves nothing
        await env.db.set_weather(SERVER, last_temp_date="2026-12-07")                     # an older one: no comparison
        assert "from the day before" not in await report(test=True)
    run(go())


def test_logo_is_the_bots_avatar():
    async def go():
        env = await weather_env().start()
        calls = []

        class Avatar:
            key = "abc"

            def with_format(self, f): return self
            def with_size(self, s): return self

            async def read(self):
                calls.append(1)
                return b"\x89PNG-bytes"
        env.bot.user = SimpleNamespace(display_avatar=Avatar())
        app = WebApp(env.bot, WebConfig("http://test", "1", "x", SECRET))
        client = TestClient(TestServer(app.app))
        await client.start_server()
        r = await client.get("/logo.png")
        assert r.status == 200 and r.content_type == "image/png" and await r.read() == b"\x89PNG-bytes"
        await client.get("/logo.png")
        assert len(calls) == 1                                       # kept until the avatar changes
        page = web.page("T", "x").text
        assert 'rel="icon" href="/logo.png"' in page and '<img class="logo" src="/logo.png"' in page
        env.bot.user = SimpleNamespace(display_avatar=None)
        app._logo = (None, b"")
        assert (await client.get("/logo.png")).status == 404
        await client.close()
    run(go())


def test_rank_ups_in_the_newer_component_layout():
    """Icecrest posts its rank-ups as a container (coloured bar, thumbnail) with no embed: the text is in components."""
    from bot.cogs.weather import message_texts
    from discord.components import Container, SectionComponent, TextDisplay
    text = TextDisplay.__new__(TextDisplay)
    text.content = "❄️ Ding!\n<@555> is now Rank 4 in The Arctic Academy."
    title = TextDisplay.__new__(TextDisplay)
    title.content = "📜 By frosty decree, <@555> has earned the title of **Tundra Thief**!"
    section = SectionComponent.__new__(SectionComponent)
    section.children, section.accessory = [text], None
    box = Container.__new__(Container)
    box.children = [section, title]
    message = SimpleNamespace(embeds=[], components=[box], content="")
    texts = message_texts(message)
    assert len(texts) == 1 and weather.parse_promotion(texts[0]) == (555, "Tundra Thief")
    assert message_texts(SimpleNamespace(embeds=[], components=[], content="")) == []
