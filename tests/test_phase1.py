"""Phase 1 tests: storage, command registration, and the permission rules.

Discord itself is faked, so these run with no token and no network.
"""
import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from bot.cogs.games import Games
from bot.cogs.guilds import Guilds
from bot.cogs.officers import Officers
from bot.cogs.settings import ConfigCog
from bot.common import DEFAULT_WELCOME, BotError, render_welcome
from bot.db import OFFICER, OFFICER_PLUS, Database
from bot.main import Config, RoleBot

SERVER = 111


def run(coro):
    return asyncio.run(coro)


# ---- fakes ------------------------------------------------------------------
class FakeRole:
    def __init__(self, id):
        self.id = id
        self.mention = f"<@&{id}>"
        self.managed = False

    def is_default(self):
        return False

    @property
    def members(self):
        return [m for m in self.guild.members.values() if self in m.roles]

    def __ge__(self, other):
        return False


class FakeChannel:
    """Records what was sent, and hands back editable fake messages."""

    def __init__(self, id):
        self.id = id
        self.mention = f"<#{id}>"
        self.sent = []      # (text, kwargs) for every send
        self.messages = {}  # message id -> fake message
        self.fail = False

    def permissions_for(self, member):
        return SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)

    def _message(self, mid):
        if mid not in self.messages:
            self.messages[mid] = SimpleNamespace(
                id=mid, edit=AsyncMock(), delete=AsyncMock(),
                reply=AsyncMock(return_value=SimpleNamespace(id=mid + 900000)),
            )
        return self.messages[mid]

    async def send(self, content=None, **kwargs):
        if self.fail:
            raise discord.HTTPException(MagicMock(status=403, reason="Forbidden"), "Missing Access")
        self.sent.append((content, kwargs))
        return self._message(self.id * 1000 + len(self.sent))

    def get_partial_message(self, mid):
        return self._message(mid)


class FakeGuild:
    def __init__(self):
        self.id = SERVER
        self.roles = {}
        self.members = {}
        self.channels = {}
        self.audit_channel = SimpleNamespace(send=AsyncMock())
        self.me = SimpleNamespace(
            guild_permissions=SimpleNamespace(manage_roles=True), top_role=FakeRole(999)
        )

    def role(self, id):
        role = self.roles.setdefault(id, FakeRole(id))
        role.guild = self
        return role

    def get_role(self, id):
        return self.roles.get(id)

    def get_member(self, id):
        return self.members.get(id)

    def get_channel(self, id):
        return self.channels.get(id, self.audit_channel)

    def channel(self, id):
        return self.channels.setdefault(id, FakeChannel(id))


class FakeMember(discord.Member):
    """Subclass so isinstance(member, discord.Member) holds, without Discord state."""

    __slots__ = ("_fake",)

    def __init__(self, guild, id, manage_guild=False):
        self._fake = SimpleNamespace(guild=guild, id=id, manage_guild=manage_guild, roles=[])
        guild.members[id] = self

    id = property(lambda s: s._fake.id)
    guild = property(lambda s: s._fake.guild)
    roles = property(lambda s: s._fake.roles)
    bot = property(lambda s: False)
    mention = property(lambda s: f"<@{s._fake.id}>")
    display_name = property(lambda s: f"Nick{s._fake.id}")
    guild_permissions = property(lambda s: SimpleNamespace(manage_guild=s._fake.manage_guild))

    def __str__(self):
        return f"user{self.id}"

    async def add_roles(self, *roles, reason=None):
        self._fake.roles.extend(r for r in roles if r not in self._fake.roles)

    async def remove_roles(self, *roles, reason=None):
        for r in roles:
            self._fake.roles.remove(r)

    def role_ids(self):
        return sorted(r.id for r in self._fake.roles)


class Env:
    def __init__(self):
        self.db = None
        self.guild = FakeGuild()
        self.bot = SimpleNamespace(db=None)
        self.admin = FakeMember(self.guild, 1, manage_guild=True)

    async def start(self):
        self.db = self.bot.db = await Database.open(":memory:")
        return self

    def interaction(self, user):
        i = MagicMock()
        i.guild_id = SERVER
        i.guild = self.guild
        i.user = user
        i.client = self.bot
        i.response.is_done = MagicMock(return_value=False)
        i.response.send_message = AsyncMock()
        i.response.edit_message = AsyncMock()
        i.response.send_modal = AsyncMock()
        i.response.defer = AsyncMock()
        i.followup.send = AsyncMock()
        i.delete_original_response = AsyncMock()
        return i

    async def seed(self, plus_role=True):
        """One game and one guild: member role 10, officer role 20, Officer+ role 30."""
        g = self.guild
        games, guilds = Games(self.bot), Guilds(self.bot)
        await games.add.callback(games, self.interaction(self.admin), "STFC", "stfc")
        await guilds.add.callback(
            guilds, self.interaction(self.admin), "STFC", "SNOW", g.role(10), g.role(20),
            g.role(30) if plus_role else None,
        )
        return await self.db.get_guild(SERVER, "SNOW")


