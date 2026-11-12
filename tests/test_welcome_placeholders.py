"""Welcome message placeholders: {level} and {game}, and the help shown in the editor."""
import pytest

from bot import checkers
from bot.cogs.applications import ApproveButton
from bot.cogs.guilds import WelcomeModal
from bot.common import WELCOME_PLACEHOLDERS, render_welcome

from .test_phase1 import SERVER, Env, FakeMember, run, said
from .test_phase2 import WELCOME, apply, setup_guild
from .test_phase4 import LINK, Site, make_page, player

TEMPLATE = "Welcome {member} to {guild}'s {game} guild. Say hello to {ingame_name}, level {level}!"


@pytest.fixture(autouse=True)
def stfc(monkeypatch):
    site = Site()
    checkers.clear_cache()
    monkeypatch.setattr(checkers.CHECKERS["stfc"], "_sources", [site])
    yield site
    checkers.clear_cache()


def test_render():
    kwargs = dict(member="@a", ingame_name="Kirk", guild="SNOW", game="STFC")
    assert render_welcome(TEMPLATE, level=65, **kwargs) == "Welcome @a to SNOW's STFC guild. Say hello to Kirk, level 65!"
    assert render_welcome("Lvl {level}", **kwargs) == "Lvl unknown"
    # Every placeholder the editor advertises is actually replaced.
    everything = " ".join(name for name, _ in WELCOME_PLACEHOLDERS)
    assert "{" not in render_welcome(everything, level=1, **kwargs)
    # A channel mention and stray braces pass through untouched.
    assert render_welcome("See <#157024230678580441> {oops}", **kwargs) == "See <#157024230678580441> {oops}"


def test_editor_lists_placeholders():
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        modal = WelcomeModal(env.bot, row)
        payload = modal.to_dict()
        help_text = payload["components"][0]["content"]
        for name, _ in WELCOME_PLACEHOLDERS:
            assert f"`{name}`" in help_text
        assert payload["components"][1]["label"] == "Message"
        assert len(payload["components"][1]["description"]) <= 100 and len(help_text) < 2000

        modal.text._value = TEMPLATE
        i = env.interaction(env.admin)
        await modal.on_submit(i)
        assert "Say hello to ExamplePlayer, level 42!" in said(i) and "SNOW's STFC guild" in said(i)

    run(go())


def test_level_comes_from_the_roster_at_approval(stfc):
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        await env.db.update_guild(row["id"], ingame_link=LINK, welcome_message=TEMPLATE)
        row = await env.db.get_guild(SERVER, "SNOW")
        welcome = env.guild.channel(WELCOME)

        thunder, khan, boogie = (FakeMember(env.guild, n) for n in (300, 301, 302))
        _, a1 = await apply(env, row, thunder, "[SNOW]StarlordThunder")
        _, a2 = await apply(env, row, khan, "Khan")
        _, a3 = await apply(env, row, boogie, "LBoogie0823")

        # The player levelled up between applying and being approved: the newer level is used.
        stfc.html = make_page(players=[player("StarlordThunder", "Admiral", 66), player("LBoogie0823", "Commodore", 46)])
        checkers.clear_cache()
        await ApproveButton(a1["id"]).callback(env.interaction(env.admin))
        assert welcome.sent[-1][0].endswith("Say hello to [SNOW]StarlordThunder, level 66!")

        # Not in the in-game roster: the level reads "unknown".
        await ApproveButton(a2["id"]).callback(env.interaction(env.admin))
        assert welcome.sent[-1][0].endswith("Say hello to Khan, level unknown!")

        # stfc.pro is down at approval: fall back to the level seen when they applied.
        stfc.error = "stfc.pro answered HTTP 503"
        checkers.clear_cache()
        await ApproveButton(a3["id"]).callback(env.interaction(env.admin))
        assert welcome.sent[-1][0].endswith("Say hello to LBoogie0823, level 46!")

    run(go())


def test_no_lookup_when_the_message_does_not_use_level(stfc):
    async def go():
        env = await Env().start()
        row = await setup_guild(env)
        await env.db.update_guild(row["id"], ingame_link=LINK, welcome_message="Hi {member}")
        _, app = await apply(env, await env.db.get_guild(SERVER, "SNOW"), FakeMember(env.guild, 300), "StarlordThunder")
        checkers.clear_cache()
        calls = len(stfc.calls)
        await ApproveButton(app["id"]).callback(env.interaction(env.admin))
        assert len(stfc.calls) == calls and env.guild.channel(WELCOME).sent[-1][0] == "Hi <@300>"

    run(go())
