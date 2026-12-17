"""/guild: create guilds and manage their roles, channels, API link and welcome message."""
from __future__ import annotations

import sqlite3
from typing import Literal, Optional

import discord
from discord import app_commands
from discord.ext import commands

from ..champions import CHAMPIONS, holder_of, sync_champions
from ..checkers import CheckError, LinkMismatch, get_checker, get_roster
from ..common import (
    DEFAULT_WELCOME,
    UNKNOWN_LEVEL,
    WELCOME_MAX_LENGTH,
    WELCOME_PLACEHOLDERS,
    LEVEL_LABEL,
    BotError,
    audit,
    change_roles,
    describe_officers,
    game_autocomplete,
    guild_autocomplete,
    guild_display,
    hierarchy_warnings,
    render_welcome,
    require_admin,
    require_game,
    require_guild,
    require_officer_plus,
    with_warnings,
)
from ..db import OFFICER_PLUS
from .applications import panel_embed, panel_view


def _role(role_id: Optional[int]) -> str:
    return f"<@&{role_id}>" if role_id else "not set"


def _channel(channel_id: Optional[int]) -> str:
    return f"<#{channel_id}>" if channel_id else "not set"


async def delete_panel(guild: discord.Guild, row) -> None:
    """Remove a guild's existing Join/Leave panel message, if it is still there."""
    if row["panel_channel_id"] is None or row["panel_message_id"] is None:
        return
    channel = guild.get_channel(row["panel_channel_id"])
    if channel is None:
        return
    try:
        await channel.get_partial_message(row["panel_message_id"]).delete()
    except discord.HTTPException:
        pass


ROLE_COLUMNS = ("member_role_id", "officer_role_id", "officer_plus_role_id", "initiate_role_id")
CHANNEL_COLUMNS = ("applications_channel_id", "welcome_channel_id", "officer_channel_id")


def post_problem(channel, me) -> Optional[str]:
    """Why the bot can't post in a channel, or None if it can."""
    perms = channel.permissions_for(me)
    if perms.view_channel and perms.send_messages and perms.embed_links:
        return None
    return f"I can't post in {channel.mention}. I need View Channel, Send Messages and Embed Links there."


def check_role_changes(row, changes: dict[str, Optional[int]]) -> None:
    """Refuse role combinations that would hand out officer powers or remove the wrong role."""
    final = {k: changes.get(k, row[k]) for k in ROLE_COLUMNS}
    if final["member_role_id"] is None or final["officer_role_id"] is None:
        raise BotError("A guild always needs a member role and an officer role.")
    if final["initiate_role_id"] is not None and final["initiate_role_id"] in (final["member_role_id"], final["officer_role_id"]):
        raise BotError("The initiate role must be different from the member and officer roles.")
    if final["member_role_id"] in (final["officer_role_id"], final["officer_plus_role_id"]):
        raise BotError(
            "The officer and Officer+ roles must be different from the member role, "
            "because anyone holding an officer role can approve applications."
        )


async def apply_role_changes(bot, guild: discord.Guild, actor, row, changes: dict[str, Optional[int]],
                             via: str = "") -> tuple[str, int, list[str]]:
    """Save new guild roles and move existing holders from the old role to the new one (as /guild roles does).
    Call check_role_changes first. Returns (summary, role swaps, warnings)."""
    await bot.db.update_guild(row["id"], **changes)
    warnings = hierarchy_warnings(guild, [guild.get_role(v) for v in changes.values() if v is not None])
    reason = f"{row['name']} roles changed by {actor}"
    moved = 0

    async def swap(user_ids, old_id, new_id):
        nonlocal moved
        for user_id in user_ids:
            member = guild.get_member(user_id)
            if member is None:
                continue
            warnings.extend(await change_roles(member, add=[new_id], remove=[old_id], reason=reason))
            moved += 1

    officers = await bot.db.list_officers(row["id"])
    if "member_role_id" in changes:
        await swap(await bot.db.list_member_ids(row["id"]), row["member_role_id"], changes["member_role_id"])
    if "officer_role_id" in changes:
        await swap([o["user_id"] for o in officers], row["officer_role_id"], changes["officer_role_id"])
    if "officer_plus_role_id" in changes:
        plus = [o["user_id"] for o in officers if o["level"] == OFFICER_PLUS]
        await swap(plus, row["officer_plus_role_id"], changes["officer_plus_role_id"])

    summary = "\n".join(f"{k.removesuffix('_id').replace('_', ' ')}: {_role(v)}" for k, v in changes.items())
    await audit(bot, guild, actor, "Guild roles changed", guild_display(row), summary + via)
    # De-duplicate repeated warnings from many members.
    return summary, moved, list(dict.fromkeys(warnings))[:10]


