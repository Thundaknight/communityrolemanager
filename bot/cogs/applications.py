"""The join flow: panels, the per-game form, application messages, approve, deny, leave,
and the 48-hour reminder.

Buttons are DynamicItems: the guild or application ID lives in the button's custom_id, so
panels and application messages keep working after the bot restarts.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from discord.ext import commands, tasks

from ..checkers import check_player, get_checker
from ..common import (
    BotError,
    audit,
    change_roles,
    guild_display,
    is_officer_or_admin,
    render_welcome,
    with_warnings,
)

log = logging.getLogger("rolebot")

REMINDER_HOURS = 48
CHECK_TIMEOUT = 60  # seconds allowed for a roster lookup when someone applies

STATUS_COLOUR = {
    "pending": discord.Colour.gold(),
    "approved": discord.Colour.green(),
    "denied": discord.Colour.red(),
    "withdrawn": discord.Colour.light_grey(),
}


# ---- small helpers ------------------------------------------------------------
async def reply_private(interaction: discord.Interaction, text: str) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except discord.HTTPException:
        pass


def shows_errors(func):
    """Button and form callbacks run outside the slash-command error handler,
    so they report their own problems privately to whoever clicked."""

    @functools.wraps(func)
    async def wrapper(self, interaction: discord.Interaction, *args, **kwargs):
        try:
            return await func(self, interaction, *args, **kwargs)
        except BotError as exc:
            await reply_private(interaction, str(exc))
        except Exception:
            log.exception("Interaction failed in %s", func.__qualname__)
            await reply_private(interaction, "Something went wrong. It has been logged.")

    return wrapper


def ingame_name_from(details: list[dict]) -> str:
    values = {d["key"]: d["value"] for d in details}
    name = values.get("name", "")
    if values.get("surname"):
        name = f"{name} {values['surname']}"
    return name


def _dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


async def notify_channel(guild: discord.Guild, channel_id: Optional[int], text: str) -> bool:
    """Post an informational line to a guild channel. Never raises."""
    if channel_id is None:
        return False
    channel = guild.get_channel(channel_id)
    if channel is None:
        return False
    try:
        await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        return True
    except discord.HTTPException as exc:
        log.warning("Could not post to channel %s: %s", channel_id, exc)
        return False


async def remove_membership(bot, guild: discord.Guild, guild_row, user_id: int, reason: str):
    """Delete a roster entry and take the guild's member role away.
    Returns (the removed row or None, warnings)."""
    row = await bot.db.get_member(guild_row["id"], user_id)
    if row is None:
        return None, []
    await bot.db.remove_member(guild_row["id"], user_id)
    member = guild.get_member(user_id)
    warnings = []
    if member is not None:
        warnings = await change_roles(member, remove=[guild_row["member_role_id"]], reason=reason)
    return row, warnings


def clean_field(field: dict, raw: str) -> str:
    """Tidy one form value and apply per-field rules. Shared by the Join form and /addplayer."""
    value = " ".join(raw.split())
    if field["key"] == "ally_code":
        value = re.sub(r"\D", "", value)
        if len(value) != 9:
            raise BotError("An ally code has 9 digits, like 123-456-789.")
    return value


async def enforce_one_guild_per_game(bot, guild: discord.Guild, guild_row, member: discord.Member, actor) -> list[str]:
    """Remove the member from any other guild of the same game and tell that guild's officers."""
    warnings: list[str] = []
    for old in await bot.db.memberships_in_game(guild_row["game_id"], member.id):
        if old["guild_id"] == guild_row["id"]:
            continue
        old_row = {"id": old["guild_id"], "member_role_id": old["member_role_id"]}
        _, w = await remove_membership(bot, guild, old_row, member.id, f"Moved to {guild_row['name']}")
        warnings.extend(w)
        await audit(bot, guild, actor, "Player moved", member.mention, f"{old['guild_name']} → {guild_display(guild_row)}")
        await notify_channel(
            guild,
            old["officer_channel_id"],
            f"{member.mention} ({discord.utils.escape_markdown(old['ingame_name'])}) joined "
            f"**{guild_row['name']}** and has been removed from **{old['guild_name']}**.",
        )
    return warnings


