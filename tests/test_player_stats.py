"""/player stats: character card for a current member of the caller's WoW: Forever guild.

Battle.net is faked. The profile, professions and statistics layouts are copied from a live
answer for a real character (2026-11-14).
"""
import re

import pytest

from bot import checkers
from bot.cogs.player import PlayerStats, build_embed
from bot.cogs.players import Players
from bot.cogs.settings import ConfigCog
from bot.common import BotError

from .test_phase1 import SERVER, Env, FakeMember, run
from .test_phase2 import setup_guild

LINK = "eu:frost-wardens"


def member(name, surname, level, rank=3):
    return {
        "character": {"name": name, "surname": surname, "slug": f"{name}-{surname}".lower(), "id": 1, "level": level},
        "rank": rank,
    }


ROSTER = {
    "guild": {"name": "Frost Wardens", "id": 42},
    "members": [
        member("Thunder", "Starlord", 60, 0),
        member("Jaina", "Proudmoore", 44),
        member("Thunder", "Bluff", 12),          # in game, never registered with the bot
        member("Newbie", "Low", 5),               # below level 10
        member("Ghost", "Profile", 30),           # roster says 30 but Battle.net has no profile
    ],
}


def profile(name, surname, level, race="Undead", faction="Horde"):
    return {
        "name": name, "surname": surname, "level": level,
        "race": {"name": race, "id": 5}, "faction": {"type": faction.upper(), "name": faction},
        "character_class": {"name": "Priest", "id": 5},
    }


STATS = {
    "categories": [
        {"name": "Kills", "statistics": [{"id": 1, "name": "Total kills", "quantity": 2345.0},
                                          {"id": 2, "name": "Total kills that grant experience or honor", "quantity": 2203.0}],
         "sub_categories": [
             {"name": "Honorable Kills", "statistics": [{"id": 3, "name": "Total Honorable Kills", "quantity": 158.0}]},
             {"name": "Creatures", "statistics": [{"id": 4, "name": "Creatures killed", "quantity": 2178.0}]},
         ]},
        {"name": "Deaths", "statistics": [{"id": 5, "name": "Total deaths", "quantity": 16.0}]},
        {"name": "Player vs. Player", "sub_categories": [
            {"name": "Battlegrounds", "statistics": [{"id": 6, "name": "Deaths in Warsong Gulch", "quantity": 3.0}]}]},
        {"name": "Quests", "statistics": [{"id": 7, "name": "Quests completed", "quantity": 450.0}]},
    ]
}
PROFS = {"primaries": [
    {"profession": {"name": "Tailoring", "id": 197}, "tiers": [{"skill_points": 108, "max_skill_points": 150}]},
    {"profession": {"name": "Enchanting", "id": 333}, "tiers": [{"skill_points": 134, "max_skill_points": 150}]},
], "secondaries": []}
MEDIA = {"assets": [{"key": "main-raw", "value": "https://x/main.png"}, {"key": "avatar", "value": "https://x/avatar.png"}]}


class FakeBattleNet:
    def __init__(self):
        self.calls = []

    async def get(self, region, path):
        self.calls.append(path)
        if path == "/data/wow/guild/frost-wardens/roster":
            return 200, ROSTER
        parts = path.split("/")  # '', profile, wow, character, slug[, rest...]
        slug, rest = parts[4], "/".join(parts[5:])
        if slug == "ghost-profile":
            return 404, {"code": 404}
        first, _, surname = slug.partition("-")
        lvl = {"thunder-starlord": 60, "jaina-proudmoore": 44, "thunder-bluff": 12, "newbie-low": 5}.get(slug)
        if lvl is None:
            return 404, {"code": 404}
        if rest == "":
            return 200, profile(first.title(), surname.title(), lvl)
        if rest == "professions":
            return 200, PROFS
        if rest == "achievements/statistics":
            return 200, STATS
        if rest == "pvp-summary":
            return 200, {"honorable_kills": 158, "pvp_rank": 6 if slug == "jaina-proudmoore" else 0}
        if rest == "character-media":
            return 200, MEDIA
        return 404, {}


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
    row = await env.db.get_guild(SERVER, "Wardens")
    players = Players(env.bot)
    users = {}
    for uid, (first, surname) in {300: ("Thunder", "Starlord"), 301: ("Jaina", "Proudmoore"), 302: ("Ghost", "Profile")}.items():
        users[uid] = FakeMember(env.guild, uid)
        await players.addplayer.callback(players, env.interaction(env.admin), first, "Wardens", users[uid], surname)
    return env, row, users


