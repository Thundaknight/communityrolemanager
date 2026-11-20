"""Manual roster tools: /addplayer, /removeplayer, /editplayer, /roster, /whois, /mynames,
and cleanup when someone leaves the server."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from ..checkers import check_player, get_checker
from ..tenure import guild_tenure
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
    post_welcome,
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


async def my_guild_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """Guilds whose member role the caller holds and where they aren't registered yet."""
    held = {r.id for r in getattr(interaction.user, "roles", [])}
    db = interaction.client.db
    cur = current.lower()
    choices = []
    for r in await db.list_guilds(interaction.guild_id):
        display = guild_display(r)
        if r["member_role_id"] in held and cur in display.lower() and await db.get_member(r["id"], interaction.user.id) is None:
            choices.append(app_commands.Choice(name=display[:100], value=display if len(display) <= 100 else r["name"]))
    return choices[:25]


def alt_suffix(alts, guild_id: int) -> str:
    names = [discord.utils.escape_markdown(a["ingame_name"]) for a in alts if a["guild_id"] == guild_id]
    return f" · alts: {', '.join(names)}" if names else ""


class RosterView(discord.ui.View):
    """Previous/Next paging over a snapshot of the roster. The roster is posted publicly, but only the
    person who ran the command can turn its pages."""

    def __init__(
        self, title: str, lines: list[str], owner_id: Optional[int] = None, *,
        page_size: int = PAGE_SIZE, noun: str = "player", empty: str = "No players registered yet.",
    ):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.title = title
        self.lines = lines
        self.page_size, self.noun, self.empty = page_size, noun, empty
        self.page = 0
        self.pages = max(1, -(-len(lines) // page_size))
        self._sync()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.owner_id is not None and interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the person who ran this command can change its pages.", ephemeral=True)
            return False
        return True

    def _sync(self) -> None:
        self.previous.disabled = self.page == 0
        self.next.disabled = self.page >= self.pages - 1

    def embed(self) -> discord.Embed:
        chunk = self.lines[self.page * self.page_size : (self.page + 1) * self.page_size]
        embed = discord.Embed(
            title=self.title,
            description="\n".join(chunk) or self.empty,
            colour=discord.Colour.blurple(),
        )
        embed.set_footer(text=f"{len(self.lines)} {self.noun}(s) · page {self.page + 1} of {self.pages}")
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
        playername="Their in-game name",
        guild="The guild or alliance",
        member="Their Discord account",
        extra=EXTRA_HELP,
        send_welcome="Post the guild's welcome message? (default: no)",
    )
    @app_commands.choices(
        send_welcome=[app_commands.Choice(name="Yes", value="yes"), app_commands.Choice(name="No", value="no")]
    )
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def addplayer(
        self,
        interaction: discord.Interaction,
        playername: app_commands.Range[str, 1, 64],
        guild: str,
        member: discord.Member,
        extra: Optional[app_commands.Range[str, 1, 64]] = None,
        send_welcome: Optional[str] = "no",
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
        welcomed = send_welcome == "yes"
        if welcomed:
            warning = await post_welcome(interaction.guild, row, member, name, extras)
            if warning:
                warnings.append(warning)
        await audit(bot, interaction.guild, interaction.user, "Player added", member.mention, f"{guild_display(row)}: {name}")
        await interaction.followup.send(
            with_warnings(
                f"Added {member.mention} to **{row['name']}** as **{discord.utils.escape_markdown(name)}**."
                + (" Welcome message posted." if welcomed and not any("welcome" in w for w in warnings) else ""),
                warnings,
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ---- /rewelcome -------------------------------------------------------
    @app_commands.guild_only()
    @app_commands.command(name="rewelcome", description="Send a registered player's welcome message again")
    @app_commands.describe(guild="The guild or alliance", member="The player to welcome")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def rewelcome(self, interaction: discord.Interaction, guild: str, member: discord.Member):
        bot = self.bot
        row = await require_guild(bot, interaction, guild)
        await require_officer(bot, interaction, row)
        entry = await bot.db.get_member(row["id"], member.id)
        if entry is None:
            raise BotError(
                f"{member.mention} isn't registered in **{row['name']}**, so there's no in-game name to welcome. "
                "Register them with `/addplayer` first."
            )
        await interaction.response.defer(ephemeral=True, thinking=True)
        warning = await post_welcome(
            interaction.guild, row, member, entry["ingame_name"], json.loads(entry["extra"] or "{}")
        )
        if warning:
            raise BotError(warning)
        await audit(bot, interaction.guild, interaction.user, "Welcome re-sent", member.mention, guild_display(row))
        await interaction.followup.send(
            f"Sent {member.mention}'s welcome message for **{row['name']}** in <#{row['welcome_channel_id']}>.",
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
        alt_count = len(await bot.db.alts_of_member(row["id"], member.id))
        removed, warnings = await remove_membership(
            bot, interaction.guild, row, member.id, f"Removed from {row['name']} by {interaction.user}"
        )
        if removed is None:
            # Not on the roster. They may still hold the guild's role (given by hand), so take it away.
            person = interaction.guild.get_member(member.id)
            role_id = row["member_role_id"]
            if person is None or not any(r.id == role_id for r in person.roles):
                raise BotError(
                    f"{member.mention} is not registered in **{row['name']}** and doesn't hold its member role."
                )
            warnings = await change_roles(
                person, remove=[role_id], reason=f"Removed from {row['name']} by {interaction.user}"
            )
            await audit(
                bot, interaction.guild, interaction.user, "Player removed", member.mention,
                f"{guild_display(row)}: role only (not registered)",
            )
            await interaction.response.send_message(
                with_warnings(
                    f"{member.mention} wasn't registered in **{row['name']}**, so I only took the member role away.",
                    warnings,
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await audit(
            bot, interaction.guild, interaction.user, "Player removed", member.mention,
            f"{guild_display(row)}: {removed['ingame_name']}",
        )
        await interaction.response.send_message(
            with_warnings(
                f"Removed {member.mention} (**{discord.utils.escape_markdown(removed['ingame_name'])}**) "
                f"from **{row['name']}**." + (f" Their {alt_count} alt(s) were removed too." if alt_count else ""),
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
        alts_by_user: dict[int, list[str]] = {}
        for a in await bot.db.list_alts(row["id"]):
            alts_by_user.setdefault(a["user_id"], []).append(discord.utils.escape_markdown(a["ingame_name"]))
        for m in await bot.db.list_members(row["id"]):
            person = interaction.guild.get_member(m["user_id"])
            who = (
                f"<@{m['user_id']}> ({discord.utils.escape_markdown(person.display_name)})"
                if person is not None
                else f"<@{m['user_id']}> (not in server)"
            )
            added = discord.utils.format_dt(_dt(m["added_at"]), "d")
            line = f"**{discord.utils.escape_markdown(m['ingame_name'])}**{describe_extra(m['extra'])} · {who} · {added}"
            if m["user_id"] in alts_by_user:
                line += f" · alts: {', '.join(alts_by_user[m['user_id']])}"
            lines.append(line)
        # Everyone holding the member role who isn't registered yet shows as unlinked.
        registered = {m["user_id"] for m in await bot.db.list_members(row["id"])}
        role = interaction.guild.get_role(row["member_role_id"]) if row["member_role_id"] else None
        unlinked = sorted(
            (p for p in (role.members if role else []) if not p.bot and p.id not in registered),
            key=lambda p: p.display_name.lower(),
        )
        for p in unlinked:
            lines.append(f"**Unlinked** · <@{p.id}> ({discord.utils.escape_markdown(p.display_name)})")
        view = RosterView(f"{row['name']} roster", lines, owner_id=interaction.user.id)
        await interaction.response.send_message(
            embed=view.embed(), view=view if view.pages > 1 else discord.utils.MISSING,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ---- /whois -----------------------------------------------------------
    @app_commands.guild_only()
    @app_commands.command(name="whois", description="Look up a member, or search by in-game name (mains and alts)")
    @app_commands.describe(
        member="The Discord member to look up",
        ingame_name="Or part of an in-game name to search for",
    )
    async def whois(
        self,
        interaction: discord.Interaction,
        member: Optional[discord.User] = None,
        ingame_name: Optional[app_commands.Range[str, 1, 64]] = None,
    ):
        bot = self.bot
        if (member is None) == (ingame_name is None):
            raise BotError("Give either a `member` or an `ingame_name` to search for (not both).")
        user = interaction.user
        if await is_admin(bot, user):
            visible = None  # admins see every guild
        else:
            visible = set()
            held = {r.id for r in getattr(user, "roles", [])}
            for g in await bot.db.list_guilds(interaction.guild_id):
                if (
                    await officer_level(bot, user, g) is not None
                    or g["member_role_id"] in held
                    or await bot.db.get_member(g["id"], user.id) is not None
                ):
                    visible.add(g["id"])
            if not visible:
                raise BotError("You can only look people up in guilds you belong to. Try `/mynames` for your own registrations.")
        if member is not None:
            mains = await bot.db.memberships_of_user(interaction.guild_id, member.id)
            alts = await bot.db.alts_of_user(interaction.guild_id, member.id)
            empty = f"{member.mention} has no registrations in the guilds you can see."
            head = f"Registrations for {member.mention}:"
        else:
            mains = await bot.db.search_members(interaction.guild_id, ingame_name)
            alts = await bot.db.search_alts(interaction.guild_id, ingame_name)
            shown_name = discord.utils.escape_markdown(ingame_name)
            empty = f"No registered player matches **{shown_name}** in the guilds you can see."
            head = f"Players matching **{shown_name}**:"
        entries = [(e, False) for e in mains] + [(a, True) for a in alts]
        if visible is not None:
            entries = [(e, alt) for e, alt in entries if e["guild_id"] in visible]
        entries.sort(key=lambda t: (t[0]["game_name"].lower(), t[0]["guild_name"].lower(), t[1], t[0]["ingame_name"].lower()))
        async def render(e, is_alt: bool, show_who: bool) -> str:
            who = f"<@{e['user_id']}> · " if show_who else ""
            tag = " **(alt)**" if is_alt else ""
            length = await guild_tenure(bot.db, e["guild_id"], e["ingame_name"])
            time_in_guild = f" · in the guild {length}" if length else ""
            return (
                f"- {who}**{e['guild_name']}** ({e['game_name']}): "
                f"{discord.utils.escape_markdown(e['ingame_name'])}{describe_extra(e['extra'])}{tag}{time_in_guild}"
            )

        if not entries:
            text = empty
        else:
            shown = entries[:25]
            lines = [await render(e, is_alt, member is None) for e, is_alt in shown]
            more = f"\n…and {len(entries) - len(shown)} more. Narrow the search." if len(entries) > len(shown) else ""
            text = head + "\n" + "\n".join(lines) + more
            if member is None:
                # Searching by in-game name: also list that player's other characters in the same game.
                seen = {(is_alt, e["guild_id"], e["ingame_name"].casefold()) for e, is_alt in shown}
                for user_id, game in sorted({(e["user_id"], e["game_name"]) for e, _ in shown}):
                    rows = [(m, False) for m in await bot.db.memberships_of_user(interaction.guild_id, user_id)]
                    rows += [(a, True) for a in await bot.db.alts_of_user(interaction.guild_id, user_id)]
                    others = [
                        (e, is_alt) for e, is_alt in rows
                        if e["game_name"] == game
                        and (is_alt, e["guild_id"], e["ingame_name"].casefold()) not in seen
                        and (visible is None or e["guild_id"] in visible)
                    ]
                    others.sort(key=lambda t: (t[1], t[0]["ingame_name"].lower()))
                    if others:
                        text += f"\n**Other {game} characters of <@{user_id}>:**\n"
                        text += "\n".join([await render(e, is_alt, False) for e, is_alt in others[:25]])
        await interaction.response.send_message(text[:1990], allowed_mentions=discord.AllowedMentions.none())

    # ---- /linkname -------------------------------------------------------
    @app_commands.guild_only()
    @app_commands.command(name="linkname", description="Already have a guild's role? Register your in-game name for it")
    @app_commands.describe(
        guild="A guild whose role you already have", playername="Your in-game name", extra=EXTRA_HELP
    )
    @app_commands.autocomplete(guild=my_guild_autocomplete)
    async def linkname(
        self,
        interaction: discord.Interaction,
        guild: str,
        playername: app_commands.Range[str, 1, 64],
        extra: Optional[app_commands.Range[str, 1, 64]] = None,
    ):
        """For members who were given a guild's role before the bot existed: they record their
        own in-game name, with no application, because holding the role already shows they're in."""
        bot, user = self.bot, interaction.user
        row = await require_guild(bot, interaction, guild)
        if not any(r.id == row["member_role_id"] for r in user.roles):
            raise BotError(
                f"You don't have the **{row['name']}** role, so there's nothing to link. "
                "To join, use the Join button on its panel."
            )
        existing = await bot.db.get_member(row["id"], user.id)
        if existing is not None:
            raise BotError(
                f"You're already registered in **{row['name']}** as "
                f"**{discord.utils.escape_markdown(existing['ingame_name'])}**. "
                "If that's wrong, ask one of its officers to correct it."
            )
        elsewhere = [m for m in await bot.db.memberships_in_game(row["game_id"], user.id) if m["guild_id"] != row["id"]]
        if elsewhere:
            raise BotError(
                f"You're registered in **{elsewhere[0]['guild_name']}**, and you can be in only one "
                f"{row['game_name']} guild. Ask an officer to sort out which one is right."
            )
        game = await bot.db.get_game_by_id(row["game_id"])
        fields = json.loads(game["join_fields"])
        if len(fields) > 1 and not (extra and extra.strip()):
            raise BotError(f"{row['game_name']} also needs your {fields[1]['label'].lower()}. Put it in `extra`.")
        name, extras = await build_identity(bot, row, playername, extra)

        await interaction.response.defer(ephemeral=True, thinking=True)
        result = None
        checker = get_checker(row["checker"])
        if checker is not None and row["ingame_link"]:
            try:
                result = await asyncio.wait_for(check_player(checker, row["ingame_link"], name, extras), timeout=60)
            except asyncio.TimeoutError:
                result = {"status": "error", "text": "Check failed: the lookup took too long."}

        await bot.db.add_member(interaction.guild_id, row["id"], user.id, name, extras, "self", user.id)
        warnings = await change_roles(
            user, remove=[row["initiate_role_id"]], reason=f"Linked their in-game name for {row['name']}"
        )
        # An application they had waiting for this guild no longer needs a decision.
        pending = await bot.db.get_pending_application(row["id"], user.id)
        if pending is not None and await bot.db.decide_application(
            pending["id"], "withdrawn", None, "Closed: the member linked their name with /linkname"
        ):
            await delete_application_message(bot, interaction.guild, pending)
        await audit(
            bot, interaction.guild, user, "Player linked own name", user.mention,
            f"{guild_display(row)}: {name}" + (f"\n{result['text']}" if result else ""),
        )
        if result is not None and result["status"] == "not_found":
            # Officers hear about it straight away rather than at the next daily check.
            await notify_channel(
                interaction.guild,
                row["officer_channel_id"],
                f"{user.mention} linked the in-game name **{discord.utils.escape_markdown(name)}** to "
                f"**{row['name']}** with `/linkname`, but the roster check didn't find it. {result['text']}",
            )
        text = f"You're now registered in **{row['name']}** as **{discord.utils.escape_markdown(name)}**."
        if result is not None:
            text += f"\nRoster check: {result['text']}"
            if result["status"] == "not_found":
                text += "\nIf you mistyped it, ask an officer to correct it."
        await interaction.followup.send(with_warnings(text, warnings), ephemeral=True)

    # ---- /mynames ---------------------------------------------------------
    @app_commands.guild_only()
    @app_commands.command(name="mynames", description="Show your own guild registrations and pending applications")
    async def mynames(self, interaction: discord.Interaction):
        bot = self.bot
        entries = await bot.db.memberships_of_user(interaction.guild_id, interaction.user.id)
        pending = await bot.db.pending_applications_of_user(interaction.guild_id, interaction.user.id)
        alts = await bot.db.alts_of_user(interaction.guild_id, interaction.user.id)
        lines = [
            f"- **{e['guild_name']}** ({e['game_name']}): "
            f"{discord.utils.escape_markdown(e['ingame_name'])}{describe_extra(e['extra'])}"
            + alt_suffix(alts, e["guild_id"])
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