# ---- embeds and views -----------------------------------------------------------
def panel_embed(guild_row) -> discord.Embed:
    embed = discord.Embed(
        title=guild_row["name"],
        description=(
            f"**{guild_row['game_name']}**\n\n"
            "Click **Join** and enter your in-game details. An officer will review your application.\n"
            "Click **Leave** to leave the guild or withdraw a pending application."
        ),
        colour=discord.Colour.blurple(),
    )
    return embed


def panel_view(guild_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(JoinButton(guild_id))
    view.add_item(LeaveButton(guild_id))
    return view


def application_embed(app, guild_row, note: Optional[str] = None) -> discord.Embed:
    embed = discord.Embed(
        title=f"Application to {guild_row['name']}",
        description=f"<@{app['user_id']}> wants to join.",
        colour=STATUS_COLOUR.get(app["status"], discord.Colour.blurple()),
        timestamp=_dt(app["created_at"]),
    )
    for d in json.loads(app["details"]):
        embed.add_field(name=d["label"], value=discord.utils.escape_markdown(d["value"]) or "-", inline=True)
    status = app["status"]
    if status == "pending":
        text = "Pending"
    elif status == "approved":
        text = f"Approved by <@{app['decided_by']}> {discord.utils.format_dt(_dt(app['decided_at']), 'f')}"
    elif status == "denied":
        text = f"Denied by <@{app['decided_by']}> {discord.utils.format_dt(_dt(app['decided_at']), 'f')}"
    else:
        text = app["reason"] or "Withdrawn by the applicant"
    embed.add_field(name="Status", value=text, inline=False)
    if app["api_result"]:
        embed.add_field(name="Roster check", value=json.loads(app["api_result"])["text"][:1024], inline=False)
    if status == "denied" and app["reason"]:
        embed.add_field(name="Reason (officers only)", value=app["reason"][:1024], inline=False)
    if note:
        embed.add_field(name="Note", value=note, inline=False)
    embed.set_footer(text=f"Application #{app['id']}")
    return embed


def application_view(app_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(ApproveButton(app_id))
    view.add_item(DenyButton(app_id))
    return view


async def delete_application_message(bot, guild: discord.Guild, app) -> None:
    """Remove a finished application's message (and its reminder, if one was posted) so the
    channel doesn't fill up. The decision itself stays in the audit log and the database."""
    app = await bot.db.get_application(app["id"]) or app
    if app["channel_id"] is None:
        return
    channel = guild.get_channel(app["channel_id"])
    if channel is None:
        return
    for message_id in (app["message_id"], app["reminder_message_id"]):
        if message_id is None:
            continue
        try:
            await channel.get_partial_message(message_id).delete()
        except discord.NotFound:
            pass  # someone already deleted it by hand
        except discord.HTTPException as exc:
            log.warning("Could not delete application message %s: %s", message_id, exc)


# ---- joining --------------------------------------------------------------------
async def check_can_apply(bot, guild_row, user_id: int) -> None:
    name = guild_row["name"]
    if guild_row["applications_channel_id"] is None:
        raise BotError(f"**{name}** isn't accepting applications yet. Ask an admin to finish setting it up.")
    if await bot.db.get_member(guild_row["id"], user_id) is not None:
        raise BotError(f"You're already in **{name}**.")
    if await bot.db.get_pending_application(guild_row["id"], user_id) is not None:
        raise BotError(f"You already have an application to **{name}** waiting for an officer.")


class JoinModal(discord.ui.Modal):
    def __init__(self, bot, guild_row, fields: list[dict]):
        super().__init__(title=f"Join {guild_row['name']}"[:45])
        self.bot = bot
        self.guild_id = guild_row["id"]
        self.inputs: list[tuple[dict, discord.ui.TextInput]] = []
        for field in fields[:5]:  # Discord allows at most five inputs on a form
            item = discord.ui.TextInput(
                label=field["label"][:45],
                required=field.get("required", True),
                max_length=64,
            )
            self.add_item(item)
            self.inputs.append((field, item))

    @shows_errors
    async def on_submit(self, interaction: discord.Interaction) -> None:
        bot = self.bot
        guild_row = await bot.db.get_guild_by_id(self.guild_id)
        if guild_row is None:
            raise BotError("This guild no longer exists.")
        await check_can_apply(bot, guild_row, interaction.user.id)

        details = []
        for field, item in self.inputs:
            try:
                value = clean_field(field, item.value)
            except BotError as exc:
                raise BotError(f"{exc} Click Join to try again.")
            if not value and field.get("required", True):
                raise BotError(f"{field['label']} can't be empty. Click Join to try again.")
            details.append({"key": field["key"], "label": field["label"], "value": value})

        channel = interaction.guild.get_channel(guild_row["applications_channel_id"])
        if channel is None:
            raise BotError("The applications channel for this guild is missing. Please tell an admin.")

        others = [
            m["guild_name"]
            for m in await bot.db.memberships_in_game(guild_row["game_id"], interaction.user.id)
        ]
        note = None
        if others:
            note = f"Currently in **{', '.join(others)}** ({guild_row['game_name']}). Approving moves them here."

        # Look the player up in the game's own roster when this guild is linked to one.
        # The result is only shown to officers; it never approves anyone.
        api_result = None
        checker = get_checker(guild_row["checker"])
        if checker is not None and guild_row["ingame_link"]:
            # The lookup can take longer than Discord's 3-second reply window.
            await interaction.response.defer(ephemeral=True, thinking=True)
            extra = {d["key"]: d["value"] for d in details if d["key"] != "name"}
            try:
                api_result = await asyncio.wait_for(
                    check_player(checker, guild_row["ingame_link"], ingame_name_from(details), extra),
                    timeout=CHECK_TIMEOUT,
                )
            except asyncio.TimeoutError:
                api_result = {"status": "error", "text": "Check failed: the lookup took too long."}

        app_id = await bot.db.create_application(
            interaction.guild_id, guild_row["id"], interaction.user.id, details, api_result
        )
        app = await bot.db.get_application(app_id)
        try:
            message = await channel.send(
                embed=application_embed(app, guild_row, note),
                view=application_view(app_id),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as exc:
            await bot.db.delete_application(app_id)
            log.warning("Could not post application in %s: %s", channel.id, exc)
            raise BotError("I couldn't post your application to the officers. Please tell an admin.")
        await bot.db.set_application_message(app_id, channel.id, message.id)
        await audit(
            bot,
            interaction.guild,
            interaction.user,
            "Application submitted",
            guild_display(guild_row),
            ingame_name_from(details),
        )
        await reply_private(
            interaction, f"Your application to **{guild_row['name']}** was sent. An officer will review it."
        )


class JoinButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rb:join:(?P<gid>\d+)"):
    def __init__(self, guild_id: int):
        super().__init__(
            discord.ui.Button(label="Join", style=discord.ButtonStyle.success, custom_id=f"rb:join:{guild_id}")
        )
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["gid"]))

    @shows_errors
    async def callback(self, interaction: discord.Interaction) -> None:
        bot = interaction.client
        guild_row = await bot.db.get_guild_by_id(self.guild_id)
        if guild_row is None:
            raise BotError("This guild no longer exists.")
        await check_can_apply(bot, guild_row, interaction.user.id)
        game = await bot.db.get_game_by_id(guild_row["game_id"])
        await interaction.response.send_modal(JoinModal(bot, guild_row, json.loads(game["join_fields"])))


# ---- leaving --------------------------------------------------------------------
class ConfirmLeave(discord.ui.View):
    """Shown privately to the member, so no ownership check is needed."""

    def __init__(self, bot, guild_id: int, kind: str):
        super().__init__(timeout=60)
        self.bot = bot
        self.guild_id = guild_id
        self.kind = kind  # "leave" or "withdraw"
        self.confirm.label = "Leave guild" if kind == "leave" else "Withdraw application"

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    @shows_errors
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        bot = self.bot
        guild_row = await bot.db.get_guild_by_id(self.guild_id)
        if guild_row is None:
            raise BotError("This guild no longer exists.")
        user = interaction.user
        if self.kind == "leave":
            row, warnings = await remove_membership(
                bot, interaction.guild, guild_row, user.id, f"Left {guild_row['name']} with the Leave button"
            )
            if row is None:
                raise BotError(f"You're not in **{guild_row['name']}**.")
            await audit(bot, interaction.guild, user, "Player left", guild_display(guild_row), row["ingame_name"])
            await notify_channel(
                interaction.guild,
                guild_row["officer_channel_id"],
                f"{user.mention} ({discord.utils.escape_markdown(row['ingame_name'])}) left "
                f"**{guild_row['name']}** using the Leave button.",
            )
            text = f"You have left **{guild_row['name']}**."
            if warnings:
                text += " I couldn't remove your role, so an officer will need to."
                log.warning("Role removal problems for %s: %s", user.id, warnings)
        else:
            app = await bot.db.get_pending_application(guild_row["id"], user.id)
            if app is None or not await bot.db.decide_application(app["id"], "withdrawn", None):
                raise BotError("That application has already been handled.")
            await delete_application_message(bot, interaction.guild, app)
            await audit(bot, interaction.guild, user, "Application withdrawn", guild_display(guild_row))
            text = f"Your application to **{guild_row['name']}** was withdrawn."
        await interaction.response.edit_message(content=text, view=None)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Cancelled. Nothing changed.", view=None)
        self.stop()


class LeaveButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rb:leave:(?P<gid>\d+)"):
    def __init__(self, guild_id: int):
        super().__init__(
            discord.ui.Button(label="Leave", style=discord.ButtonStyle.secondary, custom_id=f"rb:leave:{guild_id}")
        )
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["gid"]))

    @shows_errors
    async def callback(self, interaction: discord.Interaction) -> None:
        bot = interaction.client
        guild_row = await bot.db.get_guild_by_id(self.guild_id)
        if guild_row is None:
            raise BotError("This guild no longer exists.")
        name = guild_row["name"]
        if await bot.db.get_member(guild_row["id"], interaction.user.id) is not None:
            await interaction.response.send_message(
                f"Leave **{name}**? Your {name} role will be removed.",
                view=ConfirmLeave(bot, guild_row["id"], "leave"),
                ephemeral=True,
            )
        elif await bot.db.get_pending_application(guild_row["id"], interaction.user.id) is not None:
            await interaction.response.send_message(
                f"Withdraw your pending application to **{name}**?",
                view=ConfirmLeave(bot, guild_row["id"], "withdraw"),
                ephemeral=True,
            )
        else:
            raise BotError(f"You're not in **{name}** and have no pending application.")


