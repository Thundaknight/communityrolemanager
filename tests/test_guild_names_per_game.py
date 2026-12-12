"""Guild names are unique within a game, not across the server."""
import sqlite3
from types import SimpleNamespace

import aiosqlite
import pytest

from bot.cogs.guilds import Guilds
from bot.cogs.players import Players
from bot.common import BotError, guild_autocomplete
from bot.db import _SCHEMA_V1, _SCHEMA_V2, Database

from .test_phase1 import SERVER, Env, FakeMember, run
from .test_phase2 import setup_guild


def test_upgrade_keeps_everything(tmp_path):
    """The rebuild of the guilds table must not lose guilds, officers, players or applications."""
    async def go():
        path = str(tmp_path / "bot.db")
        conn = await aiosqlite.connect(path)
        await conn.executescript(_SCHEMA_V1)
        await conn.executescript(_SCHEMA_V2)
        await conn.execute("PRAGMA user_version = 2")
        await conn.executescript(f"""
            INSERT INTO games (id, server_id, name, checker, join_fields, created_at) VALUES
              (1, {SERVER}, 'STFC', 'stfc', '[]', 'x'), (2, {SERVER}, 'WoW Forever', 'wowforever', '[]', 'x');
            INSERT INTO guilds (id, server_id, game_id, name, member_role_id, officer_role_id, officer_plus_role_id,
              applications_channel_id, welcome_channel_id, officer_channel_id, ingame_link, welcome_message,
              panel_channel_id, panel_message_id, created_at, initiate_role_id) VALUES
              (7, {SERVER}, 1, 'SNOW', 10, 20, 30, 40, 41, 42, '717:2549187814', 'hi {{member}}', 70, 7001, 'x', 90);
            INSERT INTO officers (server_id, guild_id, user_id, level, added_by, added_at) VALUES ({SERVER}, 7, 200, 'officer_plus', 1, 'x');
            INSERT INTO members (server_id, guild_id, user_id, ingame_name, source, added_at) VALUES ({SERVER}, 7, 300, 'Kirk', 'manual', 'x');
            INSERT INTO applications (server_id, guild_id, user_id, created_at) VALUES ({SERVER}, 7, 301, 'x');
        """)
        await conn.commit()
        await conn.close()

        db = await Database.open(path)
        row = await db.get_guild(SERVER, "SNOW")
        assert dict(row) | {"game_name": 0, "checker": 0} == {
            "id": 7, "server_id": SERVER, "game_id": 1, "name": "SNOW", "member_role_id": 10, "officer_role_id": 20,
            "officer_plus_role_id": 30, "applications_channel_id": 40, "welcome_channel_id": 41,
            "officer_channel_id": 42, "ingame_link": "717:2549187814", "welcome_message": "hi {member}",
            "panel_channel_id": 70, "panel_message_id": 7001, "created_at": "x", "initiate_role_id": 90, "daily_check_enabled": 1,
            "death_champion_role_id": None, "quest_champion_role_id": None, "honor_champion_role_id": None,
            "ladder_roles": "{}", "promotions_skipped_at": None, "game_name": 0, "checker": 0,
        }
        assert (await db.get_officer(7, 200))["level"] == "officer_plus"
        assert (await db.get_member(7, 300))["ingame_name"] == "Kirk"
        assert (await db.get_pending_application(7, 301)) is not None

        # The same name is now allowed in another game, and still refused within one game.
        other = await db.add_guild(SERVER, 2, "snow", 11, 21)
        assert other != 7
        with pytest.raises(sqlite3.IntegrityError):
            await db.add_guild(SERVER, 1, "Snow", 12, 22)
        # Foreign keys are back on: removing a guild still clears its officers and players.
        await db.remove_guild(7)
        assert await db.get_officer(7, 200) is None and await db.get_member(7, 300) is None
        with pytest.raises(sqlite3.IntegrityError):
            await db.remove_game(2)  # a game with guilds still can't be deleted
        await db.close()
        db = await Database.open(path)  # reopening doesn't run the rebuild again
        assert (await db.get_guild(SERVER, "snow", game="WoW Forever"))["id"] == other
        await db.close()

    run(go())


def test_same_name_in_two_games():
    async def go():
        env = await Env().start()
        await env.db.add_game(SERVER, "WoW Forever", "wowforever")
        stfc = await setup_guild(env, "The Arctic Academy", game="STFC")
        wow = await setup_guild(env, "The Arctic Academy", roles=(11, 21, 31), channels=(50, 51, 52), game="WoW Forever")
        assert stfc["id"] != wow["id"]
        guilds, players = Guilds(env.bot), Players(env.bot)

        with pytest.raises(BotError, match=r"\*\*STFC\*\* already has a guild called"):
            await guilds.add.callback(
                guilds, env.interaction(env.admin), "STFC", "the arctic academy", env.guild.role(12), env.guild.role(22), None, None
            )

        # The pick list tells them apart, and what it fills in resolves to the right guild.
        i = SimpleNamespace(client=env.bot, guild_id=SERVER)
        choices = await guild_autocomplete(i, "arctic")
        assert [c.value for c in choices] == ["The Arctic Academy (STFC)", "The Arctic Academy (WoW Forever)"]
        assert [c.value for c in await guild_autocomplete(i, "wow")] == ["The Arctic Academy (WoW Forever)"]

        kirk, thrall = FakeMember(env.guild, 300), FakeMember(env.guild, 301)
        await players.addplayer.callback(players, env.interaction(env.admin), "Kirk", "The Arctic Academy (STFC)", kirk, None)
        await players.addplayer.callback(
            players, env.interaction(env.admin), "Thrall", "the arctic academy (wow forever)", thrall, "Durotan"
        )
        assert kirk.role_ids() == [10] and thrall.role_ids() == [11]
        assert (await env.db.get_member(wow["id"], 301))["ingame_name"] == "Thrall Durotan"

        # A bare name that fits two guilds is refused, never guessed.
        with pytest.raises(BotError, match="There are 2 guilds called.*`The Arctic Academy \\(STFC\\)`"):
            await players.roster.callback(players, env.interaction(env.admin), "The Arctic Academy")
        with pytest.raises(BotError, match="No guild called"):
            await players.roster.callback(players, env.interaction(env.admin), "The Arctic Academy (SWGOH)")

        # A name that exists once still works typed bare.
        await setup_guild(env, "Rogue", roles=(13, 23, 33), channels=(60, 61, 62), game="SWGOH")
        await players.roster.callback(players, env.interaction(env.admin), "rogue")

    run(go())