def card_text(interaction):
    embed = interaction.followup.send.call_args.kwargs["embed"]
    fields = {f.name: f.value for f in embed.fields}
    return embed, fields


def test_main_character_card_and_layout():
    async def go():
        env, row, users = await world()
        cog = PlayerStats(env.bot)
        i = env.interaction(users[301])
        # Asking about another Discord member shows their main; no guild is named anywhere.
        await cog.stats.callback(cog, i, users[300], None)
        embed, f = card_text(i)
        assert embed.title == "🛡️ Thunder Starlord"
        assert "Frost Wardens" in embed.description
        assert f["⭐ Level"] == "60" and f["🧬 Race"] == "Undead" and f["🎓 Class"] == "Priest"
        assert embed.description.startswith("🔴 Horde · **Frost Wardens**")
        assert f["📚 Primary Professions"] == "🛠️ Tailoring: 108/150\n🛠️ Enchanting: 134/150"
        assert f["📊 Kills"] == "🎖️ PvP Rank: Civilian\n⚔️ Honorable Kills: 158\n💀 Total Kills: 2,345\n🐺 Creature Kills: 2,178"
        assert embed.thumbnail.url == "https://x/avatar.png"
        # The armory link is the last thing on the card.
        assert embed.fields[-1].name == "🔗 Armory"
        assert "(https://armorywowforever.com/c/forever/eu/normal/Thunder-Starlord)" in embed.fields[-1].value
        # Posted for everyone to see.
        assert not i.followup.send.call_args.kwargs.get("ephemeral")
        i.response.defer.assert_awaited_with(thinking=True)

        # No arguments: yourself.
        i = env.interaction(users[300])
        await cog.stats.callback(cog, i, None, None)
        assert card_text(i)[0].title == "🛡️ Thunder Starlord"

    run(go())


def test_search_by_name_alt_and_unregistered_roster_member():
    async def go():
        env, row, users = await world()
        cog = PlayerStats(env.bot)

        # Exact in-game name of a registered main.
        i = env.interaction(users[300])
        await cog.stats.callback(cog, i, None, "jaina proudmoore")
        embed, f = card_text(i)
        assert embed.title == "🛡️ Jaina Proudmoore"
        assert "🎖️ PvP Rank: Stone Guard (rank 6)" in f["📊 Kills"]

        # Part of a name works when only one player matches.
        i = env.interaction(users[300])
        await cog.stats.callback(cog, i, None, "Jaina")
        assert card_text(i)[0].title == "🛡️ Jaina Proudmoore"

        # In the in-game guild but never registered with the bot: still shown.
        i = env.interaction(users[300])
        await cog.stats.callback(cog, i, None, "Thunder Bluff")
        embed, f = card_text(i)
        assert embed.title == "🛡️ Thunder Bluff" and f["⭐ Level"] == "12"

        # An alt resolves to its own character and says whose alt it is.
        await env.db.add_alt(SERVER, row["id"], 301, "Thunder Bluff", {}, 301)
        i = env.interaction(users[300])
        await cog.stats.callback(cog, i, None, "Thunder Bluff")
        embed, _ = card_text(i)
        assert embed.title == "🛡️ Thunder Bluff" and "Alt of <@301>" in embed.description

    run(go())


def test_errors():
    async def go():
        env, row, users = await world()
        cog = PlayerStats(env.bot)

        async def fails(user, member_arg, name, match):
            """The error is private: raised before the reply starts, or sent ephemeral after
            the public "thinking" message has been deleted."""
            i = env.interaction(user)
            try:
                await cog.stats.callback(cog, i, member_arg, name)
            except BotError as exc:
                assert re.search(match, str(exc)), str(exc)
                return i
            i.delete_original_response.assert_awaited()
            args, kwargs = i.followup.send.call_args
            assert kwargs["ephemeral"] is True and "embed" not in kwargs
            assert re.search(match, args[0]), args[0]
            return i

        # Not in a WoW guild at all.
        outsider = FakeMember(env.guild, 399)
        await fails(outsider, None, "Thunder Starlord", "members of a WoW: Forever guild")
        # Both options given.
        await fails(users[300], users[301], "x", "not both")
        # Nobody by that name, in the bot or in the in-game guild.
        await fails(users[300], None, "Arthas Menethil", "No current member of your guild matches")
        # A Discord member with no registration.
        await fails(users[300], outsider, None, "isn't registered")
        # More than one match.
        await fails(users[300], None, "o", "More than one player matches")
        # Registered with the bot but no longer on the in-game roster.
        # Below level 10.
        await fails(users[300], None, "Newbie Low", "level 5")
        # On the roster but Battle.net has no profile.
        await fails(users[300], users[302], None, "No stats for \\*\\*Ghost Profile\\*\\*")

    run(go())