async def welcome_level(guild_row, app, ingame: str, extra: dict) -> Optional[int]:
    """The player's level for the {level} welcome placeholder, or None if it isn't known.
    Looked up only when the guild's message uses it; falls back to the level seen at application time."""
    if "{level}" not in (guild_row["welcome_message"] or ""):
        return None
    stored = json.loads(app["api_result"]).get("level") if app is not None and app["api_result"] else None
    checker = get_checker(guild_row["checker"])
    if checker is None or not guild_row["ingame_link"]:
        return stored
    try:
        fresh = await asyncio.wait_for(check_player(checker, guild_row["ingame_link"], ingame, extra), timeout=15)
    except asyncio.TimeoutError:
        return stored
    return fresh.get("level") if fresh.get("level") is not None else stored


async def post_welcome(guild, guild_row, member, ingame: str, extra: dict, app=None) -> Optional[str]:
    """Post the guild's welcome message in its welcome channel. Returns a warning if it couldn't be posted."""
    channel = guild.get_channel(guild_row["welcome_channel_id"]) if guild_row["welcome_channel_id"] else None
    if channel is None:
        return "No welcome channel is set for this guild, so no welcome message was posted."
    try:
        await channel.send(
            render_welcome(
                guild_row["welcome_message"],
                member=member.mention,
                ingame_name=discord.utils.escape_markdown(ingame),
                guild=guild_row["name"],
                game=guild_row["game_name"],
                level=await welcome_level(guild_row, app, ingame, extra),
            ),
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[member]),
        )
    except discord.HTTPException as exc:
        return f"I couldn't post the welcome message in {channel.mention}: {exc}"
    return None


