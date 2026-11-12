"""/game edit: add or change a game's checker after its guilds already exist."""
import json

import pytest

from bot.cogs.games import Games
from bot.common import BotError

from .test_phase1 import SERVER, Env, FakeMember, run, said
from .test_phase2 import apply, setup_guild


def test_add_checker_to_existing_game_keeps_guilds_and_players():
    async def go():
        env = await Env().start()
        await env.db.add_game(SERVER, "Star Trek Fleet Command", "none")   # added without a checker
        row = await setup_guild(env, "SNOW", game="Star Trek Fleet Command")
        await env.db.update_guild(row["id"], ingame_link="some old text")
        await env.db.add_member(SERVER, row["id"], 300, "Kirk", {}, "manual", 1)
        games = Games(env.bot)

        with pytest.raises(BotError):
            await games.edit.callback(games, env.interaction(FakeMember(env.guild, 2)), "Star Trek Fleet Command", None, "stfc")
        with pytest.raises(BotError, match="Nothing to change"):
            await games.edit.callback(games, env.interaction(env.admin), "Star Trek Fleet Command", None, "none")

        i = env.interaction(env.admin)
        await games.edit.callback(games, i, "star trek fleet command", None, "stfc")
        game = await env.db.get_game(SERVER, "Star Trek Fleet Command")
        assert game["checker"] == "stfc"
        assert json.loads(game["join_fields"])[0]["label"] == "STFC player name"
        assert "run `/guild link` for each of its 1 guild(s)" in said(i)
        assert "1 existing guild link(s) were cleared" in said(i)

        after = await env.db.get_guild(SERVER, "SNOW")
        assert (after["id"], after["checker"], after["ingame_link"]) == (row["id"], "stfc", None)
        assert (await env.db.get_member(row["id"], 300))["ingame_name"] == "Kirk"  # roster untouched

    run(go())


def test_rename_and_switch_form():
    async def go():
        env = await Env().start()
        await env.db.add_game(SERVER, "Star Wars", "none")
        await env.db.add_game(SERVER, "STFC", "stfc")
        row = await setup_guild(env, "Rogue", game="Star Wars")
        games = Games(env.bot)

        with pytest.raises(BotError, match="already exists"):
            await games.edit.callback(games, env.interaction(env.admin), "Star Wars", "stfc", None)
        await games.edit.callback(games, env.interaction(env.admin), "Star Wars", "SWGOH", "swgoh")
        assert await env.db.get_game(SERVER, "Star Wars") is None
        assert (await env.db.get_guild(SERVER, "Rogue"))["game_name"] == "SWGOH"

        # The Join form for existing guilds now asks for the ally code.
        _, app = await apply(env, await env.db.get_guild(SERVER, "Rogue"), FakeMember(env.guild, 300), "Wedge", "123456789")
        assert [d["key"] for d in json.loads(app["details"])] == ["name", "ally_code"]

    run(go())
