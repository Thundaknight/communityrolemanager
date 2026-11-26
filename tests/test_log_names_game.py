"""Log lines that name a guild include its game, since two games may each have a guild with the same name (2026-11-26)."""
import logging

from bot.cogs.rostercheck import RosterCheck

from .test_phase1 import Env, FakeMember, run
from .test_phase2 import OFFICERS, setup_guild


def test_failed_roster_post_names_the_game(caplog):
    async def go():
        env = await Env().start()
        await setup_guild(env, "The Arctic Academy", game="STFC")
        env.bot.guilds = [env.guild]
        await FakeMember(env.guild, 300).add_roles(env.guild.role(10))  # an unregistered role holder: something to report
        env.guild.channel(OFFICERS).fail = True                          # Discord answers 403

        with caplog.at_level(logging.WARNING, logger="rolebot"):
            assert await RosterCheck(env.bot).run_all() == 0
        assert "Could not post roster check for The Arctic Academy (STFC)" in caplog.text

    run(go())