# ---- deciding -------------------------------------------------------------------
async def load_for_decision(interaction: discord.Interaction, app_id: int):
    """Fetch the application and its guild, and check the clicker may decide it."""
    bot = interaction.client
    app = await bot.db.get_application(app_id)
    if app is None:
        raise BotError("This application no longer exists.")
    guild_row = await bot.db.get_guild_by_id(app["guild_id"])
    if guild_row is None:
        raise BotError("This guild no longer exists.")
    if not await is_officer_or_admin(bot, interaction.user, guild_row["id"]):
        raise BotError(f"Only officers of **{guild_row['name']}** and admins can decide applications.")
    return app, guild_row


async def show_already_decided(interaction: discord.Interaction, app_id: int, guild_row) -> None:
    """Someone clicked a button on an application that was already dealt with: say so and tidy up."""
    app = await interaction.client.db.get_application(app_id)
    await reply_private(interaction, f"This application was already {app['status']}.")
    await delete_application_message(interaction.client, interaction.guild, app)


class ApproveButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rb:approve:(?P<aid>\d+)"):
    def __init__(self, app_id: int):
        super().__init__(
            discord.ui.Button(label="Approve", style=discord.ButtonStyle.success, custom_id=f"rb:approve:{app_id}")
        )
        self.app_id = app_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["aid"]))

    @shows_errors
    async def callback(self, interaction: discord.Interaction) -> None:
        bot = interaction.client
        guild = interaction.guild
        app, guild_row = await load_for_decision(interaction, self.app_id)
        if app["status"] != "pending":
            await show_already_decided(interaction, self.app_id, guild_row)
            return

        member = guild.get_member(app["user_id"])
        if member is None:
            await bot.db.decide_application(self.app_id, "withdrawn", None, "Closed: the applicant left the server")
            await reply_private(interaction, "That member has left the server, so the application was closed.")
            await delete_application_message(bot, guild, app)
            return

        # Claim the application first so two officers clicking together can't both approve.
        if not await bot.db.decide_application(self.app_id, "approved", interaction.user.id):
            await show_already_decided(interaction, self.app_id, guild_row)
            return
        app = await bot.db.get_application(self.app_id)
        # Roles and the welcome message can take longer than Discord's 3-second reply window.
        await interaction.response.defer(ephemeral=True, thinking=True)

        details = json.loads(app["details"])
        ingame = ingame_name_from(details)
        warnings: list[str] = []

        # One guild per game: leaving the old guild is part of approval.
        warnings.extend(await enforce_one_guild_per_game(bot, guild, guild_row, member, interaction.user))

        extra = {d["key"]: d["value"] for d in details if d["key"] != "name"}
        await bot.db.add_member(guild.id, guild_row["id"], member.id, ingame, extra, "application", interaction.user.id)
        # The onboarding "initiate" role has done its job once the player is in.
        warnings.extend(
            await change_roles(
                member,
                add=[guild_row["member_role_id"]],
                remove=[guild_row["initiate_role_id"]],
                reason=f"Approved into {guild_row['name']} by {interaction.user}",
            )
        )

        warning = await post_welcome(guild, guild_row, member, ingame, extra, app)
        if warning:
            warnings.append(warning)

        await audit(bot, guild, interaction.user, "Application approved", member.mention, f"{guild_display(guild_row)}: {ingame}")
        await delete_application_message(bot, guild, app)
        await interaction.followup.send(
            with_warnings(f"Approved {member.mention} into **{guild_row['name']}**.", warnings),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class DenyModal(discord.ui.Modal, title="Deny application"):
    reason = discord.ui.TextInput(
        label="Reason (optional, officers only)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=500,
        placeholder="Not shown or sent to the player.",
    )

    def __init__(self, app_id: int):
        super().__init__()
        self.app_id = app_id

    @shows_errors
    async def on_submit(self, interaction: discord.Interaction) -> None:
        bot = interaction.client
        app, guild_row = await load_for_decision(interaction, self.app_id)
        reason = self.reason.value.strip() or None
        if not await bot.db.decide_application(self.app_id, "denied", interaction.user.id, reason):
            await show_already_decided(interaction, self.app_id, guild_row)
            return
        app = await bot.db.get_application(self.app_id)
        await interaction.response.send_message(
            "Denied. The player was not notified and can apply again.", ephemeral=True
        )
        await delete_application_message(bot, interaction.guild, app)
        await audit(
            bot,
            interaction.guild,
            interaction.user,
            "Application denied",
            f"<@{app['user_id']}>",
            f"{guild_display(guild_row)}" + (f"\nReason: {reason}" if reason else ""),
        )


class DenyButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rb:deny:(?P<aid>\d+)"):
    def __init__(self, app_id: int):
        super().__init__(
            discord.ui.Button(label="Deny", style=discord.ButtonStyle.danger, custom_id=f"rb:deny:{app_id}")
        )
        self.app_id = app_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["aid"]))

    @shows_errors
    async def callback(self, interaction: discord.Interaction) -> None:
        app, guild_row = await load_for_decision(interaction, self.app_id)
        if app["status"] != "pending":
            await show_already_decided(interaction, self.app_id, guild_row)
            return
        await interaction.response.send_modal(DenyModal(self.app_id))


