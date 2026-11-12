"""/game: admins add, remove and list games."""
from __future__ import annotations

import sqlite3
from typing import Literal, Optional

import discord
from discord import app_commands
from discord.ext import commands

from ..common import BotError, audit, game_autocomplete, require_admin, require_game

CHECKER_LABEL = {
    "none": "No API check",
    "stfc": "Star Trek Fleet Command (stfc.pro)",
    "swgoh": "Star Wars: Galaxy of Heroes (Comlink)",
    "wowforever": "World of Warcraft: Forever (Battle.net)",
    "eve": "EVE Online (ESI)",
}


@app_commands.guild_only()
class Games(commands.GroupCog, group_name="game", group_description="Manage the games guilds belong to"):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="add", description="Add a game and choose its API checker")
    @app_commands.describe(name="Name of the game", checker="Which API check this game uses")
    async def add(
        self,
        interaction: discord.Interaction,
        name: app_commands.Range[str, 1, 60],
        checker: Literal["none", "stfc", "swgoh", "wowforever", "eve"] = "none",
    ):
        await require_admin(self.bot, interaction)
        try:
            await self.bot.db.add_game(interaction.guild_id, name, checker)
        except sqlite3.IntegrityError:
            raise BotError(f"A game called **{name}** already exists.")
        await audit(self.bot, interaction.guild, interaction.user, "Game added", name, CHECKER_LABEL[checker])
        note = "" if checker == "none" else "\nAfter creating its guilds, run `/guild link` on each one so roster checks can run."
        await interaction.response.send_message(
            f"Added game **{name}** with checker: {CHECKER_LABEL[checker]}.{note}", ephemeral=True
        )

    @app_commands.command(name="edit", description="Rename a game or change its API checker")
    @app_commands.describe(new_name="New name for the game", checker="New API check for this game")
    @app_commands.autocomplete(game=game_autocomplete)
    async def edit(
        self,
        interaction: discord.Interaction,
        game: str,
        new_name: Optional[app_commands.Range[str, 1, 60]] = None,
        checker: Optional[Literal["none", "stfc", "swgoh", "wowforever", "eve"]] = None,
    ):
        await require_admin(self.bot, interaction)
        row = await require_game(self.bot, interaction, game)
        if new_name is not None and new_name.strip().lower() == row["name"].lower():
            new_name = None if new_name.strip() == row["name"] else new_name
        if checker == row["checker"]:
            checker = None
        if new_name is None and checker is None:
            raise BotError("Nothing to change. Give a new name, a different checker, or both.")
        unlinked = await self.bot.db.count_linked_guilds_in_game(row["id"]) if checker is not None else 0
        try:
            await self.bot.db.update_game(row["id"], name=new_name, checker=checker)
        except sqlite3.IntegrityError:
            raise BotError(f"A game called **{new_name}** already exists.")
        name = new_name.strip() if new_name else row["name"]
        lines = []
        if new_name:
            lines.append(f"Renamed **{row['name']}** to **{name}**.")
        if checker is not None:
            lines.append(f"Checker for **{name}** is now: {CHECKER_LABEL[checker]}.")
            lines.append("New applications will use that game's join form. Players already registered are unchanged.")
            guilds = await self.bot.db.count_guilds_in_game(row["id"])
            if checker != "none" and guilds:
                lines.append(f"Next: run `/guild link` for each of its {guilds} guild(s) so roster checks can run.")
            if unlinked:
                lines.append(f"{unlinked} existing guild link(s) were cleared, because links are specific to a checker.")
        await audit(
            self.bot, interaction.guild, interaction.user, "Game edited", name,
            "\n".join(lines[: 2 if new_name and checker else 1]),
        )
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @app_commands.command(name="remove", description="Remove a game that has no guilds")
    @app_commands.autocomplete(game=game_autocomplete)
    async def remove(self, interaction: discord.Interaction, game: str):
        await require_admin(self.bot, interaction)
        row = await require_game(self.bot, interaction, game)
        count = await self.bot.db.count_guilds_in_game(row["id"])
        if count:
            raise BotError(f"**{row['name']}** still has {count} guild(s). Remove them first with `/guild remove`.")
        await self.bot.db.remove_game(row["id"])
        await audit(self.bot, interaction.guild, interaction.user, "Game removed", row["name"])
        await interaction.response.send_message(f"Removed game **{row['name']}**.", ephemeral=True)

    @app_commands.command(name="list", description="List games and how many guilds each has")
    async def list_(self, interaction: discord.Interaction):
        await require_admin(self.bot, interaction)
        rows = await self.bot.db.list_games(interaction.guild_id)
        if not rows:
            await interaction.response.send_message("No games yet. Add one with `/game add`.", ephemeral=True)
            return
        lines = [f"**{r['name']}**: {r['guild_count']} guild(s), {CHECKER_LABEL[r['checker']]}" for r in rows]
        embed = discord.Embed(title="Games", description="\n".join(lines), colour=discord.Colour.blurple())
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot):
    await bot.add_cog(Games(bot))
