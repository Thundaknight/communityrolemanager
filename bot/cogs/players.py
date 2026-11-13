"""Manual roster tools: /addplayer, /removeplayer, /editplayer, /roster, /whois, /mynames,
and cleanup when someone leaves the server."""
from __future__ import annotations

import json
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from ..common import (
    LEVEL_LABEL,
    BotError,
    audit,
    change_roles,
    guild_autocomplete,
    guild_display,
    is_admin,
    is_officer_or_admin,
    officer_level,
    require_guild,
    with_warnings,
)
from .applications import (
    _dt,
    clean_field,
    enforce_one_guild_per_game,
    notify_channel,
    delete_application_message,
    remove_membership,
)

log = logging.getLogger("rolebot")

PAGE_SIZE = 20
EXTRA_HELP = "Second detail for games that need one: SWGOH ally code, or WoW: Forever surname"


async def require_officer(bot, interaction: discord.Interaction, guild_row) -> None:
    if not await is_officer_or_admin(bot, interaction.user, guild_row["id"]):
        raise BotError(f"Only officers of **{guild_row['name']}** and admins can do this.")


async def build_identity(bot, guild_row, playername: str, extra: Optional[str]) -> tuple[str, dict]:
    """Turn the command inputs into (roster name, extra fields) using the game's join fields."""
    game = await bot.db.get_game_by_id(guild_row["game_id"])
    fields = json.loads(game["join_fields"])
    name = clean_field(fields[0], playername)
    if not name:
        raise BotError("The in-game name can't be empty.")
    extras: dict[str, str] = {}
    second = fields[1] if len(fields) > 1 else None
    if extra is not None and extra.strip():
        if second is None:
            raise BotError(f"{guild_row['game_name']} only needs a player name, so leave `extra` empty.")
        extras[second["key"]] = clean_field(second, extra)
    if extras.get("surname"):
        name = f"{name} {extras['surname']}"
    return name, extras


def describe_extra(extra_json: str) -> str:
    extra = json.loads(extra_json or "{}")
    return f" · ally code {extra['ally_code']}" if extra.get("ally_code") else ""


