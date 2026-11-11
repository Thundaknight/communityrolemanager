"""/game: admins add, remove and list games."""
from __future__ import annotations

import sqlite3
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands

from ..common import BotError, audit, game_autocomplete, require_admin, require_game

CHECKER_LABEL = {
    "none": "No API check",
    "stfc": "Star Trek Fleet Command (stfc.pro)",
    "swgoh": "Star Wars: Galaxy of Heroes (Comlink)",
    "wowforever": "World of Warcraft: Forever (Battle.net)",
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
        checker: Literal["none", "stfc", "swgoh", "wowforever"] = "none",
    ):
        await require_admin(self.bot, interaction)
        try:
            await self.bot.db.add_game(interaction.guild_id, name, checker)
        except sqlite3.IntegrityError:
            raise BotError(f"A game called **{name}** already exists.")
        await audit(self.bot, interaction.guild, interaction.user, "Game added", name, CHECKER_LABEL[checker])
        note = "" if checker == "none" else "\nThe API check itself arrives in a later phase; the choice is saved now."
        await interaction.response.send_message(
            f"Added game **{name}** with checker: {CHECKER_LABEL[checker]}.{note}", ephemeral=True
        )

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
