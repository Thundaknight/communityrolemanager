"""A failed /guild lookup is retried once before the check reports a failure (2026-11-26)."""
import pytest

from bot.checkers import CheckError
from bot.checkers.swgoh import SwgohChecker

from .test_phase1 import run
from .test_phase5 import GUILD_ID, Comlink


class Flaky(Comlink):
    """Comlink that fails the first `fails` /guild calls, as when the game's servers don't answer."""

    def __init__(self, fails):
        super().__init__()
        self.fails = fails

    async def __call__(self, path, payload):
        if path == "/guild" and self.fails:
            self.fails -= 1
            self.calls.append((path, payload))
            return None
        return await super().__call__(path, payload)


def guild_calls(fake):
    return [c for c in fake.calls if c[0] == "/guild"]


def test_one_failure_is_retried():
    async def go():
        fake = Flaky(fails=1)
        roster = await SwgohChecker(post=fake, retry_delay=0).fetch(GUILD_ID)
        assert len(roster.entries) == 3
        assert len(guild_calls(fake)) == 2

    run(go())


def test_two_failures_report_once():
    async def go():
        fake = Flaky(fails=5)
        with pytest.raises(CheckError, match="couldn't load that guild"):
            await SwgohChecker(post=fake, retry_delay=0).fetch(GUILD_ID)
        assert len(guild_calls(fake)) == 2  # one retry, no more

    run(go())


def test_success_needs_no_retry():
    async def go():
        fake = Flaky(fails=0)
        await SwgohChecker(post=fake, retry_delay=0).fetch(GUILD_ID)
        assert len(guild_calls(fake)) == 1

    run(go())