def said(interaction):
    return interaction.response.send_message.call_args.args[0]


# ---- storage ----------------------------------------------------------------
def test_schema_and_reopen(tmp_path):
    async def go():
        path = str(tmp_path / "sub" / "bot.db")
        db = await Database.open(path)
        await db.add_game(SERVER, "STFC", "stfc")
        await db.close()
        db = await Database.open(path)  # second open must not re-run migrations
        assert [g["name"] for g in await db.list_games(SERVER)] == ["STFC"]
        tables = {r[0] for r in await db._all("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"settings", "games", "guilds", "officers", "members", "applications", "audit_log"} <= tables
        await db.close()

    run(go())


def test_names_unique_ignoring_case_and_cascade():
    async def go():
        db = await Database.open(":memory:")
        game = await db.add_game(SERVER, "STFC", "stfc")
        with pytest.raises(sqlite3.IntegrityError):
            await db.add_game(SERVER, "stfc", "none")
        gid = await db.add_guild(SERVER, game, "SNOW", 10, 20)
        with pytest.raises(sqlite3.IntegrityError):
            await db.add_guild(SERVER, game, "snow", 11, 21)
        assert (await db.get_guild(SERVER, " snow "))["id"] == gid
        await db.set_officer(SERVER, gid, 5, OFFICER, 1)
        await db.set_officer(SERVER, gid, 5, OFFICER_PLUS, 1)  # upsert changes level
        assert [o["level"] for o in await db.list_officers(gid)] == [OFFICER_PLUS]
        with pytest.raises(sqlite3.IntegrityError):  # game with guilds can't be deleted
            await db.remove_game(game)
        with pytest.raises(ValueError):
            await db.update_guild(gid, name="x")
        await db.remove_guild(gid)
        assert await db.get_officer(gid, 5) is None  # officers go with the guild
        await db.close()

    run(go())


def test_join_fields_per_game():
    async def go():
        import json

        db = await Database.open(":memory:")
        await db.add_game(SERVER, "SWGOH", "swgoh")
        fields = json.loads((await db.get_game(SERVER, "swgoh"))["join_fields"])
        assert [f["key"] for f in fields] == ["name", "ally_code"]
        await db.close()

    run(go())


# ---- command registration -----------------------------------------------------
def test_commands_register():
    async def go():
        bot = RoleBot(Config(token="x", db_path=":memory:"))
        await bot.load_all()
        found = {
            f"{g.name} {c.name}" for g in bot.tree.get_commands() for c in getattr(g, "commands", [])
        }
        top_level = {c.name for c in bot.tree.get_commands() if not hasattr(c, "commands")}
        assert top_level == {"addplayer", "removeplayer", "editplayer", "roster", "whois", "mynames", "rostercheck", "linkname", "rewelcome", "deathboard", "questboard", "honorboard", "rank", "progress"}
        # Commands are global now, so each one must be barred from direct messages.
        assert all(c.guild_only for c in bot.tree.get_commands())
        expected = {
            "game add", "game edit", "game remove", "game list",
            "guild add", "guild roles", "guild channels", "guild link", "guild welcome", "guild panel",
            "guild info", "guild champions", "guild dailycheck", "guild list", "guild remove",
            "officer add", "officer remove", "officer level", "officer list",
            "config auditlog", "config adminrole", "config statschannel", "config show",
            "alt add", "alt remove", "alt list",
            "player stats",
            "event create", "event start", "event end", "event edit", "event status", "event cancel",
            "ladder roles", "ladder update", "ladder run", "ladder cancel", "ladder set", "ladder lead",
        }
        assert expected == found
        # Discord rejects malformed commands at sync time; to_dict catches most of that locally.
        for group in bot.tree.get_commands():
            group.to_dict(bot.tree)
        await bot.close()

    run(go())


# ---- permission rules -----------------------------------------------------------
def test_admin_only_commands_reject_others():
    async def go():
        env = await Env().start()
        outsider = FakeMember(env.guild, 2)
        games, guilds, officers, cfg = Games(env.bot), Guilds(env.bot), Officers(env.bot), ConfigCog(env.bot)
        await env.seed()
        with pytest.raises(BotError):
            await games.add.callback(games, env.interaction(outsider), "X", "none")
        with pytest.raises(BotError):
            await guilds.link.callback(guilds, env.interaction(outsider), "SNOW", "717:1")
        with pytest.raises(BotError):
            await officers.level.callback(officers, env.interaction(outsider), "SNOW", outsider, "officer+")
        with pytest.raises(BotError):
            await officers.add.callback(officers, env.interaction(outsider), "SNOW", outsider)
        with pytest.raises(BotError):
            await cfg.adminrole.callback(cfg, env.interaction(outsider), env.guild.role(77))
        with pytest.raises(BotError):
            await guilds.welcome.callback(guilds, env.interaction(outsider), "SNOW")

    run(go())


def test_configured_admin_role_counts_as_admin():
    async def go():
        env = await Env().start()
        cfg, games = ConfigCog(env.bot), Games(env.bot)
        helper = FakeMember(env.guild, 3)
        role = env.guild.role(77)
        await cfg.adminrole.callback(cfg, env.interaction(env.admin), role)
        with pytest.raises(BotError):
            await games.add.callback(games, env.interaction(helper), "SWGOH", "swgoh")
        await helper.add_roles(role)
        await games.add.callback(games, env.interaction(helper), "SWGOH", "swgoh")
        assert await env.db.get_game(SERVER, "SWGOH") is not None

    run(go())


def test_officer_plus_rules_and_roles():
    async def go():
        env = await Env().start()
        row = await env.seed()
        officers = Officers(env.bot)
        lead, lead2, grunt = (FakeMember(env.guild, n) for n in (10_1, 10_2, 10_3))

        # Admin raises lead straight to Officer+: gets BOTH the officer and Officer+ roles.
        await officers.level.callback(officers, env.interaction(env.admin), "SNOW", lead, "officer+")
        assert lead.role_ids() == [20, 30]
        await officers.level.callback(officers, env.interaction(env.admin), "SNOW", lead2, "officer+")

        # Officer+ can add an ordinary officer, who gets only the officer role.
        await officers.add.callback(officers, env.interaction(lead), "SNOW", grunt)
        assert grunt.role_ids() == [20]
        assert (await env.db.get_officer(row["id"], grunt.id))["level"] == OFFICER

        # An ordinary officer cannot add officers or edit the welcome message.
        newbie = FakeMember(env.guild, 10_4)
        with pytest.raises(BotError):
            await officers.add.callback(officers, env.interaction(grunt), "SNOW", newbie)
        guilds = Guilds(env.bot)
        with pytest.raises(BotError):
            await guilds.welcome.callback(guilds, env.interaction(grunt), "SNOW")

        # Officer+ cannot promote, and cannot remove another Officer+.
        with pytest.raises(BotError):
            await officers.level.callback(officers, env.interaction(lead), "SNOW", grunt, "officer+")
        with pytest.raises(BotError, match="Only admins can remove an Officer\\+"):
            await officers.remove.callback(officers, env.interaction(lead), "SNOW", lead2)
        assert await env.db.get_officer(row["id"], lead2.id) is not None

        # Officer+ can remove an ordinary officer; the role goes too.
        await officers.remove.callback(officers, env.interaction(lead), "SNOW", grunt)
        assert grunt.role_ids() == []
        assert await env.db.get_officer(row["id"], grunt.id) is None

        # Admin lowers lead2: keeps the officer role, loses Officer+.
        await officers.level.callback(officers, env.interaction(env.admin), "SNOW", lead2, "officer")
        assert lead2.role_ids() == [20]

        # Admin removes an Officer+: both roles go.
        await officers.remove.callback(officers, env.interaction(env.admin), "SNOW", lead)
        assert lead.role_ids() == []

        # Duplicate add is refused.
        await officers.add.callback(officers, env.interaction(env.admin), "SNOW", grunt)
        with pytest.raises(BotError, match="already"):
            await officers.add.callback(officers, env.interaction(env.admin), "SNOW", grunt)

    run(go())


def test_officer_plus_without_separate_role():
    async def go():
        env = await Env().start()
        await env.seed(plus_role=False)
        officers = Officers(env.bot)
        lead = FakeMember(env.guild, 501)
        i = env.interaction(env.admin)
        await officers.level.callback(officers, i, "SNOW", lead, "officer+")
        assert lead.role_ids() == [20]
        assert "Needs attention" not in said(i)

    run(go())


def test_removing_officer_who_left_server():
    async def go():
        env = await Env().start()
        row = await env.seed()
        officers = Officers(env.bot)
        await env.db.set_officer(SERVER, row["id"], 9000, OFFICER, 1)
        gone = SimpleNamespace(id=9000, mention="<@9000>")  # a plain User, not a Member
        await officers.remove.callback(officers, env.interaction(env.admin), "SNOW", gone)
        assert await env.db.get_officer(row["id"], 9000) is None

    run(go())


def test_role_swap_and_missing_role_warning():
    async def go():
        env = await Env().start()
        await env.seed()
        officers, guilds = Officers(env.bot), Guilds(env.bot)
        lead = FakeMember(env.guild, 601)
        await officers.level.callback(officers, env.interaction(env.admin), "SNOW", lead, "officer+")

        # Changing the Officer+ role moves existing holders across.
        i = env.interaction(env.admin)
        await guilds.roles.callback(guilds, i, "SNOW", officer_plus_role=env.guild.role(31))
        assert lead.role_ids() == [20, 31]
        # Clearing it removes the role but keeps the level.
        await guilds.roles.callback(guilds, env.interaction(env.admin), "SNOW", clear_officer_plus_role=True)
        assert lead.role_ids() == [20]
        row = await env.db.get_guild(SERVER, "SNOW")
        assert row["officer_plus_role_id"] is None
        assert (await env.db.get_officer(row["id"], lead.id))["level"] == OFFICER_PLUS

        # A deleted Discord role produces a warning, not a crash, and the record still changes.
        del env.guild.roles[20]
        other = FakeMember(env.guild, 602)
        i = env.interaction(env.admin)
        await officers.add.callback(officers, i, "SNOW", other)
        assert "no longer exists" in said(i)
        assert await env.db.get_officer(row["id"], other.id) is not None

    run(go())


def test_game_with_guilds_cannot_be_removed():
    async def go():
        env = await Env().start()
        await env.seed()
        games = Games(env.bot)
        with pytest.raises(BotError, match="still has 1 guild"):
            await games.remove.callback(games, env.interaction(env.admin), "STFC")

    run(go())


def test_audit_written_and_posted():
    async def go():
        env = await Env().start()
        cfg = ConfigCog(env.bot)
        channel = MagicMock()
        channel.id = 555
        channel.mention = "<#555>"
        channel.permissions_for.return_value = SimpleNamespace(
            view_channel=True, send_messages=True, embed_links=True
        )
        await cfg.auditlog.callback(cfg, env.interaction(env.admin), channel)
        await env.seed()
        actions = [r["action"] for r in await env.db.recent_audit(SERVER)]
        assert actions == ["Guild added", "Game added", "Audit log channel set"]
        assert env.guild.audit_channel.send.await_count == 3

    run(go())


def test_welcome_rendering():
    assert render_welcome(None, member="@a", ingame_name="Kirk", guild="SNOW") == DEFAULT_WELCOME.replace(
        "{member}", "@a"
    ).replace("{guild}", "SNOW").replace("{ingame_name}", "Kirk")
    # Braces that aren't placeholders must not break anything.
    assert render_welcome("Hi {member} {oops}", member="@a", ingame_name="x", guild="g") == "Hi @a {oops}"


def test_welcome_modal_and_guild_remove():
    async def go():
        from bot.cogs.guilds import ConfirmRemove, WelcomeModal

        env = await Env().start()
        row = await env.seed()
        modal = WelcomeModal(env.bot, row)
        assert modal.text.default == DEFAULT_WELCOME
        modal.text._value = "Hello {member}, welcome to {guild}"
        i = env.interaction(env.admin)
        await modal.on_submit(i)
        assert (await env.db.get_guild(SERVER, "SNOW"))["welcome_message"] == "Hello {member}, welcome to {guild}"
        assert "Hello <@1>, welcome to SNOW" in said(i)
        modal.text._value = "   "  # empty resets to the standard wording
        await modal.on_submit(env.interaction(env.admin))
        assert (await env.db.get_guild(SERVER, "SNOW"))["welcome_message"] is None

        view = ConfirmRemove(env.bot, row, env.admin.id)
        other = env.interaction(FakeMember(env.guild, 2))
        assert await view.interaction_check(other) is False
        i = env.interaction(env.admin)
        i.response.edit_message = AsyncMock()
        await view.confirm.callback(i)
        assert await env.db.get_guild(SERVER, "SNOW") is None

    run(go())