def test_registered_but_left_the_game():
    async def go():
        env, row, users = await world()
        gone = FakeMember(env.guild, 303)
        players = Players(env.bot)
        await players.addplayer.callback(players, env.interaction(env.admin), "Arthas", "Wardens", gone, "Menethil")
        cog = PlayerStats(env.bot)
        i = env.interaction(users[300])
        await cog.stats.callback(cog, i, gone, None)
        assert "isn't a current member of **Wardens** in game" in i.followup.send.call_args.args[0]

    run(go())


def test_armory_url():
    from bot.checkers.wowforever import armory_url

    assert armory_url("us", "Normal", "Crysania Storm") == "https://armorywowforever.com/c/forever/us/normal/Crysania-Storm"
    assert armory_url("eu", "", "Jaina  Proudmoore") == "https://armorywowforever.com/c/forever/eu/normal/Jaina-Proudmoore"


def test_rank_titles():
    from bot.checkers.wowforever import rank_title

    assert rank_title(0, "Horde") == "Civilian" and rank_title(0, "Alliance") == "Civilian"
    assert rank_title(6, "Alliance") == "Knight (rank 6)"
    assert rank_title(14, "Horde") == "High Warlord (rank 14)"
    assert rank_title(15, "Horde") == "Rank 15" and rank_title(None, "Horde") == "unknown"


def test_embed_handles_missing_numbers():
    from bot.checkers.wowforever import CharacterCard

    embed = build_embed(CharacterCard(name="Lone Wolf", level=20, race="Orc", faction="Horde"), "Wardens", "us")
    f = {x.name: x.value for x in embed.fields}
    assert f["📚 Primary Professions"] == "🛠️ None learned yet"
    assert "Honorable Kills: unknown" in f["📊 Kills"]


def test_stats_channel_limit():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    async def go():
        env, row, users = await world()
        cog, cfg = PlayerStats(env.bot), ConfigCog(env.bot)
        channel = MagicMock()
        channel.id, channel.mention = 555, "<#555>"
        channel.permissions_for.return_value = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)

        # Only admins set it.
        with pytest.raises(BotError, match="Only server admins"):
            await cfg.statschannel.callback(cfg, env.interaction(users[300]), channel)
        i = env.interaction(env.admin)
        await cfg.statschannel.callback(cfg, i, channel)
        assert "only be used in <#555>" in i.response.send_message.call_args.args[0]
        assert (await env.db.get_settings(SERVER))["stats_channel_id"] == 555

        # The channel exists in the fake guild, so the limit applies.
        env.guild.channel(555)
        for other, ok in ((444, False), (555, True)):
            i = env.interaction(users[300])
            i.channel_id = other
            if ok:
                await cog.stats.callback(cog, i, None, None)
                assert i.followup.send.call_args.kwargs["embed"].title == "🛡️ Thunder Starlord"
            else:
                with pytest.raises(BotError, match="Please use `/player stats` in <#555>"):
                    await cog.stats.callback(cog, i, None, None)
                i.response.defer.assert_not_awaited()

        # A thread inside the allowed channel counts too.
        i = env.interaction(users[300])
        i.channel_id, i.channel = 777, SimpleNamespace(parent_id=555)
        await cog.stats.callback(cog, i, None, None)
        assert "embed" in i.followup.send.call_args.kwargs

        # Cleared again: anywhere works.
        await cfg.statschannel.callback(cfg, env.interaction(env.admin), None)
        i = env.interaction(users[300])
        i.channel_id = 444
        await cog.stats.callback(cog, i, None, None)
        assert "embed" in i.followup.send.call_args.kwargs

    run(go())