async def apply_channel_changes(bot, guild: discord.Guild, actor, row, changes: dict[str, int], via: str = "") -> tuple[str, list[str]]:
    """Save a guild's applications, welcome and officer channels. Returns (summary, warnings)."""
    await bot.db.update_guild(row["id"], **changes)
    warnings = []
    for channel_id in changes.values():
        channel = guild.get_channel(channel_id)
        problem = post_problem(channel, guild.me) if channel is not None else f"Channel `{channel_id}` doesn't exist."
        if problem:
            warnings.append(problem)
    summary = "\n".join(f"{k.removesuffix('_channel_id').capitalize()}: {_channel(v)}" for k, v in changes.items())
    await audit(bot, guild, actor, "Guild channels changed", guild_display(row), summary + via)
    return summary, warnings


async def post_panel(bot, guild: discord.Guild, actor, row, channel, via: str = "") -> list[str]:
    """Post a guild's Join/Leave panel in `channel` and delete the old one. Raises BotError if it can't post."""
    problem = post_problem(channel, guild.me)
    if problem:
        raise BotError(problem)
    try:
        message = await channel.send(embed=panel_embed(row), view=panel_view(row["id"]))
    except discord.HTTPException as exc:
        raise BotError(f"I couldn't post the panel in {channel.mention}: {exc}")
    await delete_panel(guild, row)  # one panel per guild; the old one is replaced
    await bot.db.update_guild(row["id"], panel_channel_id=channel.id, panel_message_id=message.id)
    await audit(bot, guild, actor, "Panel posted", guild_display(row), channel.mention + via)
    warnings = []
    if row["applications_channel_id"] is None:
        warnings.append("No applications channel is set, so Join won't work yet. Use `/guild channels`.")
    if row["welcome_channel_id"] is None:
        warnings.append("No welcome channel is set, so approved players won't get a welcome message.")
    return warnings


