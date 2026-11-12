"""Shared helpers: errors, permission checks, lookups, autocomplete, role changes, audit."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Iterable, Optional

import discord
from discord import app_commands

from .db import OFFICER_PLUS

if TYPE_CHECKING:
    from .main import RoleBot

log = logging.getLogger("rolebot")

DEFAULT_WELCOME = "Welcome {member} to **{guild}**! In-game name: {ingame_name}"

LEVEL_LABEL = {"officer": "Officer", "officer_plus": "Officer+"}


class BotError(app_commands.AppCommandError):
    """An expected problem; its text is shown privately to whoever ran the command."""


# ---- permissions ------------------------------------------------------------
async def is_admin(bot: "RoleBot", member: discord.Member) -> bool:
    if member.guild_permissions.manage_guild:
        return True
    settings = await bot.db.get_settings(member.guild.id)
    role_id = settings["admin_role_id"]
    return role_id is not None and any(r.id == role_id for r in member.roles)


async def require_admin(bot: "RoleBot", interaction: discord.Interaction) -> None:
    if not await is_admin(bot, interaction.user):
        raise BotError("Only server admins can use this command.")


async def require_officer_plus(bot: "RoleBot", interaction: discord.Interaction, guild_row) -> bool:
    """Allow admins and this guild's Officer+. Returns True when the caller is an admin."""
    if await is_admin(bot, interaction.user):
        return True
    officer = await bot.db.get_officer(guild_row["id"], interaction.user.id)
    if officer is None or officer["level"] != OFFICER_PLUS:
        raise BotError(f"Only admins and Officer+ of **{guild_row['name']}** can do this.")
    return False


async def is_officer_or_admin(bot: "RoleBot", member: discord.Member, guild_id: int) -> bool:
    """Admins, and officers of either level assigned to this guild."""
    if await is_admin(bot, member):
        return True
    return await bot.db.get_officer(guild_id, member.id) is not None


# ---- lookups ----------------------------------------------------------------
async def require_game(bot: "RoleBot", interaction: discord.Interaction, name: str):
    row = await bot.db.get_game(interaction.guild_id, name)
    if row is None:
        raise BotError(f"No game called **{name}**. Use `/game list` to see the games.")
    return row


def guild_display(row) -> str:
    """How a guild is shown in pick lists: the game is included because two games may each
    have a guild with the same name."""
    return f"{row['name']} ({row['game_name']})"


async def require_guild(bot: "RoleBot", interaction: discord.Interaction, name: str):
    """Find the guild a command refers to. Accepts a pick-list entry ("SNOW (STFC)") or a bare
    name; a bare name that exists in more than one game is refused rather than guessed."""
    wanted = name.strip().casefold()
    rows = await bot.db.list_guilds(interaction.guild_id)
    matches = [r for r in rows if guild_display(r).casefold() == wanted]
    if not matches:
        matches = [r for r in rows if r["name"].casefold() == wanted]
    if not matches:
        raise BotError(f"No guild called **{name}**.")
    if len(matches) > 1:
        options = ", ".join(f"`{guild_display(r)}`" for r in matches)
        raise BotError(
            f"There are {len(matches)} guilds called **{matches[0]['name']}**. Pick one from the list: {options}."
        )
    return await bot.db.get_guild_by_id(matches[0]["id"])


async def game_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    rows = await interaction.client.db.list_games(interaction.guild_id)
    cur = current.lower()
    return [app_commands.Choice(name=r["name"], value=r["name"]) for r in rows if cur in r["name"].lower()][:25]


async def guild_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    rows = await interaction.client.db.list_guilds(interaction.guild_id)
    cur = current.lower()
    choices = []
    for r in rows:
        display = guild_display(r)
        if cur in display.lower():
            # Discord caps a choice at 100 characters; fall back to the bare name if needed.
            choices.append(app_commands.Choice(name=display[:100], value=display if len(display) <= 100 else r["name"]))
    return choices[:25]


