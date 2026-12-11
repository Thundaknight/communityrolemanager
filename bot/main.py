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
    "bot.cogs.alts",
    "bot.cogs.player",
    "bot.cogs.rostercheck",
    "bot.cogs.level60",
    "bot.cogs.events",
    "bot.cogs.ladder",
    "bot.cogs.weather",
    "bot.cogs.voice",
)


@dataclass
class Config:
    token: str
    db_path: str = "/data/bot.db"

    @classmethod
    def from_env(cls) -> "Config":
        token = os.environ.get("DISCORD_TOKEN", "").strip()
        if not token:
            raise SystemExit("DISCORD_TOKEN is not set.")
        return cls(token=token, db_path=os.environ.get("DB_PATH", "/data/bot.db"))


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
        intents.message_content = True  # privileged: enable "Message Content Intent" (Weather Report)
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            tree_cls=Tree,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
        )
        self.config = config
        self._old_commands_checked = False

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
        # The officer web page starts only when its .env values are set.
        from .web import WebApp, WebConfig
        web_config = WebConfig.from_env()
        if web_config is not None:
            self.web = WebApp(self, web_config)
            await self.web.start()
        # Global commands: they work in every server the bot is invited to.
        synced = await self.tree.sync()
        log.info("Synced %d commands for all servers", len(synced))

    async def on_ready(self) -> None:
        log.info("Logged in as %s, in %d server(s)", self.user, len(self.guilds))
        if not self._old_commands_checked:  # on_ready also fires after reconnects
            self._old_commands_checked = True
            await self.remove_old_server_commands()

    async def remove_old_server_commands(self) -> None:
        """Earlier versions registered the commands per server (GUILD_ID). Left in place next to
        the global ones, every command would be listed twice in that server."""
        for guild in self.guilds:
            try:
                if await self.tree.fetch_commands(guild=guild):
                    await self.tree.sync(guild=guild)  # the tree holds no per-server commands
                    log.info("Removed old per-server commands from %s", guild.name)
            except discord.HTTPException as exc:
                log.warning("Could not check old commands in %s: %s", guild.name, exc)

    async def close(self) -> None:
        if getattr(self, "web", None) is not None:
            await self.web.stop()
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