class WelcomeModal(discord.ui.Modal):
    def __init__(self, bot, guild_row):
        super().__init__(title=f"Welcome: {guild_row['name']}"[:45])
        self.bot = bot
        self.guild_row = guild_row
        # Help text inside the form, since the box's own hint is hidden once it has text in it.
        self.add_item(
            discord.ui.TextDisplay(
                "**Placeholders you can use**\n"
                + "\n".join(f"`{name}` {meaning}" for name, meaning in WELCOME_PLACEHOLDERS)
                + f"\n-# `{{level}}` shows \"{UNKNOWN_LEVEL}\" when the roster check can't find the player."
            )
        )
        self.text = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            default=guild_row["welcome_message"] or DEFAULT_WELCOME,
            required=False,
            max_length=WELCOME_MAX_LENGTH,
        )
        self.add_item(
            discord.ui.Label(
                text="Message",
                description="Leave empty to reset to the standard wording.",
                component=self.text,
            )
        )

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
            guild_display(self.guild_row),
            text or "",
        )
        preview = render_welcome(
            text,
            member=interaction.user.mention,
            ingame_name="ExamplePlayer",
            guild=self.guild_row["name"],
            game=self.guild_row["game_name"],
            level=42,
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
        await delete_panel(interaction.guild, row)
        await audit(self.bot, interaction.guild, interaction.user, "Guild removed", guild_display(row), row["game_name"])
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
        initiate_role="Optional role from onboarding that is removed once a player is approved",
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
        initiate_role: Optional[discord.Role] = None,
    ):
        await require_admin(self.bot, interaction)
        game_row = await require_game(self.bot, interaction, game)
        if initiate_role is not None and initiate_role.id in (member_role.id, officer_role.id):
            raise BotError("The initiate role must be different from the member and officer roles.")
        # Holding an officer role makes someone an officer, so it can't be a role members hold.
        if officer_role.id == member_role.id or (officer_plus_role is not None and officer_plus_role.id == member_role.id):
            raise BotError(
                "The officer and Officer+ roles must be different from the member role, "
                "because anyone holding an officer role can approve applications."
            )
        try:
            await self.bot.db.add_guild(
                interaction.guild_id,
                game_row["id"],
                name,
                member_role.id,
                officer_role.id,
                officer_plus_role.id if officer_plus_role else None,
                initiate_role.id if initiate_role else None,
            )
        except sqlite3.IntegrityError:
            raise BotError(f"**{game_row['name']}** already has a guild called **{name}**.")
        await audit(
            self.bot,
            interaction.guild,
            interaction.user,
            "Guild added",
            name,
            f"Game: {game_row['name']}\nMember: {member_role.mention}\nOfficer: {officer_role.mention}\n"
            f"Officer+: {officer_plus_role.mention if officer_plus_role else 'not set'}\n"
            f"Initiate: {initiate_role.mention if initiate_role else 'not set'}",
        )
        text = (
            f"Created **{name}** under **{game_row['name']}**.\n"
            f"Next: `/guild channels` to set its channels, then `/officer add` to assign officers."
        )
        warnings = hierarchy_warnings(interaction.guild, [member_role, officer_role, officer_plus_role, initiate_role])
        if initiate_role is None:
            text += "\nNo initiate role is set. If onboarding gives one, add it with `/guild roles`."
        await interaction.response.send_message(with_warnings(text, warnings), ephemeral=True)

    @app_commands.command(name="roles", description="Change a guild's member, officer or Officer+ role")
    @app_commands.describe(
        initiate_role="Role from onboarding that is removed once a player is approved",
        clear_officer_plus_role="Set to True to remove the separate Officer+ role",
        clear_initiate_role="Set to True to stop removing an initiate role on approval",
    )
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def roles(
        self,
        interaction: discord.Interaction,
        guild: str,
        member_role: Optional[discord.Role] = None,
        officer_role: Optional[discord.Role] = None,
        officer_plus_role: Optional[discord.Role] = None,
        initiate_role: Optional[discord.Role] = None,
        clear_officer_plus_role: bool = False,
        clear_initiate_role: bool = False,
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
        if initiate_role and clear_initiate_role:
            raise BotError("Choose either a new initiate role or clearing it, not both.")
        if initiate_role and initiate_role.id != row["initiate_role_id"]:
            changes["initiate_role_id"] = initiate_role.id
        if clear_initiate_role and row["initiate_role_id"] is not None:
            changes["initiate_role_id"] = None
        if not changes:
            raise BotError("Nothing to change. Pick at least one new role.")
        check_role_changes(row, changes)

        # Swapping roles on existing holders can take a while.
        await interaction.response.defer(ephemeral=True, thinking=True)
        summary, moved, warnings = await apply_role_changes(self.bot, interaction.guild, interaction.user, row, changes)
        text = f"Updated roles for **{row['name']}**:\n{summary}\nRole swaps applied to existing holders: {moved}."
        await interaction.followup.send(with_warnings(text, warnings), ephemeral=True)

    @app_commands.command(name="champions", description="Set the roles for the level-60 leaderboard champions")
    @app_commands.describe(
        death_role="Role for the top of the Hall of Fewest Deaths (WoW Champion of Death)",
        questing_role="Role for the player with the most quests at 60 (WoW Questing Champion)",
        pvp_role="Role for the player with the most honorable kills at 60 (WoW PVP Champion)",
        clear="Stop using champion roles for this guild (the roles themselves stay in Discord)",
    )
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def champions(
        self,
        interaction: discord.Interaction,
        guild: str,
        death_role: Optional[discord.Role] = None,
        questing_role: Optional[discord.Role] = None,
        pvp_role: Optional[discord.Role] = None,
        clear: bool = False,
    ):
        await require_admin(self.bot, interaction)
        row = await require_guild(self.bot, interaction, guild)
        if row["checker"] != "wowforever":
            raise BotError(f"Champion roles are for WoW: Forever guilds, and **{row['name']}** isn't one.")
        picked = {"death_champion_role_id": death_role, "quest_champion_role_id": questing_role, "honor_champion_role_id": pvp_role}
        chosen = {col: role for col, role in picked.items() if role is not None}
        if clear and chosen:
            raise BotError("Choose either new roles or `clear`, not both.")
        if not chosen and not clear:
            raise BotError("Pick at least one role to set, or use `clear`.")
        if len({r.id for r in chosen.values()}) != len(chosen):
            raise BotError("Each leaderboard needs its own role.")
        # The bot takes a champion role away from everyone but the current champion, so it must never be a
        # role that means something else (membership, officers, or another guild's champion).
        in_use: set[int] = set()
        for other in await self.bot.db.list_guilds(interaction.guild_id):
            full = await self.bot.db.get_guild_by_id(other["id"])
            in_use |= {full[c] for c in ("member_role_id", "officer_role_id", "officer_plus_role_id", "initiate_role_id") if full[c]}
            if full["id"] != row["id"]:
                in_use |= {full[c.column] for c in CHAMPIONS if full[c.column]}
        for role in chosen.values():
            if role.is_default() or role.managed:
                raise BotError(f"{role.mention} can't be used: it is @everyone or managed by an integration.")
            if role.id in in_use:
                raise BotError(
                    f"{role.mention} is already used as a member, officer, initiate or champion role. The bot removes a "
                    "champion role from everyone except the current champion, so pick a role made just for this."
                )
        await interaction.response.defer(ephemeral=True, thinking=True)
        changes: dict = {col: role.id for col, role in chosen.items()}
        if clear:
            changes = {c.column: None for c in CHAMPIONS}
        await self.bot.db.update_guild(row["id"], **changes)
        full = await self.bot.db.get_guild_by_id(row["id"])
        warnings = hierarchy_warnings(interaction.guild, chosen.values())
        warnings += await sync_champions(self.bot, interaction.guild, full, f"Champion roles set by {interaction.user}")
        lines = []
        for champion in CHAMPIONS:
            role_id = full[champion.column]
            if not role_id:
                lines.append(f"**{champion.title}**: not set")
                continue
            _, holder = await holder_of(self.bot, interaction.guild, full, champion)
            lines.append(f"**{champion.title}**: {_role(role_id)}, held by {holder.mention if holder else 'nobody yet'}")
        await audit(self.bot, interaction.guild, interaction.user, "Champion roles changed", guild_display(row), "\n".join(lines))
        text = f"Champion roles for **{row['name']}**:\n" + "\n".join(lines)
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
        summary, warnings = await apply_channel_changes(self.bot, interaction.guild, interaction.user, row, changes)
        await interaction.response.send_message(
            with_warnings(f"Updated channels for **{row['name']}**:\n{summary}", warnings), ephemeral=True
        )

    @app_commands.command(name="link", description="Link a guild to its in-game guild or alliance for roster checks")
    @app_commands.describe(
        ingame_id="STFC: alliance ID/URL. SWGOH: guild ID or ally code. WoW/EVE: guild, corp or alliance name",
        region="WoW: Forever only: the region the guild plays in",
        server="STFC only: the alliance's server number, so the wrong server can never be matched",
    )
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def link(
        self,
        interaction: discord.Interaction,
        guild: str,
        ingame_id: Optional[app_commands.Range[str, 1, 200]] = None,
        server: Optional[app_commands.Range[int, 1, 99999]] = None,
        region: Optional[Literal["us", "eu", "kr", "tw"]] = None,
    ):
        await require_admin(self.bot, interaction)
        row = await require_guild(self.bot, interaction, guild)
        if not ingame_id or not ingame_id.strip():
            if server is not None or region is not None:
                # A server or region with no ID is almost certainly a missed option, not an unlink.
                raise BotError(
                    "`ingame_id` is missing, so nothing was changed. Fill it in with the in-game guild "
                    "(for WoW: Forever, the guild's exact in-game name). To unlink, leave every option empty."
                )
            await self.bot.db.update_guild(row["id"], ingame_link=None)
            await audit(self.bot, interaction.guild, interaction.user, "Guild API link changed", guild_display(row), "unlinked")
            await interaction.response.send_message(
                f"Unlinked **{row['name']}**. No roster checks will run for it.", ephemeral=True
            )
            return

        checker = get_checker(row["checker"])
        if checker is None:
            # No checker for this game yet: keep the identifier for when one exists.
            value = ingame_id.strip()
            await self.bot.db.update_guild(row["id"], ingame_link=value)
            await audit(self.bot, interaction.guild, interaction.user, "Guild API link changed", guild_display(row), value)
            await interaction.response.send_message(
                f"Saved `{value}` for **{row['name']}**. {row['game_name']} has no roster check yet, "
                "so it isn't used for now.",
                ephemeral=True,
            )
            return

        try:
            value = checker.parse_link(ingame_id, server, region)
        except ValueError as exc:
            raise BotError(str(exc))
        # Confirm the link against the game's own data before saving it.
        await interaction.response.defer(ephemeral=True, thinking=True)
        warnings = []
        try:
            value = await checker.resolve_link(value)
            roster = await get_roster(checker, value, max_age=0)
            where = f" on server {roster.server}" if roster.server is not None else ""
            count = len(roster.entries) if roster.complete else roster.member_count
            found = f"**{roster.label}**{where}" + (f", {count} members" if count is not None else "")
        except LinkMismatch as exc:
            raise BotError(f"Not linked. {str(exc)[0].upper()}{str(exc)[1:]}.")
        except CheckError as exc:
            found = checker.describe_link(value)
            warnings.append(f"I saved the link but couldn't confirm it right now: {exc}.")
        await self.bot.db.update_guild(row["id"], ingame_link=value)
        await audit(self.bot, interaction.guild, interaction.user, "Guild API link changed", guild_display(row), found)
        await interaction.followup.send(
            with_warnings(f"Linked **{row['name']}** to {found}.", warnings), ephemeral=True
        )

    @app_commands.command(name="panel", description="Post a guild's Join/Leave panel in a channel")
    @app_commands.describe(channel="Where members will see the Join button")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def panel(self, interaction: discord.Interaction, guild: str, channel: discord.TextChannel):
        await require_admin(self.bot, interaction)
        row = await require_guild(self.bot, interaction, guild)
        warnings = await post_panel(self.bot, interaction.guild, interaction.user, row, channel)
        await interaction.response.send_message(
            with_warnings(f"Posted the panel for **{row['name']}** in {channel.mention}.", warnings), ephemeral=True
        )

    @app_commands.command(name="welcome", description="Edit the welcome message posted when a player is approved")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def welcome(self, interaction: discord.Interaction, guild: str):
        row = await require_guild(self.bot, interaction, guild)
        await require_officer_plus(self.bot, interaction, row)
        await interaction.response.send_modal(WelcomeModal(self.bot, row))

    @app_commands.command(name="dailycheck", description="Turn a guild's daily roster check on or off")
    @app_commands.describe(enabled="True posts the daily report to the officer channel; False stops it")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def dailycheck(self, interaction: discord.Interaction, guild: str, enabled: bool):
        row = await require_guild(self.bot, interaction, guild)
        await require_officer_plus(self.bot, interaction, row)
        if bool(row["daily_check_enabled"]) == enabled:
            raise BotError(f"The daily roster check for **{row['name']}** is already {'on' if enabled else 'off'}.")
        await self.bot.db.update_guild(row["id"], daily_check_enabled=1 if enabled else 0)
        await audit(
            self.bot, interaction.guild, interaction.user,
            "Daily roster check turned on" if enabled else "Daily roster check turned off", guild_display(row),
        )
        if enabled:
            text = f"The daily roster check for **{row['name']}** is on."
            if row["officer_channel_id"] is None:
                text += " It has no officer channel yet, so nothing will be posted until one is set with `/guild channels`."
            else:
                text += f" Mismatches will be posted in <#{row['officer_channel_id']}>."
        else:
            text = (
                f"The daily roster check for **{row['name']}** is off. "
                "`/rostercheck` still works whenever you want to run it by hand."
            )
        await interaction.response.send_message(text, ephemeral=True)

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
        checker = get_checker(row["checker"])
        link_text = "not set"
        if row["ingame_link"]:
            link_text = checker.describe_link(row["ingame_link"]) if checker else f"`{row['ingame_link']}`"
        embed.add_field(name="In-game link", value=link_text)
        embed.add_field(name="Member role", value=_role(row["member_role_id"]))
        embed.add_field(name="Officer role", value=_role(row["officer_role_id"]))
        embed.add_field(name="Officer+ role", value=_role(row["officer_plus_role_id"]))
        embed.add_field(name="Initiate role (removed on approval)", value=_role(row["initiate_role_id"]))
        for champion in CHAMPIONS:
            embed.add_field(name=champion.title, value=_role(row[champion.column]))
        embed.add_field(name="Applications", value=_channel(row["applications_channel_id"]))
        embed.add_field(name="Welcome", value=_channel(row["welcome_channel_id"]))
        embed.add_field(name="Officer channel", value=_channel(row["officer_channel_id"]))
        embed.add_field(name="Daily roster check", value="on" if row["daily_check_enabled"] else "off")
        officer_lines = await describe_officers(self.bot, interaction.guild, row)
        embed.add_field(name="Officers", value="\n".join(officer_lines)[:1024] or "none yet", inline=False)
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