# ---- role changes -----------------------------------------------------------
async def change_roles(
    member: discord.Member,
    *,
    add: Iterable[Optional[int]] = (),
    remove: Iterable[Optional[int]] = (),
    reason: str,
) -> list[str]:
    """Add and remove roles by ID. Returns human-readable warnings instead of raising,
    so the bot's own record still changes when Discord refuses a role edit."""
    warnings: list[str] = []
    for role_id, adding in [(r, True) for r in add] + [(r, False) for r in remove]:
        if role_id is None:
            continue
        role = member.guild.get_role(role_id)
        if role is None:
            warnings.append(f"Role `{role_id}` no longer exists.")
            continue
        has = role in member.roles
        if adding == has:
            continue
        try:
            if adding:
                await member.add_roles(role, reason=reason)
            else:
                await member.remove_roles(role, reason=reason)
        except discord.Forbidden:
            warnings.append(
                f"I couldn't {'give' if adding else 'remove'} {role.mention}. "
                "My role must be above it and I need Manage Roles."
            )
        except discord.HTTPException as exc:
            warnings.append(f"Discord error changing {role.mention}: {exc.text or exc}")
    return warnings


def hierarchy_warnings(guild: discord.Guild, roles: Iterable[Optional[discord.Role]]) -> list[str]:
    """Warn early when the bot will not be able to hand out a role."""
    me = guild.me
    out = []
    if me is not None and not me.guild_permissions.manage_roles:
        out.append("I don't have the Manage Roles permission yet.")
    for role in roles:
        if role is None:
            continue
        if role.managed or role.is_default():
            out.append(f"{role.mention} is managed by Discord or an integration and can't be assigned.")
        elif me is not None and role >= me.top_role:
            out.append(f"{role.mention} is above my highest role, so I can't assign it. Move my role above it.")
    return out


def with_warnings(text: str, warnings: list[str]) -> str:
    if not warnings:
        return text
    return text + "\n\n**Needs attention:**\n" + "\n".join(f"- {w}" for w in warnings)


# ---- welcome message ----------------------------------------------------------
# Shown in the welcome-message editor. Keep in step with render_welcome below.
WELCOME_PLACEHOLDERS = (
    ("{member}", "mentions the new player"),
    ("{ingame_name}", "their in-game name"),
    ("{guild}", "this guild's name"),
    ("{game}", "the game's name"),
    ("{level}", "their in-game level from the roster check (STFC, WoW: Forever, SWGOH)"),
)
UNKNOWN_LEVEL = "unknown"


def render_welcome(
    template: Optional[str],
    *,
    member: str,
    ingame_name: str,
    guild: str,
    game: str = "",
    level: Optional[int] = None,
) -> str:
    text = template or DEFAULT_WELCOME
    values = {
        "{member}": member,
        "{ingame_name}": ingame_name,
        "{guild}": guild,
        "{game}": game,
        "{level}": str(level) if level is not None else UNKNOWN_LEVEL,
    }
    for placeholder, value in values.items():
        text = text.replace(placeholder, value)
    return text


# ---- audit ------------------------------------------------------------------
async def audit(
    bot: "RoleBot",
    guild: discord.Guild,
    actor: Optional[discord.abc.User],
    action: str,
    target: str = "",
    details: str = "",
) -> None:
    """Record an action in the database and mirror it to the audit channel if one is set."""
    await bot.db.add_audit(guild.id, actor.id if actor else None, action, target, details)
    settings = await bot.db.get_settings(guild.id)
    channel_id = settings["audit_channel_id"]
    if channel_id is None:
        return
    channel = guild.get_channel(channel_id)
    if channel is None:
        log.warning("Audit channel %s not found", channel_id)
        return
    embed = discord.Embed(title=action, colour=discord.Colour.blurple(), timestamp=discord.utils.utcnow())
    if actor is not None:
        embed.add_field(name="By", value=f"{actor.mention} ({actor})", inline=True)
    if target:
        embed.add_field(name="Target", value=target[:1024], inline=True)
    if details:
        embed.add_field(name="Details", value=details[:1024], inline=False)
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as exc:
        log.warning("Could not post to audit channel: %s", exc)
