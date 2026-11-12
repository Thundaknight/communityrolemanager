"""Bot entry point: configuration, startup, command sync and error handling."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

import discord
from discord import app_commands
from discord.ext import commands

from . import comlink_proc
from .common import BotError
from .db import Database

log = logging.getLogger("rolebot")

EXTENSIONS = (
    "bot.cogs.games",
    "bot.cogs.guilds",
    "bot.cogs.officers",
    "bot.cogs.settings",
    "bot.cogs.applications",
    "bot.cogs.players",
    "bot.cogs.rostercheck",
)


@dataclass
class Config:
    token: str
    guild_id: int
    db_path: str = "/data/bot.db"

    @classmethod
    def from_env(cls) -> "Config":
        token = os.environ.get("DISCORD_TOKEN", "").strip()
        guild_id = os.environ.get("GUILD_ID", "").strip()
        if not token:
            raise SystemExit("DISCORD_TOKEN is not set.")
        if not guild_id.isdigit():
            raise SystemExit("GUILD_ID must be the numeric ID of your Discord server.")
        return cls(token=token, guild_id=int(guild_id), db_path=os.environ.get("DB_PATH", "/data/bot.db"))


class Tree(app_commands.CommandTree):
    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        original = getattr(error, "original", error)
        if isinstance(original, BotError):
            message = str(original)
        elif isinstance(error, app_commands.NoPrivateMessage):
            message = "This command only works inside the server."
        else:
            log.exception("Command failed", exc_info=original)
            message = "Something went wrong running that command. It has been logged."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            pass


class RoleBot(commands.Bot):
    db: Database

    def __init__(self, config: Config):
        intents = discord.Intents.default()
        intents.members = True  # privileged: enable "Server Members Intent" in the developer portal
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            tree_cls=Tree,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
        )
        self.config = config

    async def load_all(self) -> None:
        for ext in EXTENSIONS:
            await self.load_extension(ext)

    async def setup_hook(self) -> None:
        self.db = await Database.open(self.config.db_path)
        if comlink_proc.enabled():
            # SWGOH roster checks use Comlink, which runs inside this container.
            self.comlink = comlink_proc.EmbeddedComlink()
            await self.comlink.start()
        await self.load_all()
        # Sync to the one server only, so command changes appear immediately.
        guild = discord.Object(id=self.config.guild_id)
        self.tree.copy_global_to(guild=guild)
        synced = await self.tree.sync(guild=guild)
        log.info("Synced %d command groups to server %s", len(synced), self.config.guild_id)

    async def on_ready(self) -> None:
        log.info("Logged in as %s", self.user)
        if self.get_guild(self.config.guild_id) is None:
            log.warning("I am not in server %s. Invite me there or fix GUILD_ID.", self.config.guild_id)

    async def close(self) -> None:
        if getattr(self, "comlink", None) is not None:
            await self.comlink.stop()
        if getattr(self, "db", None) is not None:
            await self.db.close()
        await super().close()


def run() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = Config.from_env()
    RoleBot(config).run(config.token, log_handler=None)