def test_time_in_guild_on_card_and_whois(monkeypatch):
    import datetime

    from bot import tenure
    from bot.cogs.rostercheck import RosterCheck

    async def go():
        env, row, users = await world()
        env.bot.guilds = [env.guild]
        day = {"now": datetime.date(2026, 11, 1)}
        monkeypatch.setattr("bot.cogs.rostercheck._today", lambda: day["now"])
        monkeypatch.setattr(tenure, "today", lambda: day["now"])
        cog, whois = PlayerStats(env.bot), Players(env.bot)

        # No daily check has run yet, so the first lookup takes the baseline itself.
        assert await env.db.get_snapshot(row["id"]) is None
        i = env.interaction(users[301])
        await cog.stats.callback(cog, i, users[300], None)
        assert card_text(i)[1]["📅 Time in the guild"] == "since tracking began (2026-11-01)"
        assert await env.db.get_snapshot(row["id"]) is not None

        await RosterCheck(env.bot).run_all()                  # the daily run then compares against it, silently

        day["now"] = datetime.date(2026, 11, 14)
        i = env.interaction(users[301])
        await cog.stats.callback(cog, i, users[300], None)
        assert card_text(i)[1]["📅 Time in the guild"] == "at least 13 days (tracked since 2026-11-01)"

        i = env.interaction(env.admin)
        await whois.whois.callback(whois, i, users[301])
        assert "Jaina Proudmoore" in i.response.send_message.call_args.args[0]
        assert "· in the guild at least 13 days (tracked since 2026-11-01)" in i.response.send_message.call_args.args[0]

    run(go())


def test_deaths_and_quests_before_60_with_ranks():
    async def go():
        env, row, users = await world()
        cog = PlayerStats(env.bot)
        gid = row["id"]
        # Recorded when each character reached 60: Jaina fewest deaths, Thunder most quests.
        await env.db.add_level60(gid, "jaina-proudmoore", "Jaina Proudmoore", 5, 700, True, 301, False, {}, honorable_kills=900)
        await env.db.add_level60(gid, "thunder-starlord", "Thunder Starlord", 12, 800, False, 300, False, {}, honorable_kills=300)
        await env.db.add_level60(gid, "someone-else", "Someone Else", 40, 100, True, None, False, {}, honorable_kills=50)

        i = env.interaction(users[300])
        await cog.stats.callback(cog, i, None, None)
        _, f = card_text(i)
        assert f["☠️ Deaths before 60"] == (
            "**12** (includes battleground deaths)\n🏆 #2 of 3 on the Hall of Fewest Deaths"
        )
        assert f["📜 Quests Completed before 60"] == "**800**\n📜 #1 of 3 for most quests"
        assert f["⚔️ Honorable Kills before 60"] == "**300**\n⚔️ #2 of 3 for most honorable kills"

        # Recorded before honorable kills were tracked: no value, and no rank.
        await env.db.add_level60(gid, "old-record", "Old Record", 70, 50, True, None, False, {})
        i = env.interaction(users[300])
        await env.db.conn.execute("UPDATE level60 SET honorable_kills = NULL WHERE char_key = 'thunder-starlord'")
        await env.db.conn.commit()
        await cog.stats.callback(cog, i, None, None)
        _, f = card_text(i)
        assert f["⚔️ Honorable Kills before 60"] == "unknown (recorded before this was tracked)"

    run(go())


def test_before_60_for_characters_without_a_record():
    async def go():
        env, row, users = await world()
        cog = PlayerStats(env.bot)

        # Level 60 on the roster but never seen reaching it: their current values instead.
        i = env.interaction(users[300])
        await cog.stats.callback(cog, i, None, None)
        _, f = card_text(i)
        why = "Not recorded: they were already 60 before tracking began."
        assert f["☠️ Deaths before 60"] == f"{why} Currently at: 13 deaths (not counting battlegrounds)"
        assert f["📜 Quests Completed before 60"] == f"{why} Currently at: 450 quests"
        assert f["⚔️ Honorable Kills before 60"] == f"{why} Currently at: 158 honorable kills"

        # Still levelling.
        i = env.interaction(users[301])
        await cog.stats.callback(cog, i, None, None)
        _, f = card_text(i)
        assert f["☠️ Deaths before 60"] == "Not level 60 yet. Currently at: 13 deaths (not counting battlegrounds)"
        assert f["⚔️ Honorable Kills before 60"] == "Not level 60 yet. Currently at: 158 honorable kills"

    run(go())
