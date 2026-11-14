"""/alt: alts can only be added after the main is on the roster."""
import pytest

from bot.cogs.alts import Alts
from bot.cogs.players import Players
from bot.common import BotError
from bot.cogs.rostercheck import compare
from bot.checkers import Roster, RosterEntry
from bot.checkers import CHECKERS

from .test_phase1 import SERVER, Env, FakeMember, run
from .test_phase2 import officer_of, setup_guild


def test_alt_rules_and_cleanup():
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        alts, players = Alts(env.bot), Players(env.bot)
        officer = await officer_of(env, row)
        kirk, spock, nosy = FakeMember(env.guild, 300), FakeMember(env.guild, 301), FakeMember(env.guild, 399)

        # Not registered yet: refused, for the player and for an officer acting for them.
        with pytest.raises(BotError, match="isn't registered"):
            await alts.add.callback(alts, env.interaction(kirk), "SNOW", "KirkAlt", None, None)
        with pytest.raises(BotError, match="isn't registered"):
            await alts.add.callback(alts, env.interaction(officer), "SNOW", "KirkAlt", None, kirk)

        await players.addplayer.callback(players, env.interaction(officer), "Kirk", "SNOW", kirk, None)
        await players.addplayer.callback(players, env.interaction(officer), "Spock", "SNOW", spock, None)

        # The player adds their own alts.
        i = env.interaction(kirk)
        await alts.add.callback(alts, i, "SNOW", "  Kirk   Two ", None, None)
        assert "alt of <@300>" in i.followup.send.call_args.args[0]
        await alts.add.callback(alts, env.interaction(kirk), "SNOW", "Kirk3", None, None)
        assert [a["ingame_name"] for a in await env.db.alts_of_member(row["id"], kirk.id)] == ["Kirk Two", "Kirk3"]

        # Names can't clash with any main or alt in the guild, ignoring case.
        for taken in ("spock", "KIRK TWO", "kirk"):
            with pytest.raises(BotError, match="already registered"):
                await alts.add.callback(alts, env.interaction(spock), "SNOW", taken, None, None)

        # Strangers can't touch someone else's alts; officers can.
        with pytest.raises(BotError, match="manage other people"):
            await alts.add.callback(alts, env.interaction(spock), "SNOW", "Sneaky", None, kirk)
        with pytest.raises(BotError, match="manage other people"):
            await alts.remove.callback(alts, env.interaction(spock), "SNOW", "Kirk3", kirk)
        await alts.add.callback(alts, env.interaction(officer), "SNOW", "Spock Two", None, spock)
        assert len(await env.db.alts_of_member(row["id"], spock.id)) == 1

        # list and roster show them.
        i = env.interaction(kirk)
        await alts.list.callback(alts, i, "SNOW", None)
        text = i.response.send_message.call_args.args[0]
        assert "**Kirk** (main)" in text and "Kirk Two (alt)" in text
        i = env.interaction(officer)
        await players.roster.callback(players, i, "SNOW")
        assert "alts: Kirk Two, Kirk3" in i.response.send_message.call_args.kwargs["embed"].description

        # Remove: only the owner's own alt, by name.
        with pytest.raises(BotError, match="no alt called"):
            await alts.remove.callback(alts, env.interaction(kirk), "SNOW", "Spock Two", None)
        await alts.remove.callback(alts, env.interaction(kirk), "SNOW", "kirk3", None)
        assert [a["ingame_name"] for a in await env.db.alts_of_member(row["id"], kirk.id)] == ["Kirk Two"]

        # Removing the main removes the alts, and the name is free again.
        i = env.interaction(officer)
        await players.removeplayer.callback(players, i, "SNOW", kirk)
        assert "alt(s) were removed too" in i.response.send_message.call_args.args[0]
        assert await env.db.list_alts(row["id"]) == [await env.db.get_alt(row["id"], "Spock Two")]

    run(go())


def test_roster_check_counts_alts():
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        await env.db.add_member(SERVER, row["id"], 300, "Kirk", {}, "manual", 1)
        await env.db.add_alt(SERVER, row["id"], 300, "Kirk Two", {}, 1)
        await env.db.add_alt(SERVER, row["id"], 300, "Ghost", {}, 1)
        kirk = FakeMember(env.guild, 300)
        await kirk.add_roles(env.guild.role(10))

        class Fake(CHECKERS["stfc"].__class__):
            async def fetch(self, link):
                return Roster("Fake", 1, [RosterEntry("Kirk"), RosterEntry("Kirk Two"), RosterEntry("Stranger")])

        CHECKERS["stfc"], saved = Fake(), CHECKERS["stfc"]
        try:
            await env.db.update_guild(row["id"], ingame_link="1:1")
            full = await env.db.get_guild_by_id(row["id"])
            c = await compare(env.bot, env.guild, full)
        finally:
            CHECKERS["stfc"] = saved
        assert c.unregistered_in_game == ["Stranger"]  # Kirk Two is an alt, not "unregistered"
        assert c.not_in_game == [(300, "Ghost, alt")]

    run(go())
