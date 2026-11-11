"""/guild: create guilds and manage their roles, channels, API link and welcome message."""
from __future__ import annotations

import sqlite3
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from ..common import (
    DEFAULT_WELCOME,
    LEVEL_LABEL,
    BotError,
    audit,
    change_roles,
    game_autocomplete,
    guild_autocomplete,
    hierarchy_warnings,
    render_welcome,
    require_admin,
    require_game,
    require_guild,
    require_officer_plus,
    with_warnings,
)
from ..db import OFFICER_PLUS


def _role(role_id: Optional[int]) -> str:
    return f"<@&{role_id}>" if role_id else "not set"


def _channel(channel_id: Optional[int]) -> str:
    return f"<#{channel_id}>" if channel_id else "not set"


class WelcomeModal(discord.ui.Modal):
    def __init__(self, bot, guild_row):
        super().__init__(title=f"Welcome: {guild_row['name']}"[:45])
        self.bot = bot
        self.guild_row = guild_row
        self.text = discord.ui.TextInput(
            label="Message (leave empty to reset to standard)",
            style=discord.TextStyle.paragraph,
            default=guild_row["welcome_message"] or DEFAULT_WELCOME,
            placeholder="Placeholders: {member} {ingame_name} {guild}",
            required=False,
            max_length=1500,
        )
        self.add_item(self.text)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        text = self.text.value.strip()
        if not text or text == DEFAULT_WELCOME:
            text = None
        await self.bot.db.update_guild(self.guild_row["id"], welcome_message=text)
        await audit(
            self.bot,
            interaction.guild,
            interaction.user,
            "Welcome message changed" if text else "Welcome message reset",
            self.guild_row["name"],
            text or "",
        )
        preview = render_welcome(
            text, member=interaction.user.mention, ingame_name="ExamplePlayer", guild=self.guild_row["name"]
        )
        head = "Welcome message saved." if text else "Welcome message reset to the standard wording."
        await interaction.response.send_message(
            f"{head} Preview:\n\n{preview}",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class ConfirmRemove(discord.ui.View):
    def __init__(self, bot, guild_row, owner_id: int):
        super().__init__(timeout=60)
        self.bot = bot
        self.guild_row = guild_row
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    @discord.ui.button(label="Delete guild", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = await self.bot.db.get_guild_by_id(self.guild_row["id"])
        if row is None:
            await interaction.response.edit_message(content="That guild was already removed.", view=None)
            return
        await self.bot.db.remove_guild(row["id"])
        await audit(self.bot, interaction.guild, interaction.user, "Guild removed", row["name"], row["game_name"])
        await interaction.response.edit_message(
            content=f"Removed **{row['name']}** and its officer and player records. Discord roles were left in place.",
            view=None,
        )
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Cancelled. Nothing was removed.", view=None)
        self.stop()


@app_commands.guild_only()
class Guilds(commands.GroupCog, group_name="guild", group_description="Manage guilds and alliances"):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="add", description="Create a guild under a game")
    @app_commands.describe(
        game="The game this guild belongs to",
        name="Guild or alliance name",
        member_role="Role given to approved players",
        officer_role="Role given to this guild's officers",
        officer_plus_role="Optional separate role for Officer+",
    )
    @app_commands.autocomplete(game=game_autocomplete)
    async def add(
        self,
        interaction: discord.Interaction,
        game: str,
        name: app_commands.Range[str, 1, 60],
        member_role: discord.Role,
        officer_role: discord.Role,
        officer_plus_role: Optional[discord.Role] = None,
    ):
        await require_admin(self.bot, interaction)
        game_row = await require_game(self.bot, interaction, game)
        try:
            await self.bot.db.add_guild(
                interaction.guild_id,
                game_row["id"],
                name,
                member_role.id,
                officer_role.id,
                officer_plus_role.id if officer_plus_role else None,
            )
        except sqlite3.IntegrityError:
            raise BotError(f"A guild called **{name}** already exists.")
        await audit(
            self.bot,
            interaction.guild,
            interaction.user,
            "Guild added",
            name,
            f"Game: {game_row['name']}\nMember: {member_role.mention}\nOfficer: {officer_role.mention}\n"
            f"Officer+: {officer_plus_role.mention if officer_plus_role else 'not set'}",
        )
        text = (
            f"Created **{name}** under **{game_row['name']}**.\n"
            f"Next: `/guild channels` to set its channels, then `/officer add` to assign officers."
        )
        warnings = hierarchy_warnings(interaction.guild, [member_role, officer_role, officer_plus_role])
        await interaction.response.send_message(with_warnings(text, warnings), ephemeral=True)

    @app_commands.command(name="roles", description="Change a guild's member, officer or Officer+ role")
    @app_commands.describe(clear_officer_plus_role="Set to True to remove the separate Officer+ role")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def roles(
        self,
        interaction: discord.Interaction,
        guild: str,
        member_role: Optional[discord.Role] = None,
        officer_role: Optional[discord.Role] = None,
        officer_plus_role: Optional[discord.Role] = None,
        clear_officer_plus_role: bool = False,
    ):
        await require_admin(self.bot, interaction)
        row = await require_guild(self.bot, interaction, guild)
        if officer_plus_role and clear_officer_plus_role:
            raise BotError("Choose either a new Officer+ role or clearing it, not both.")
        changes: dict[str, Optional[int]] = {}
        if member_role and member_role.id != row["member_role_id"]:
            changes["member_role_id"] = member_role.id
        if officer_role and officer_role.id != row["officer_role_id"]:
            changes["officer_role_id"] = officer_role.id
        if officer_plus_role and officer_plus_role.id != row["officer_plus_role_id"]:
            changes["officer_plus_role_id"] = officer_plus_role.id
        if clear_officer_plus_role and row["officer_plus_role_id"] is not None:
            changes["officer_plus_role_id"] = None
        if not changes:
            raise BotError("Nothing to change. Pick at least one new role.")

        # Swapping roles on existing holders can take a while.
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.bot.db.update_guild(row["id"], **changes)
        warnings = hierarchy_warnings(interaction.guild, [member_role, officer_role, officer_plus_role])
        reason = f"{row['name']} roles changed by {interaction.user}"
        moved = 0

        async def swap(user_ids, old_id, new_id):
            nonlocal moved
            for user_id in user_ids:
                member = interaction.guild.get_member(user_id)
                if member is None:
                    continue
                warnings.extend(await change_roles(member, add=[new_id], remove=[old_id], reason=reason))
                moved += 1

        officers = await self.bot.db.list_officers(row["id"])
        if "member_role_id" in changes:
            await swap(await self.bot.db.list_member_ids(row["id"]), row["member_role_id"], changes["member_role_id"])
        if "officer_role_id" in changes:
            await swap([o["user_id"] for o in officers], row["officer_role_id"], changes["officer_role_id"])
        if "officer_plus_role_id" in changes:
            plus = [o["user_id"] for o in officers if o["level"] == OFFICER_PLUS]
            await swap(plus, row["officer_plus_role_id"], changes["officer_plus_role_id"])

        summary = "\n".join(f"{k.removesuffix('_id').replace('_', ' ')}: {_role(v)}" for k, v in changes.items())
        await audit(self.bot, interaction.guild, interaction.user, "Guild roles changed", row["name"], summary)
        text = f"Updated roles for **{row['name']}**:\n{summary}\nRole swaps applied to existing holders: {moved}."
        # De-duplicate repeated warnings from many members.
        await interaction.followup.send(with_warnings(text, list(dict.fromkeys(warnings))[:10]), ephemeral=True)

    @app_commands.command(name="channels", description="Set a guild's application, welcome and officer channels")
    @app_commands.describe(
        applications="Where application messages are posted for officers",
        welcome="Where approved players are welcomed",
        officer="Where the daily roster check reports",
    )
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def channels(
        self,
        interaction: discord.Interaction,
        guild: str,
        applications: Optional[discord.TextChannel] = None,
        welcome: Optional[discord.TextChannel] = None,
        officer: Optional[discord.TextChannel] = None,
    ):
        await require_admin(self.bot, interaction)
        row = await require_guild(self.bot, interaction, guild)
        picked = {
            "applications_channel_id": applications,
            "welcome_channel_id": welcome,
            "officer_channel_id": officer,
        }
        changes = {k: ch.id for k, ch in picked.items() if ch is not None}
        if not changes:
            raise BotError("Pick at least one channel to set.")
        await self.bot.db.update_guild(row["id"], **changes)
        warnings = []
        me = interaction.guild.me
        for ch in (c for c in picked.values() if c is not None):
            perms = ch.permissions_for(me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                warnings.append(f"I can't post in {ch.mention}. I need View Channel, Send Messages and Embed Links there.")
        summary = "\n".join(
            f"{k.removesuffix('_channel_id').capitalize()}: {_channel(v)}" for k, v in changes.items()
        )
        await audit(self.bot, interaction.guild, interaction.user, "Guild channels changed", row["name"], summary)
        await interaction.response.send_message(
            with_warnings(f"Updated channels for **{row['name']}**:\n{summary}", warnings), ephemeral=True
        )

    @app_commands.command(name="link", description="Link a guild to its in-game identifier for API checks")
    @app_commands.describe(ingame_id="e.g. STFC 'server:allianceId', SWGOH guild ID. Leave empty to unlink.")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def link(
        self,
        interaction: discord.Interaction,
        guild: str,
        ingame_id: Optional[app_commands.Range[str, 1, 100]] = None,
    ):
        await require_admin(self.bot, interaction)
        row = await require_guild(self.bot, interaction, guild)
        value = ingame_id.strip() if ingame_id else None
        await self.bot.db.update_guild(row["id"], ingame_link=value)
        await audit(
            self.bot, interaction.guild, interaction.user, "Guild API link changed", row["name"], value or "unlinked"
        )
        if value:
            text = f"Linked **{row['name']}** to `{value}`. It will be used once the {row['game_name']} checker is built."
        else:
            text = f"Unlinked **{row['name']}**. No API checks will run for it."
        await interaction.response.send_message(text, ephemeral=True)

    @app_commands.command(name="welcome", description="Edit the welcome message posted when a player is approved")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def welcome(self, interaction: discord.Interaction, guild: str):
        row = await require_guild(self.bot, interaction, guild)
        await require_officer_plus(self.bot, interaction, row)
        await interaction.response.send_modal(WelcomeModal(self.bot, row))

    @app_commands.command(name="info", description="Show a guild's settings and officers")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def info(self, interaction: discord.Interaction, guild: str):
        row = await require_guild(self.bot, interaction, guild)
        await require_officer_plus(self.bot, interaction, row)
        officers = await self.bot.db.list_officers(row["id"])
        players = await self.bot.db.count_members(row["id"])
        embed = discord.Embed(title=row["name"], colour=discord.Colour.blurple())
        embed.add_field(name="Game", value=row["game_name"])
        embed.add_field(name="Registered players", value=str(players))
        embed.add_field(name="In-game link", value=f"`{row['ingame_link']}`" if row["ingame_link"] else "not set")
        embed.add_field(name="Member role", value=_role(row["member_role_id"]))
        embed.add_field(name="Officer role", value=_role(row["officer_role_id"]))
        embed.add_field(name="Officer+ role", value=_role(row["officer_plus_role_id"]))
        embed.add_field(name="Applications", value=_channel(row["applications_channel_id"]))
        embed.add_field(name="Welcome", value=_channel(row["welcome_channel_id"]))
        embed.add_field(name="Officer channel", value=_channel(row["officer_channel_id"]))
        officer_lines = [f"<@{o['user_id']}>: {LEVEL_LABEL[o['level']]}" for o in officers]
        embed.add_field(name="Officers", value="\n".join(officer_lines)[:1024] or "none assigned", inline=False)
        embed.add_field(
            name="Welcome message",
            value=(row["welcome_message"] or f"{DEFAULT_WELCOME} *(standard)*")[:1024],
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="list", description="List all guilds")
    async def list_(self, interaction: discord.Interaction):
        await require_admin(self.bot, interaction)
        rows = await self.bot.db.list_guilds(interaction.guild_id)
        if not rows:
            await interaction.response.send_message("No guilds yet. Add one with `/guild add`.", ephemeral=True)
            return
        lines = [f"**{r['name']}** ({r['game_name']}): {_role(r['member_role_id'])}" for r in rows]
        embed = discord.Embed(title="Guilds", description="\n".join(lines)[:4000], colour=discord.Colour.blurple())
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="remove", description="Delete a guild and its records (roles are left in place)")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def remove(self, interaction: discord.Interaction, guild: str):
        await require_admin(self.bot, interaction)
        row = await require_guild(self.bot, interaction, guild)
        officers = len(await self.bot.db.list_officers(row["id"]))
        players = await self.bot.db.count_members(row["id"])
        await interaction.response.send_message(
            f"Delete **{row['name']}**? This removes its {officers} officer and {players} player record(s) "
            "from the bot. Discord roles and channels are not touched. This can't be undone.",
            view=ConfirmRemove(self.bot, row, interaction.user.id),
            ephemeral=True,
        )


async def setup(bot):
    await bot.add_cog(Guilds(bot))