class RosterView(discord.ui.View):
    """Previous/Next paging over a snapshot of the roster. Shown privately to one person."""

    def __init__(self, title: str, lines: list[str]):
        super().__init__(timeout=300)
        self.title = title
        self.lines = lines
        self.page = 0
        self.pages = max(1, -(-len(lines) // PAGE_SIZE))
        self._sync()

    def _sync(self) -> None:
        self.previous.disabled = self.page == 0
        self.next.disabled = self.page >= self.pages - 1

    def embed(self) -> discord.Embed:
        chunk = self.lines[self.page * PAGE_SIZE : (self.page + 1) * PAGE_SIZE]
        embed = discord.Embed(
            title=self.title,
            description="\n".join(chunk) or "No players registered yet.",
            colour=discord.Colour.blurple(),
        )
        embed.set_footer(text=f"{len(self.lines)} player(s) · page {self.page + 1} of {self.pages}")
        return embed

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = max(0, self.page - 1)
        self._sync()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = min(self.pages - 1, self.page + 1)
        self._sync()
        await interaction.response.edit_message(embed=self.embed(), view=self)


class Players(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    # ---- /addplayer -------------------------------------------------------
    @app_commands.guild_only()
    @app_commands.command(name="addplayer", description="Add an existing player to a guild without an application")
    @app_commands.describe(
        playername="Their in-game name", guild="The guild or alliance", member="Their Discord account", extra=EXTRA_HELP
    )
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def addplayer(
        self,
        interaction: discord.Interaction,
        playername: app_commands.Range[str, 1, 64],
        guild: str,
        member: discord.Member,
        extra: Optional[app_commands.Range[str, 1, 64]] = None,
    ):
        bot = self.bot
        row = await require_guild(bot, interaction, guild)
        await require_officer(bot, interaction, row)
        if member.bot:
            raise BotError("Bots can't be added as players.")
        existing = await bot.db.get_member(row["id"], member.id)
        if existing is not None:
            raise BotError(
                f"{member.mention} is already in **{row['name']}** as "
                f"**{discord.utils.escape_markdown(existing['ingame_name'])}**. Use `/editplayer` to change the name."
            )
        name, extras = await build_identity(bot, row, playername, extra)

        await interaction.response.defer(ephemeral=True, thinking=True)
        warnings = await enforce_one_guild_per_game(bot, interaction.guild, row, member, interaction.user)
        await bot.db.add_member(interaction.guild_id, row["id"], member.id, name, extras, "manual", interaction.user.id)
        warnings.extend(
            await change_roles(
                member,
                add=[row["member_role_id"]],
                remove=[row["initiate_role_id"]],
                reason=f"Added to {row['name']} by {interaction.user}",
            )
        )
        # An application they already had waiting is now moot: close it as approved.
        pending = await bot.db.get_pending_application(row["id"], member.id)
        if pending is not None and await bot.db.decide_application(pending["id"], "approved", interaction.user.id):
            await delete_application_message(bot, interaction.guild, pending)
        await audit(bot, interaction.guild, interaction.user, "Player added", member.mention, f"{guild_display(row)}: {name}")
        await interaction.followup.send(
            with_warnings(
                f"Added {member.mention} to **{row['name']}** as **{discord.utils.escape_markdown(name)}**.", warnings
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ---- /removeplayer ----------------------------------------------------
    @app_commands.guild_only()
    @app_commands.command(name="removeplayer", description="Remove a player from a guild and take the role away")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def removeplayer(self, interaction: discord.Interaction, guild: str, member: discord.User):
        bot = self.bot
        row = await require_guild(bot, interaction, guild)
        await require_officer(bot, interaction, row)
        removed, warnings = await remove_membership(
            bot, interaction.guild, row, member.id, f"Removed from {row['name']} by {interaction.user}"
        )
        if removed is None:
            raise BotError(f"{member.mention} is not registered in **{row['name']}**.")
        await audit(
            bot, interaction.guild, interaction.user, "Player removed", member.mention,
            f"{guild_display(row)}: {removed['ingame_name']}",
        )
        await interaction.response.send_message(
            with_warnings(
                f"Removed {member.mention} (**{discord.utils.escape_markdown(removed['ingame_name'])}**) "
                f"from **{row['name']}**.",
                warnings,
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ---- /editplayer ------------------------------------------------------
    @app_commands.guild_only()
    @app_commands.command(name="editplayer", description="Correct a player's registered in-game name")
    @app_commands.describe(new_name="The corrected in-game name", extra=EXTRA_HELP)
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def editplayer(
        self,
        interaction: discord.Interaction,
        guild: str,
        member: discord.User,
        new_name: app_commands.Range[str, 1, 64],
        extra: Optional[app_commands.Range[str, 1, 64]] = None,
    ):
        bot = self.bot
        row = await require_guild(bot, interaction, guild)
        await require_officer(bot, interaction, row)
        existing = await bot.db.get_member(row["id"], member.id)
        if existing is None:
            raise BotError(f"{member.mention} is not registered in **{row['name']}**. Use `/addplayer` first.")
        name, extras = await build_identity(bot, row, new_name, extra)
        # Keep details that weren't re-entered (for example an ally code).
        merged = {**json.loads(existing["extra"] or "{}"), **extras}
        if "surname" in merged and "surname" not in extras:
            name = f"{name} {merged['surname']}"
        await bot.db.update_member(row["id"], member.id, name, merged)
        await audit(
            bot, interaction.guild, interaction.user, "Player edited", member.mention,
            f"{guild_display(row)}: {existing['ingame_name']} → {name}",
        )
        await interaction.response.send_message(
            f"{member.mention} in **{row['name']}**: **{discord.utils.escape_markdown(existing['ingame_name'])}** "
            f"→ **{discord.utils.escape_markdown(name)}**.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ---- /roster ----------------------------------------------------------
    @app_commands.guild_only()
    @app_commands.command(name="roster", description="List a guild's players with in-game and Discord names")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def roster(self, interaction: discord.Interaction, guild: str):
        bot = self.bot
        row = await require_guild(bot, interaction, guild)
        await require_officer(bot, interaction, row)
        lines = []
        for m in await bot.db.list_members(row["id"]):
            person = interaction.guild.get_member(m["user_id"])
            who = (
                f"<@{m['user_id']}> ({discord.utils.escape_markdown(person.display_name)})"
                if person is not None
                else f"<@{m['user_id']}> (not in server)"
            )
            added = discord.utils.format_dt(_dt(m["added_at"]), "d")
            lines.append(
                f"**{discord.utils.escape_markdown(m['ingame_name'])}**{describe_extra(m['extra'])} · {who} · {added}"
            )
        view = RosterView(f"{row['name']} roster", lines)
        await interaction.response.send_message(
            embed=view.embed(), view=view if view.pages > 1 else discord.utils.MISSING, ephemeral=True
        )

    # ---- /whois -----------------------------------------------------------
    @app_commands.guild_only()
    @app_commands.command(name="whois", description="Show a member's registered in-game names")
    async def whois(self, interaction: discord.Interaction, member: discord.User):
        bot = self.bot
        entries = await bot.db.memberships_of_user(interaction.guild_id, member.id)
        if not await is_admin(bot, interaction.user):
            mine = {
                g["id"]
                for g in await bot.db.list_guilds(interaction.guild_id)
                if await officer_level(bot, interaction.user, g) is not None
            }
            if not mine:
                raise BotError("Only officers and admins can use this. Try `/mynames` for your own registrations.")
            entries = [e for e in entries if e["guild_id"] in mine]  # officers see their own guilds only
        if not entries:
            text = f"{member.mention} has no registrations in the guilds you can see."
        else:
            text = f"Registrations for {member.mention}:\n" + "\n".join(
                f"- **{e['guild_name']}** ({e['game_name']}): "
                f"{discord.utils.escape_markdown(e['ingame_name'])}{describe_extra(e['extra'])}"
                for e in entries
            )
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    # ---- /mynames ---------------------------------------------------------
    @app_commands.guild_only()
    @app_commands.command(name="mynames", description="Show your own guild registrations and pending applications")
    async def mynames(self, interaction: discord.Interaction):
        bot = self.bot
        entries = await bot.db.memberships_of_user(interaction.guild_id, interaction.user.id)
        pending = await bot.db.pending_applications_of_user(interaction.guild_id, interaction.user.id)
        lines = [
            f"- **{e['guild_name']}** ({e['game_name']}): "
            f"{discord.utils.escape_markdown(e['ingame_name'])}{describe_extra(e['extra'])}"
            for e in entries
        ]
        lines += [f"- **{p['guild_name']}**: application waiting for an officer" for p in pending]
        text = "Your registrations:\n" + "\n".join(lines) if lines else "You aren't registered in any guild yet."
        await interaction.response.send_message(text, ephemeral=True)

    # ---- leaving the server -----------------------------------------------
    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        try:
            await self.cleanup_departed(member.guild, member)
        except Exception:
            log.exception("Cleanup failed for departed member %s", member.id)

    async def cleanup_departed(self, guild: discord.Guild, user) -> None:
        """Clear roster entries, officer posts and pending applications of someone who left."""
        bot = self.bot
        for entry in await bot.db.memberships_of_user(guild.id, user.id):
            await bot.db.remove_member(entry["guild_id"], user.id)
            await audit(
                bot, guild, None, "Player removed (left the server)", f"{user} ({user.id})",
                f"{entry['guild_name']} ({entry['game_name']}): {entry['ingame_name']}",
            )
            await notify_channel(
                guild,
                entry["officer_channel_id"],
                f"**{discord.utils.escape_markdown(entry['ingame_name'])}** ({discord.utils.escape_markdown(str(user))}) "
                f"left the server and was removed from the **{entry['guild_name']}** ({entry['game_name']}) roster.",
            )
        for post in await bot.db.officer_posts_of_user(guild.id, user.id):
            await bot.db.remove_officer(post["guild_id"], user.id)
            await audit(
                bot, guild, None, "Officer removed (left the server)", f"{user} ({user.id})",
                f"{post['guild_name']} ({post['game_name']}) (was {LEVEL_LABEL[post['level']]})",
            )
        for app in await bot.db.pending_applications_of_user(guild.id, user.id):
            if await bot.db.decide_application(app["id"], "withdrawn", None, "Closed: the applicant left the server"):
                await delete_application_message(bot, guild, app)


async def setup(bot):
    await bot.add_cog(Players(bot))