# ---- reminders ------------------------------------------------------------------
class Applications(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self) -> None:
        self.reminders.start()

    async def cog_unload(self) -> None:
        self.reminders.cancel()

    @tasks.loop(minutes=15)
    async def reminders(self) -> None:
        try:
            await self.send_due_reminders()
        except Exception:
            log.exception("Reminder check failed")

    @reminders.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def send_due_reminders(self) -> int:
        """Remind officers once about applications older than 48 hours.
        Anything that came due while the bot was offline is picked up on the next run."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=REMINDER_HOURS)).isoformat(timespec="seconds")
        sent = 0
        for app in await self.bot.db.applications_needing_reminder(cutoff):
            # Mark first: a broken channel must not cause a reminder every 15 minutes.
            await self.bot.db.mark_reminder_sent(app["id"])
            guild = self.bot.get_guild(app["server_id"])
            guild_row = await self.bot.db.get_guild_by_id(app["guild_id"])
            if guild is None or guild_row is None or app["channel_id"] is None:
                continue
            channel = guild.get_channel(app["channel_id"])
            if channel is None:
                continue
            text = (
                f"<@&{guild_row['officer_role_id']}> Reminder: <@{app['user_id']}>'s application to "
                f"**{guild_row['name']}** has been waiting since "
                f"{discord.utils.format_dt(_dt(app['created_at']), 'R')}."
            )
            mentions = discord.AllowedMentions(everyone=False, users=False, roles=True)
            try:
                try:
                    reminder = await channel.get_partial_message(app["message_id"]).reply(text, allowed_mentions=mentions)
                except discord.HTTPException:
                    reminder = await channel.send(text, allowed_mentions=mentions)
                if isinstance(getattr(reminder, "id", None), int):
                    # Remembered so it is deleted along with the application once decided.
                    await self.bot.db.set_reminder_message(app["id"], reminder.id)
                sent += 1
            except discord.HTTPException as exc:
                log.warning("Could not send reminder for application %s: %s", app["id"], exc)
        return sent


async def setup(bot):
    await bot.add_cog(Applications(bot))
    bot.add_dynamic_items(JoinButton, LeaveButton, ApproveButton, DenyButton)
