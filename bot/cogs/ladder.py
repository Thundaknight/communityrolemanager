"""/ladder, /progress and /rank: the WoW: Forever rank ladder.

Every Saturday after 12:00 Pacific an officer runs `/ladder update` with the GuildOS Roster export. The bot
reads the live Battle.net roster (levels, and professions for the higher ranks), works out who moves up one
rank and who drops back (inactive 30+ days), and shows a private preview. Nothing changes until **Apply** is pressed; then the
ranks are saved, Discord roles follow, one promotion post goes to the welcome channel (where the level-60
posts go) and a summary with an in-game to-do list goes to the officer channel. Demotions are silent.

Ranks are per character and the bot's database is the official list. A registered player holds the Discord
role of their highest-ranked character; rank 1 (Frostling) is the guild's member role and is never touched.
"""
from __future__ import annotations

import asyncio
import datetime
import io
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from ..checkers import CheckError, Roster, RosterEntry, get_checker, get_roster, normalize_name
from ..common import (
    BotError, audit, change_roles, guild_autocomplete, guild_display, hierarchy_warnings, is_admin, officer_level,
    require_admin, require_guild, require_officer_plus, with_warnings,
)
from ..db import OFFICER_PLUS
from ..events import event_zone
from ..guildos import MAX_BYTES, GuildOSRow, ImportError_, parse_roster
from ..ladder import (
    APPOINTED, DEMOTE, FROSTLING, HEADMASTER, PROMOTE, RANK_NAMES, RANK_SUMMARY, RESET, SNOWCALLER, TOP_EARNED,
    Change, Facts, Status, days_since, decide, in_week, marked_last_seen, promotion_skip, rank_name, status, tenure_start,
    PROMOTION_HOUR, SATURDAY, parse_time, week_start,
)
from ..level60 import LEVEL_CAP, entry_key
from ..tenure import ensure_baseline
from .player import wow_guilds_of
from .rostercheck import registered_owners

log = logging.getLogger("rolebot")

FETCH_CONCURRENCY = 5
PREVIEW_MINUTES = 15
EMBED_CHARS = 3900          # under Discord's 4096 per embed description
MESSAGE_EMBED_CHARS = 5800  # under Discord's 6000 per message
CONTENT_CHARS = 1900        # under Discord's 2000 per message
ICE = discord.Colour.from_rgb(120, 190, 230)
MARK = {True: "✅", False: "☐", None: "❔"}
RANK_CHOICES = [app_commands.Choice(name=f"{n}. {name}", value=n) for n, name in RANK_NAMES.items()]
ROLE_RANK_CHOICES = [c for c in RANK_CHOICES if c.value != FROSTLING]
YES_NO = [app_commands.Choice(name="Yes", value="yes"), app_commands.Choice(name="No", value="no")]
REASONS = {"promote": "Saturday promotion", "demote": "inactive 30+ days", "reset": "rejoined the guild", "set": "set by an officer"}


def next_promotion_time(now: datetime.datetime) -> datetime.datetime:
    """The coming Saturday 12:00 local time (today, when it is Saturday before noon), as UTC."""
    zone = event_zone()
    local = now.astimezone(zone)
    day = local.date() + datetime.timedelta(days=(SATURDAY - local.weekday()) % 7)
    return datetime.datetime.combine(day, datetime.time(PROMOTION_HOUR), tzinfo=zone).astimezone(datetime.timezone.utc)


def before_saturday_noon(now: datetime.datetime) -> bool:
    local = now.astimezone(event_zone())
    return local.weekday() == SATURDAY and local.hour < PROMOTION_HOUR


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def local_today(now: datetime.datetime) -> datetime.date:
    return now.astimezone(event_zone()).date()


def role_map(row) -> dict[int, int]:
    try:
        raw = json.loads(row["ladder_roles"] or "{}")
    except (ValueError, TypeError):
        return {}
    return {int(k): int(v) for k, v in raw.items() if v}


def esc(text: str) -> str:
    return discord.utils.escape_markdown(text or "")


def find_character(roster: Roster, text: str) -> RosterEntry:
    """A roster member by full name or slug, or the only one whose name contains `text`."""
    wanted = normalize_name(text)
    slug = "-".join(wanted.split())
    exact = [e for e in roster.entries if normalize_name(e.name) == wanted or (e.key or "").casefold() == slug]
    if exact:
        return exact[0]
    partial = [e for e in roster.entries if wanted and wanted in normalize_name(e.name)]
    if len(partial) == 1:
        return partial[0]
    if partial:
        names = ", ".join(f"**{esc(e.name)}**" for e in partial[:5])
        more = f" and {len(partial) - 5} more" if len(partial) > 5 else ""
        raise BotError(f"More than one character matches: {names}{more}. Type the full name.")
    raise BotError(
        f"No character called **{esc(text)}** is on the in-game roster. Battle.net only lists characters "
        "from level 10, after they have logged out once."
    )


def snapshot_index(snapshot) -> Optional[dict[str, dict]]:
    """Snapshot entries keyed by slug and by normalized name, or None when there's no snapshot."""
    if snapshot is None:
        return None
    index: dict[str, dict] = {}
    for e in json.loads(snapshot["entries"]):
        if e.get("key"):
            index[e["key"].casefold()] = e
        index[normalize_name(e.get("name", ""))] = e
    return index


def joined_on(entry: RosterEntry, index: Optional[dict[str, dict]], today: datetime.date) -> Optional[datetime.date]:
    """The day this character's time in the guild counts from. A character missing from an existing snapshot
    joined after the last daily check, so it counts from today."""
    if index is None:
        return None
    snap = index.get(entry_key(entry)) or index.get(normalize_name(entry.name))
    return tenure_start(snap) if snap is not None else today


def owner_of(owners: dict, entry: RosterEntry) -> Optional[tuple[int, bool]]:
    return owners.get(normalize_name(entry.name)) or (owners.get(entry.key.casefold()) if entry.key else None)


def who(owner: Optional[tuple[int, bool]], guild: Optional[discord.Guild] = None) -> str:
    """" <@id>", " (alt of <@id>)" or " (unlinked)"."""
    if owner is None or (guild is not None and guild.get_member(owner[0]) is None):
        return " (unlinked)"
    return f" (alt of <@{owner[0]}>)" if owner[1] else f" <@{owner[0]}>"


def from_iso_date(text: Optional[str]) -> Optional[datetime.date]:
    try:
        return datetime.date.fromisoformat(text) if text else None
    except ValueError:
        return None


def status_line(st: Status) -> str:
    """The "next promotion" sentence for /rank and /progress."""
    if st.rank in APPOINTED:
        return "Appointed rank: not part of the weekly promotions."
    if st.next_rank is None:
        return f"**{rank_name(TOP_EARNED)}** is the highest rank that can be earned. Icewarden and Headmaster are appointed."
    nxt = f"**{rank_name(st.next_rank)}**"
    if st.qualifies and st.blocked:
        return f"⏸️ Qualifies for {nxt}, but {st.blocked}."
    if st.qualifies and st.activity is not None and st.activity.met is False:
        return f"⏸️ Qualifies for {nxt}, but hasn't been online in the last 7 days."
    if st.eligible:
        return f"✅ **Eligible** for {nxt}: promoted at the next Saturday update."
    missing = [c.text for c in st.checks if c.met is not True]
    return f"☐ **Not eligible** for {nxt} yet: " + "; ".join(missing) + "."


def chunk_lines(lines: list[str], limit: int) -> list[str]:
    chunks, cur = [], ""
    for line in lines:
        line = line[:limit]
        if cur and len(cur) + 1 + len(line) > limit:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks


@dataclass
class Plan:
    guild_id: int
    link: str
    made_at: datetime.datetime
    changes: list[Change] = field(default_factory=list)
    imports: list[dict] = field(default_factory=list)
    held: list[str] = field(default_factory=list)        # qualify but blocked this week, with why
    owners: dict = field(default_factory=dict)            # change key -> owner tuple
    matched: int = 0
    csv_rows: int = 0
    not_on_roster: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    reused: bool = False                                  # no new CSV: the stored GuildOS values were used
    reused_from: Optional[str] = None                     # date of the import that was reused

    def of(self, kind: str) -> list[Change]:
        return [c for c in self.changes if c.kind == kind]


# ---- shared reading of one character ------------------------------------------------------
class LadderData:
    """What the commands need about a guild's ladder: roster, snapshot index, ladder rows and owners."""

    def __init__(self, bot, row, roster: Roster, index, ladder: dict, owners: dict):
        self.bot, self.row, self.roster, self.index, self.ladder, self.owners = bot, row, roster, index, ladder, owners

    @classmethod
    async def load(cls, bot, row, max_age: float = 600) -> "LadderData":
        checker = get_checker("wowforever")
        try:
            roster = await get_roster(checker, row["ingame_link"], max_age=max_age)
        except CheckError as exc:
            raise BotError(f"Couldn't read the in-game roster from Battle.net: {exc}")
        if not roster.complete or not roster.entries:
            raise BotError("Battle.net returned an empty guild roster, so nothing can be worked out. Try again later.")
        snapshot = await bot.db.get_snapshot(row["id"])
        if snapshot is None:
            await ensure_baseline(bot.db, row["id"])
            snapshot = await bot.db.get_snapshot(row["id"])
        return cls(bot, row, roster, snapshot_index(snapshot), await bot.db.ladder_rows(row["id"]),
                   await registered_owners(bot, row))

    def rank_of(self, entry: RosterEntry) -> int:
        r = self.ladder.get(entry_key(entry))
        return r["rank"] if r is not None else FROSTLING

    def facts(self, entry: RosterEntry, today: datetime.date, guildos: Optional[GuildOSRow] = None,
              use_stored: bool = True, professions=None) -> Facts:
        r = self.ladder.get(entry_key(entry))
        attendance = guildos.attendance if guildos else (r["attendance"] if r is not None and use_stored else None)
        last_seen = guildos.last_seen if guildos else (from_iso_date(r["last_seen"]) if r is not None and use_stored else None)
        # An officer's inactive mark (web page) wins over GuildOS while it is on.
        marked = marked_last_seen(r["inactive_since"]) if r is not None else None
        return Facts(
            level=entry.level,
            days=days_since(joined_on(entry, self.index, today), today),
            attendance=attendance,
            professions=professions,
            events_led=r["events_led"] if r is not None else 0,
            last_seen=marked or last_seen,
            marked_inactive=marked is not None,
        )


async def fetch_professions(link: str, entries: list[RosterEntry]) -> dict[str, Optional[list]]:
    checker = get_checker("wowforever")
    gate = asyncio.Semaphore(FETCH_CONCURRENCY)

    async def one(entry):
        async with gate:
            try:
                return entry_key(entry), await checker.professions(link, entry)
            except CheckError:
                return entry_key(entry), None
            except Exception:
                log.exception("Professions for %s failed", entry.name)
                return entry_key(entry), None

    return dict(await asyncio.gather(*(one(e) for e in entries)))


async def sync_ladder_roles(bot, discord_guild: discord.Guild, row, data: LadderData) -> list[str]:
    """Leave every registered player with exactly two roles from the ladder: the member role (Frostling,
    added back if missing, never removed, so the whole guild can be tagged) and the role of their
    highest-ranked character on the in-game roster; other rank roles are removed. Players with no character
    on the roster are left alone."""
    roles = role_map(row)
    if not roles:
        return []
    best: dict[int, int] = {}
    for entry in data.roster.entries:
        owner = owner_of(data.owners, entry)
        if owner is not None:
            best[owner[0]] = max(best.get(owner[0], FROSTLING), data.rank_of(entry))
    ladder_role_ids = set(roles.values()) - {row["member_role_id"]}
    warnings: list[str] = []
    for user_id, rank in best.items():
        member = discord_guild.get_member(user_id)
        if member is None:
            continue
        want = roles.get(rank)
        warnings += await change_roles(
            member, add=[row["member_role_id"], want], remove=[r for r in ladder_role_ids if r != want],
            reason="Rank ladder",
        )
    return warnings


# ---- the preview's buttons ----------------------------------------------------------------
class ApplyView(discord.ui.View):
    def __init__(self, cog: "Ladder", row, plan: Plan, owner_id: int):
        super().__init__(timeout=PREVIEW_MINUTES * 60)
        self.cog, self.row, self.plan, self.owner_id = cog, row, plan, owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the person who ran the update can apply it.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Apply", style=discord.ButtonStyle.success)
    async def apply(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Applying…", view=None)
        try:
            text = await self.cog.apply_plan(interaction.guild, self.row, self.plan, interaction.user)
        except BotError as exc:
            text = str(exc)
        except Exception:
            log.exception("Ladder update failed")
            text = "Something went wrong while applying the update; nothing after the error was done. Check the bot's log."
        await interaction.edit_original_response(content=text[:2000], embed=None, attachments=[], view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing was changed.", embed=None, attachments=[], view=None)


# ---- /ladder --------------------------------------------------------------------------------
@app_commands.guild_only()
class Ladder(commands.GroupCog, group_name="ladder", group_description="The WoW: Forever rank ladder"):
    def __init__(self, bot):
        self.bot = bot
        self.lock = asyncio.Lock()   # one apply at a time, so two officers can't double-promote

    async def cog_load(self) -> None:
        self.tick.start()

    async def cog_unload(self) -> None:
        self.tick.cancel()

    # ---- automatic Saturday run ----
    async def week_has_run(self, row, now: datetime.datetime) -> bool:
        start = week_start(now)
        for r in await self.bot.db.list_ladder_runs(row["id"], 5):
            at = parse_time(r["at"])
            if not r["voided_at"] and at is not None and at >= start:
                return True
        return False

    async def submit_roster(self, row, data: Optional[bytes], filename: Optional[str], user_id: int,
                            now: datetime.datetime) -> tuple[str, Plan]:
        """A GuildOS CSV came in. Returns (mode, plan):
        "scheduled": Saturday before noon, held until noon and then run by itself;
        "apply": the update should be applied now (the caller does it);
        "preview": show the preview with an Apply button (no CSV, or this week already ran).
        Raises ImportError_ for a bad file."""
        rows = parse_roster(data) if data is not None else None
        plan = await self.build_plan(row, rows, now)
        if data is None:
            return "preview", plan
        if before_saturday_noon(now):
            await self.bot.db.save_pending(row["id"], data, filename, user_id, now.isoformat(),
                                           next_promotion_time(now).isoformat())
            return "scheduled", plan
        if await self.week_has_run(row, now):
            return "preview", plan
        return "apply", plan

    async def run_now(self, discord_guild: discord.Guild, row, actor) -> str:
        """Run this week's update at once: from the held CSV when there is one, else the last import."""
        pending = await self.bot.db.get_pending(row["id"])
        rows = parse_roster(pending["csv"]) if pending is not None else None
        plan = await self.build_plan(row, rows, utcnow())
        text = await self.apply_plan(discord_guild, row, plan, actor)
        await self.bot.db.clear_pending(row["id"])
        return text

    @tasks.loop(minutes=1)
    async def tick(self) -> None:
        try:
            await self.run_due()
        except Exception:
            log.exception("Automatic Saturday update failed")

    @tick.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def run_due(self) -> int:
        """Run every held CSV whose time has come. Returns how many ran."""
        now, ran = utcnow(), 0
        for p in await self.bot.db.all_pending():
            run_at, retry_at = parse_time(p["run_at"]), parse_time(p["next_try_at"])
            if run_at is None or run_at > now or p["attempts"] >= 2 or (retry_at is not None and retry_at > now):
                continue
            row = await self.bot.db.get_guild_by_id(p["guild_id"])
            if row is None:
                await self.bot.db.clear_pending(p["guild_id"])
                continue
            guild = self.bot.get_guild(row["server_id"])
            if guild is None:
                continue
            if await self.week_has_run(row, now):   # someone ran it by hand first
                await self.bot.db.clear_pending(row["id"])
                continue
            actor = guild.get_member(p["uploaded_by"]) or self.bot.user
            try:
                text = await self.run_now(guild, row, actor)
                ran += 1
                log.info("Saturday update for %s ran automatically: %s", row["name"], text[:100])
            except Exception as exc:
                log.exception("Automatic Saturday update for %s failed", row["name"])
                attempts = p["attempts"] + 1
                retry = (now + datetime.timedelta(minutes=15)).isoformat() if attempts == 1 else None
                await self.bot.db.pending_failed(row["id"], attempts, retry)
                reason = str(exc) if isinstance(exc, BotError) else "an unexpected error (see the bot's log)"
                tail = ("It will try once more in 15 minutes." if attempts == 1 else
                        "The second try failed too. Run it by hand with `/ladder run` or the button on the web page.")
                channel = guild.get_channel(row["officer_channel_id"]) if row["officer_channel_id"] else None
                if channel is not None:
                    try:
                        await channel.send(f"⚠️ The automatic Saturday update for **{esc(row['name'])}** failed: {reason} {tail}",
                                           allowed_mentions=discord.AllowedMentions.none())
                    except discord.HTTPException:
                        log.warning("Couldn't report the failed update to the officer channel")
        return ran

    async def pick_guild(self, interaction: discord.Interaction, guild: Optional[str], admin_only: bool = False):
        """The guild named, or the only WoW: Forever guild the caller can manage."""
        admin = await is_admin(self.bot, interaction.user)
        if guild is not None:
            row = await require_guild(self.bot, interaction, guild)
        else:
            mine = []
            for r in await self.bot.db.list_guilds(interaction.guild_id):
                full = await self.bot.db.get_guild_by_id(r["id"])
                if full["checker"] == "wowforever" and (
                    admin or (not admin_only and await officer_level(self.bot, interaction.user, full) == OFFICER_PLUS)
                ):
                    mine.append(full)
            if not mine:
                who_can = "admins" if admin_only else "admins and Officer+"
                raise BotError(f"Only {who_can} of a WoW: Forever guild can use this.")
            if len(mine) > 1:
                raise BotError("Pick the guild with the `guild` option: " + ", ".join(f"`{guild_display(g)}`" for g in mine) + ".")
            row = mine[0]
        if row["checker"] != "wowforever":
            raise BotError(f"**{row['name']}** isn't a WoW: Forever guild. The rank ladder is only for WoW: Forever.")
        if admin_only:
            await require_admin(self.bot, interaction)
        else:
            await require_officer_plus(self.bot, interaction, row)
        if not row["ingame_link"]:
            raise BotError(f"**{row['name']}** isn't linked to its in-game guild yet. Use `/guild link` first.")
        return row

    # ---- /ladder roles ----
    @app_commands.command(name="roles", description="Set the Discord role for a rank, or show them all (Admin)")
    @app_commands.describe(
        rank="Rank 2-10 (Frostling is the guild's member role). Leave empty to list the roles",
        role="The role for that rank. Leave empty to clear it",
        guild="Only needed if there is more than one WoW: Forever guild",
    )
    @app_commands.choices(rank=ROLE_RANK_CHOICES)
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def roles(self, interaction: discord.Interaction, rank: Optional[int] = None,
                    role: Optional[discord.Role] = None, guild: Optional[str] = None):
        row = await self.pick_guild(interaction, guild, admin_only=True)
        roles = role_map(row)
        if rank is None:
            if role is not None:
                raise BotError("Pick the `rank` this role is for.")
            lines = [f"1. Frostling: <@&{row['member_role_id']}> (the guild's member role)"]
            for n in range(2, HEADMASTER + 1):
                lines.append(f"{n}. {rank_name(n)}: " + (f"<@&{roles[n]}>" if n in roles else "not set"))
            await interaction.response.send_message(
                f"**Rank roles · {esc(row['name'])}**\n" + "\n".join(lines), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        warnings: list[str] = []
        if role is not None:
            reserved = {row["member_role_id"], row["officer_role_id"], row["officer_plus_role_id"], row["initiate_role_id"]}
            if role.id in reserved:
                raise BotError(f"{role.mention} is already one of this guild's member, initiate or officer roles. Use a role made for the rank.")
            if role.id == interaction.guild_id:
                raise BotError("@everyone can't be a rank role.")
            other = next((n for n, rid in roles.items() if rid == role.id and n != rank), None)
            if other is not None:
                raise BotError(f"{role.mention} is already the role for **{rank_name(other)}**.")
            warnings = hierarchy_warnings(interaction.guild, [role])
            roles[rank] = role.id
        else:
            roles.pop(rank, None)
        await self.bot.db.update_guild(row["id"], ladder_roles=json.dumps({str(k): v for k, v in sorted(roles.items())}))
        row = await self.bot.db.get_guild_by_id(row["id"])
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            data = await LadderData.load(self.bot, row)
            warnings += await sync_ladder_roles(self.bot, interaction.guild, row, data)
        except BotError as exc:
            warnings.append(f"Roles weren't updated for current players: {exc}")
        what = f"{role.mention}" if role else "no role"
        await audit(self.bot, interaction.guild, interaction.user, "Ladder role set", guild_display(row),
                    f"{rank_name(rank)}: {what}")
        await interaction.followup.send(
            with_warnings(f"**{rank_name(rank)}** now uses {what}. Players' roles were brought up to date.", warnings),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )

    # ---- /ladder update ----
    @app_commands.command(name="update", description="Saturday update: import GuildOS and preview this week's promotions")
    @app_commands.describe(
        roster="The Roster CSV exported by GuildOS. Leave empty to reuse the last import",
        guild="Only needed if there is more than one WoW: Forever guild",
    )
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def update(self, interaction: discord.Interaction, roster: Optional[discord.Attachment] = None,
                     guild: Optional[str] = None):
        row = await self.pick_guild(interaction, guild)
        if row["welcome_channel_id"] is None or row["officer_channel_id"] is None:
            raise BotError(
                f"**{row['name']}** needs a welcome channel (promotion post) and an officer channel (summary). "
                "Set them with `/guild channels`."
            )
        if roster is not None and roster.size > MAX_BYTES:
            raise BotError("That file is too big for a GuildOS roster export.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        data = None
        if roster is not None:
            try:
                data = await roster.read()
            except discord.HTTPException:
                raise BotError("Couldn't download that file from Discord. Try again.")
        try:
            mode, plan = await self.submit_roster(row, data, roster.filename if roster else None, interaction.user.id, utcnow())
        except ImportError_ as exc:
            raise BotError(str(exc))
        if mode == "apply":
            text = await self.apply_plan(interaction.guild, row, plan, interaction.user)
            await interaction.followup.send(text[:2000], ephemeral=True)
            return
        embed, text = preview(row, plan, scheduled=(mode == "scheduled"))
        await interaction.followup.send(
            embed=embed, file=discord.File(io.BytesIO(text.encode()), filename="ladder-preview.txt"),
            view=ApplyView(self, row, plan, interaction.user.id) if mode == "preview" else discord.utils.MISSING,
            ephemeral=True,
        )

    @app_commands.command(name="run", description="Run this week's promotions now (uses the held CSV, else the last import)")
    @app_commands.describe(guild="Only needed if there is more than one WoW: Forever guild")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def run(self, interaction: discord.Interaction, guild: Optional[str] = None):
        row = await self.pick_guild(interaction, guild)
        if row["welcome_channel_id"] is None or row["officer_channel_id"] is None:
            raise BotError(f"**{row['name']}** needs a welcome channel and an officer channel (`/guild channels`).")
        await interaction.response.defer(ephemeral=True, thinking=True)
        text = await self.run_now(interaction.guild, row, interaction.user)
        await interaction.followup.send(text[:2000], ephemeral=True)

    @app_commands.command(name="cancel", description="Cancel the CSV held for Saturday noon")
    @app_commands.describe(guild="Only needed if there is more than one WoW: Forever guild")
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def cancel(self, interaction: discord.Interaction, guild: Optional[str] = None):
        row = await self.pick_guild(interaction, guild)
        if await self.bot.db.get_pending(row["id"]) is None:
            raise BotError("No CSV is waiting for Saturday noon.")
        await self.bot.db.clear_pending(row["id"])
        await audit(self.bot, interaction.guild, interaction.user, "Scheduled Saturday update cancelled", guild_display(row))
        await interaction.response.send_message("Cancelled. Nothing will run automatically; upload again or use `/ladder run`.", ephemeral=True)

    async def build_plan(self, row, csv_rows: Optional[dict[str, GuildOSRow]], now: datetime.datetime) -> Plan:
        """This week's changes. `csv_rows` None means no new GuildOS file: the values of the last import are
        reused (and kept, with their import date)."""
        data = await LadderData.load(self.bot, row, max_age=0)
        today = local_today(now)
        reuse = csv_rows is None
        csv_rows = csv_rows or {}
        plan = Plan(row["id"], row["ingame_link"], now, csv_rows=len(csv_rows), reused=reuse)
        if reuse:
            dates = [r["imported_at"] for r in data.ladder.values() if r["imported_at"]]
            plan.reused_from = max(dates)[:10] if dates else None
        if data.index is None:
            plan.warnings.append(
                "Time in the guild isn't tracked for this guild (turn on `/guild dailycheck` and set an officer channel), "
                "so nobody can reach Scholar or above."
            )
        if in_week(row["promotions_skipped_at"], now):
            plan.warnings.append("All promotions and inactivity drops are skipped for this guild this week (set on the "
                                 "web page).")
        roles = role_map(row)
        missing = [rank_name(n) for n in range(2, TOP_EARNED + 1) if n not in roles]
        if missing:
            plan.warnings.append("No Discord role set for " + ", ".join(missing) + " (`/ladder roles`).")

        on_roster: set[str] = set()
        # First pass: ranks after any rejoin reset, and who needs professions read.
        current: dict[str, int] = {}
        for entry in data.roster.entries:
            key = entry_key(entry)
            on_roster.add(normalize_name(entry.name))
            r = data.ladder.get(key)
            rank = data.rank_of(entry)
            start = joined_on(entry, data.index, today)
            joined = start.isoformat() if start else None
            if (r is not None and r["joined"] and joined and joined > r["joined"] and rank != FROSTLING
                    and rank not in APPOINTED):
                plan.changes.append(Change(key, entry.name, RESET, rank, FROSTLING, f"in the guild since {joined}"))
                rank = FROSTLING
            current[key] = rank
            owner = owner_of(data.owners, entry)
            if owner is not None:
                plan.owners[key] = owner
            if reuse:
                plan.imports.append({
                    "key": key, "name": entry.name, "class_name": None, "joined": joined,
                    "attendance": r["attendance"] if r is not None else None,
                    "last_seen": r["last_seen"] if r is not None else None,
                    "imported_at": r["imported_at"] if r is not None else None,
                })
                continue
            g = csv_rows.get(normalize_name(entry.name))
            plan.matched += g is not None
            plan.imports.append({
                "key": key, "name": entry.name, "class_name": g.class_name if g else None,
                "attendance": g.attendance if g else None,
                "last_seen": g.last_seen.isoformat() if g and g.last_seen else None, "joined": joined,
            })
        need_professions = [
            e for e in data.roster.entries
            if SNOWCALLER <= current[entry_key(e)] < TOP_EARNED and (e.level or 0) >= LEVEL_CAP
        ]
        professions = await fetch_professions(row["ingame_link"], need_professions)
        unread = [e.name for e in need_professions if professions.get(entry_key(e)) is None]
        if unread:
            plan.warnings.append(f"Professions couldn't be read from Battle.net for {len(unread)} level 60(s); they can't pass a profession check this week.")

        for entry in data.roster.entries:
            key = entry_key(entry)
            r = data.ladder.get(key)
            facts = data.facts(entry, today, csv_rows.get(normalize_name(entry.name)), use_stored=reuse,
                               professions=professions.get(key))
            change, st = decide(key, entry.name, current[key], facts, now,
                                r["promoted_at"] if r is not None else None,
                                promotion_skip(r["skip_week"] if r is not None else None, row["promotions_skipped_at"], now),
                                r["demoted_at"] if r is not None else None)
            if change is not None and change.kind == DEMOTE and in_week(row["promotions_skipped_at"], now):
                change = None      # skipped for the whole guild this week: no drops either
            if change is not None:
                plan.changes.append(change)
            elif st.qualifies:
                why = st.blocked or "not online in the last 7 days"
                plan.held.append(f"{entry.name}: qualifies for {rank_name(st.next_rank)}, but {why}")
        plan.not_on_roster = sorted(g.name for n, g in csv_rows.items() if n not in on_roster)
        return plan

    async def apply_plan(self, discord_guild: discord.Guild, row, plan: Plan, actor) -> str:
        async with self.lock:
            fresh = await self.bot.db.ladder_rows(row["id"])
            now = utcnow()
            # A character can have a rejoin reset followed by a promotion. Its changes are kept only if its rank
            # is still the one the preview started from and it wasn't promoted since (a second run this week).
            groups: dict[str, list[Change]] = {}
            for c in plan.changes:
                groups.setdefault(c.key, []).append(c)
            changes, skipped = [], []
            for key, group in groups.items():
                r = fresh.get(key)
                held_rank = r["rank"] if r is not None else FROSTLING
                promoting = any(c.kind == PROMOTE for c in group)
                demoting = any(c.kind == DEMOTE for c in group)
                if held_rank != group[0].old or (r is not None and (
                        (promoting and in_week(r["promoted_at"], now)) or (demoting and in_week(r["demoted_at"], now)))):
                    skipped.append(group[0].name)
                    continue
                changes += group
            # Skipped on the web page after the preview was made: drop its promotions and inactivity drops (resets stay).
            promotions_skipped = in_week((await self.bot.db.get_guild_by_id(row["id"]))["promotions_skipped_at"], now)
            if promotions_skipped:
                changes = [c for c in changes if c.kind not in (PROMOTE, DEMOTE)]
            at = await self.bot.db.apply_ladder(
                row["id"], plan.imports, [(c.key, c.name, c.new, c.kind) for c in changes], actor.id,
            )
            row = await self.bot.db.get_guild_by_id(row["id"])
            try:
                data = await LadderData.load(self.bot, row)
                warnings = await sync_ladder_roles(self.bot, discord_guild, row, data)
            except BotError as exc:
                warnings = [f"Discord roles weren't updated: {exc}"]
            if promotions_skipped:
                warnings.append("Promotions and drops are skipped for this guild this week, so none were made.")
            promotions = [c for c in changes if c.kind == PROMOTE]
            sent: list = []
            posted = await post_promotions(discord_guild, row, promotions, plan.owners, sent)
            if sent:
                await self.bot.db.set_run_posts(row["id"], at, row["welcome_channel_id"], sent)
            await post_officer_summary(discord_guild, row, changes, plan.owners, skipped, warnings)
            counts = summary_counts(changes)
            await audit(self.bot, discord_guild, actor, "Ladder update applied", guild_display(row), counts)
        parts = [f"Applied: {counts}."]
        if promotions and not posted:
            parts.append("The promotion post couldn't be sent to the welcome channel; check my permissions there.")
        if skipped:
            parts.append(f"{len(skipped)} change(s) were dropped because the rank changed after the preview: " + ", ".join(skipped[:10]))
        return with_warnings(" ".join(parts), warnings[:10])

    # ---- /ladder set ----
    @app_commands.command(name="set", description="Set a character's rank, or skip their promotion this week (Officer+)")
    @app_commands.describe(
        character="In-game name (First Surname)",
        rank="New rank. Icewarden and Headmaster can only be set by admins",
        skip_promotion="Yes: no Saturday promotion for this character this week. No: lift that",
        guild="Only needed if there is more than one WoW: Forever guild",
    )
    @app_commands.choices(rank=RANK_CHOICES, skip_promotion=YES_NO)
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def set_rank(self, interaction: discord.Interaction, character: app_commands.Range[str, 1, 64],
                       rank: Optional[int] = None, skip_promotion: Optional[str] = None, guild: Optional[str] = None):
        if rank is None and skip_promotion is None:
            raise BotError("Give a `rank`, `skip_promotion`, or both.")
        row = await self.pick_guild(interaction, guild)
        if rank in APPOINTED and not await is_admin(self.bot, interaction.user):
            raise BotError(f"Only admins can appoint **{rank_name(rank)}**.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        data = await LadderData.load(self.bot, row)
        entry = find_character(data.roster, character)
        key, old = entry_key(entry), data.rank_of(entry)
        if old in APPOINTED and rank is not None and rank != old and not await is_admin(self.bot, interaction.user):
            raise BotError(f"**{esc(entry.name)}** is {rank_name(old)}; only admins can change an appointed rank.")
        done, warnings = [], []
        if rank is not None and rank != old:
            await self.bot.db.set_ladder_rank(row["id"], key, entry.name, rank, "set", interaction.user.id)
            done.append(f"rank {rank_name(old)} → **{rank_name(rank)}**")
            data.ladder = await self.bot.db.ladder_rows(row["id"])
            warnings = await sync_ladder_roles(self.bot, interaction.guild, row, data)
        elif rank is not None:
            done.append(f"already {rank_name(rank)}")
        if skip_promotion is not None:
            skip = skip_promotion == "yes"
            await self.bot.db.set_ladder_skip(row["id"], key, entry.name, utcnow().isoformat(timespec="seconds") if skip else None)
            done.append("no Saturday promotion this week" if skip else "Saturday promotion allowed this week")
        text = f"**{esc(entry.name)}**: " + "; ".join(done) + "."
        await audit(self.bot, interaction.guild, interaction.user, "Ladder rank set", entry.name, "; ".join(done).replace("**", ""))
        await interaction.followup.send(with_warnings(text, warnings), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    # ---- /ladder lead ----
    @app_commands.command(name="lead", description="Record an event a character led, for Frostsage (Officer+)")
    @app_commands.describe(
        character="In-game name (First Surname)",
        remove="Yes: take one away instead (to fix a mistake)",
        guild="Only needed if there is more than one WoW: Forever guild",
    )
    @app_commands.choices(remove=YES_NO)
    @app_commands.autocomplete(guild=guild_autocomplete)
    async def lead(self, interaction: discord.Interaction, character: app_commands.Range[str, 1, 64],
                   remove: Optional[str] = None, guild: Optional[str] = None):
        row = await self.pick_guild(interaction, guild)
        await interaction.response.defer(ephemeral=True, thinking=True)
        data = await LadderData.load(self.bot, row)
        entry = find_character(data.roster, character)
        delta = -1 if remove == "yes" else 1
        count = await self.bot.db.add_events_led(row["id"], entry_key(entry), entry.name, delta)
        await audit(self.bot, interaction.guild, interaction.user, "Ladder event led", entry.name,
                    f"{'-1' if delta < 0 else '+1'}, now {count}")
        await interaction.followup.send(f"**{esc(entry.name)}** has led {count} event(s).", ephemeral=True)


def summary_counts(changes: list[Change]) -> str:
    p = sum(c.kind == PROMOTE for c in changes)
    d = sum(c.kind == DEMOTE for c in changes)
    r = sum(c.kind == RESET for c in changes)
    return f"{p} promotion(s), {d} demotion(s), {r} rejoin reset(s)"


def preview(row, plan: Plan, scheduled: bool = False) -> tuple[discord.Embed, str]:
    week = week_start(plan.made_at).astimezone(event_zone())
    embed = discord.Embed(
        title=f"Saturday update preview · {row['name']}",
        description=f"Promotion week starting {week:%a %b %d, %I:%M %p}. " + (
            "**The CSV is held and the update runs by itself at Saturday 12:00 PM Pacific** (this is today's preview; "
            "it is rebuilt at noon). Cancel with `/ladder cancel` or on the web page. "
            if scheduled else "**Nothing changes until you press Apply.** ") + "The attached file lists every change.",
        colour=ICE,
    )
    promos = plan.of(PROMOTE)
    by_rank: dict[int, int] = {}
    for c in promos:
        by_rank[c.new] = by_rank.get(c.new, 0) + 1
    embed.add_field(
        name=f"⬆️ Promotions ({len(promos)})",
        value="\n".join(f"{rank_name(n)}: {k}" for n, k in sorted(by_rank.items(), reverse=True)) or "None", inline=False,
    )
    unknown = sum(c.note == "last seen unknown" for c in promos)
    if unknown:
        embed.add_field(name="⚠️ No last-seen date", value=f"{unknown} of these have no GuildOS last-seen date, so the 7-day rule wasn't checked.", inline=False)
    embed.add_field(name=f"⬇️ Inactive, dropped back, silent ({len(plan.of(DEMOTE))})",
                    value=", ".join(f"{esc(c.name)} → {rank_name(c.new)}" for c in plan.of(DEMOTE))[:1024] or "None", inline=False)
    if plan.of(RESET):
        embed.add_field(name=f"↩️ Rejoined, back to Frostling ({len(plan.of(RESET))})",
                        value=", ".join(esc(c.name) for c in plan.of(RESET))[:1024], inline=False)
    if plan.held:
        embed.add_field(name=f"⏸️ Qualify but held this week ({len(plan.held)})", value="See the attached file.", inline=False)
    if plan.reused:
        value = (f"No new CSV: using the GuildOS import of {plan.reused_from}." if plan.reused_from
                 else "No new CSV and no earlier import: attendance and last seen are unknown for everyone.")
    else:
        value = (f"{plan.matched} of {len(plan.imports)} roster characters found in the CSV ({plan.csv_rows} rows). "
                 f"{len(plan.not_on_roster)} CSV name(s) aren't on the Battle.net roster (under level 10 or not logged out yet).")
    embed.add_field(name="📄 GuildOS import", value=value, inline=False)
    if plan.warnings:
        embed.add_field(name="Needs attention", value="\n".join(f"- {w}" for w in plan.warnings)[:1024], inline=False)

    lines = [f"Saturday update preview: {row['name']}", f"Week starting {week:%Y-%m-%d %H:%M} Pacific", ""]

    def section(title, items):
        lines.append(f"{title} ({len(items)})")
        lines.extend(f"  {i}" for i in items) if items else lines.append("  none")
        lines.append("")

    def owner_text(c):
        o = plan.owners.get(c.key)
        return "" if o is None else (" [alt, linked]" if o[1] else " [linked]")

    section("PROMOTIONS", [f"{c.name}: {rank_name(c.old)} -> {rank_name(c.new)}{owner_text(c) or ' [unlinked]'}"
                           + (f" ({c.note})" if c.note else "") for c in sorted(promos, key=lambda c: (-c.new, c.name))])
    section("INACTIVE, DROPPED BACK (silent)", [f"{c.name}: {rank_name(c.old)} -> {rank_name(c.new)} ({c.note})" for c in plan.of(DEMOTE)])
    section("REJOINED, BACK TO FROSTLING", [f"{c.name}: {rank_name(c.old)} -> Frostling ({c.note})" for c in plan.of(RESET)])
    section("QUALIFY BUT HELD", plan.held)
    section("IN THE CSV BUT NOT ON THE BATTLE.NET ROSTER", plan.not_on_roster)
    return embed, "\n".join(lines)


def promotion_lines(promotions: list[Change], owners: dict, guild: discord.Guild) -> list[str]:
    lines: list[str] = []
    for rank in sorted({c.new for c in promotions}, reverse=True):
        if lines:
            lines.append("")
        lines.append(f"**❄️ {rank_name(rank)}** · {RANK_SUMMARY[rank]}")
        for c in sorted((c for c in promotions if c.new == rank), key=lambda c: c.name.casefold()):
            lines.append(f"• **{esc(c.name)}**{who(owners.get(c.key), guild)}")
    return lines


async def post_promotions(guild: discord.Guild, row, promotions: list[Change], owners: dict,
                          sent: Optional[list] = None) -> bool:
    """One post in the welcome channel (more only if it can't fit in one message). True when it went out. The ids
    of the messages sent are added to `sent`, so a voided update can delete them."""
    if not promotions:
        return True
    channel = guild.get_channel(row["welcome_channel_id"]) if row["welcome_channel_id"] else None
    if channel is None:
        return False
    title = f"🎉 Saturday Promotions · {row['name']}"
    embeds = [discord.Embed(title=title if i == 0 else None, description=text, colour=ICE)
              for i, text in enumerate(chunk_lines(promotion_lines(promotions, owners, guild), EMBED_CHARS))]
    embeds[-1].set_footer(text="Check your own standing with /rank and /progress")
    pinged = sorted({owners[c.key][0] for c in promotions if owners.get(c.key) and guild.get_member(owners[c.key][0])})
    contents = chunk_lines([f"<@{u}>" for u in pinged], CONTENT_CHARS) if pinged else []
    if contents:
        contents = [c.replace("\n", " ") for c in contents]
        contents[0] = "Congratulations! " + contents[0]
    batches: list[list[discord.Embed]] = []
    for e in embeds:
        size = len(e.title or "") + len(e.description or "") + 60
        if batches and len(batches[-1]) < 10 and sum(len(x.title or "") + len(x.description or "") + 60 for x in batches[-1]) + size <= MESSAGE_EMBED_CHARS:
            batches[-1].append(e)
        else:
            batches.append([e])
    ok = True
    for i in range(max(len(batches), len(contents))):
        content = contents[i] if i < len(contents) else None
        users = [discord.Object(id=int(m)) for m in re.findall(r"<@(\d+)>", content or "")]
        try:
            message = await channel.send(
                content, embeds=batches[i] if i < len(batches) else [],
                allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=users),
            )
            if sent is not None and getattr(message, "id", None):
                sent.append(message.id)
        except discord.HTTPException as exc:
            log.warning("Could not post the promotions for %s: %s", row["name"], exc)
            ok = False
    return ok


async def post_officer_summary(guild: discord.Guild, row, changes: list[Change], owners: dict, skipped: list[str],
                               warnings: list[str]) -> None:
    channel = guild.get_channel(row["officer_channel_id"]) if row["officer_channel_id"] else None
    if channel is None:
        return
    lines = [f"**📋 Saturday update applied · {esc(row['name'])}**: {summary_counts(changes)}", "",
             "**Set these ranks in game:**"]
    for c in sorted(changes, key=lambda c: (c.kind != PROMOTE, -c.new, c.name.casefold())):
        tag = {PROMOTE: "⬆️", DEMOTE: "⬇️", RESET: "↩️"}[c.kind]
        reason = f" ({REASONS[c.kind]}{', ' + c.note if c.note else ''})" if c.kind != PROMOTE else ""
        lines.append(f"{tag} {esc(c.name)}: {rank_name(c.old)} → **{rank_name(c.new)}**{reason}{who(owners.get(c.key), guild)}")
    if not changes:
        lines.append("Nothing to change this week.")
    if skipped:
        lines += ["", "Dropped because the rank changed after the preview: " + ", ".join(esc(s) for s in skipped)]
    if warnings:
        lines += ["", "**Needs attention:**"] + [f"- {w}" for w in warnings[:15]]
    for text in chunk_lines(lines, CONTENT_CHARS):
        try:
            await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            log.warning("Could not post the ladder summary for %s: %s", row["name"], exc)
            return


# ---- /rank and /progress ----------------------------------------------------------------------
class RankCommands(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def check_channel(self, interaction: discord.Interaction, command: str) -> None:
        """Same rule as /player stats: /config statschannel limits where it may be used."""
        wanted = (await self.bot.db.get_settings(interaction.guild_id))["stats_channel_id"]
        if wanted is None or interaction.guild.get_channel(wanted) is None:
            return
        if interaction.channel_id != wanted and getattr(interaction.channel, "parent_id", None) != wanted:
            raise BotError(f"Please use `/{command}` in <#{wanted}>.")

    async def resolve(self, interaction: discord.Interaction, member, ingame_name, command: str):
        """(guild row, ladder data, roster entry) for the character asked about."""
        if member is not None and ingame_name is not None:
            raise BotError("Give either a `member` or an `ingame_name`, not both.")
        guilds = await wow_guilds_of(self.bot, interaction)
        if not guilds:
            raise BotError(f"`/{command}` is for members of a WoW: Forever guild.")
        await self.check_channel(interaction, command)
        if ingame_name is None:
            target = member or interaction.user
            for g in guilds:
                reg = await self.bot.db.get_member(g["id"], target.id)
                if reg is not None:
                    data = await LadderData.load(self.bot, g)
                    entry = await get_checker("wowforever").find(data.roster, reg["ingame_name"], {})
                    if entry is None:
                        raise BotError(f"**{esc(reg['ingame_name'])}** isn't on the in-game roster right now (Battle.net lists characters from level 10, after logging out).")
                    return g, data, entry
            who_ = "You aren't" if target.id == interaction.user.id else f"{target.mention} isn't"
            raise BotError(f"{who_} registered in your WoW: Forever guild. Use `ingame_name` for a character.")
        errors = []
        for g in guilds:
            data = await LadderData.load(self.bot, g)
            try:
                return g, data, find_character(data.roster, ingame_name)
            except BotError as exc:
                errors.append(str(exc))
        raise BotError(errors[0])

    async def live_facts(self, data: LadderData, entry: RosterEntry, today) -> Facts:
        professions = None
        if (entry.level or 0) >= 10:
            try:
                professions = await get_checker("wowforever").professions(data.row["ingame_link"], entry)
            except CheckError:
                professions = None
        return data.facts(entry, today, professions=professions)

    async def _send(self, interaction, build) -> None:
        await interaction.response.defer(thinking=True)
        try:
            embed = await build()
        except BotError as exc:
            try:
                await interaction.delete_original_response()
            except discord.HTTPException:
                pass
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        await interaction.followup.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.guild_only()
    @app_commands.command(name="rank", description="Show a character's guild rank and whether they're due a promotion")
    @app_commands.describe(member="A Discord member (shows their main)", ingame_name="Or an in-game name. Leave both empty for yourself")
    async def rank(self, interaction: discord.Interaction, member: Optional[discord.Member] = None,
                   ingame_name: Optional[app_commands.Range[str, 1, 64]] = None):
        async def build():
            g, data, entry = await self.resolve(interaction, member, ingame_name, "rank")
            return await self.rank_embed(interaction.guild, g, data, entry)
        await self._send(interaction, build)

    @app_commands.guild_only()
    @app_commands.command(name="progress", description="Checklist for a character's next rank")
    @app_commands.describe(member="A Discord member (shows their main)", ingame_name="Or an in-game name. Leave both empty for yourself")
    async def progress(self, interaction: discord.Interaction, member: Optional[discord.Member] = None,
                       ingame_name: Optional[app_commands.Range[str, 1, 64]] = None):
        async def build():
            g, data, entry = await self.resolve(interaction, member, ingame_name, "progress")
            return await self.progress_embed(g, data, entry)
        await self._send(interaction, build)

    def _status(self, data, entry, facts, now) -> Status:
        r = data.ladder.get(entry_key(entry))
        return status(data.rank_of(entry), facts, now, r["promoted_at"] if r is not None else None,
                      promotion_skip(r["skip_week"] if r is not None else None, data.row["promotions_skipped_at"], now))

    async def rank_embed(self, discord_guild, g, data: LadderData, entry: RosterEntry, now=None) -> discord.Embed:
        now = now or utcnow()
        today = local_today(now)
        facts = await self.live_facts(data, entry, today)
        st = self._status(data, entry, facts, now)
        r = data.ladder.get(entry_key(entry))
        rank = data.rank_of(entry)
        embed = discord.Embed(title=f"❄️ Rank: {entry.name}", description=f"Official rank standing in **{esc(g['name'])}**", colour=ICE)
        since = from_iso_date((r["rank_since"] or "")[:10]) if r is not None else None
        held = f"Since {since.isoformat()} ({(today - since).days} days)" if since else "Since joining"
        embed.add_field(name="🎖️ Current Rank", value=f"**{rank_name(rank)}** (rank {rank} of {HEADMASTER})\n{held}", inline=False)
        embed.add_field(name="⏭️ Next Promotion", value=status_line(st)[:1024], inline=False)
        owner = owner_of(data.owners, entry)
        discord_text = who(owner, discord_guild).strip(" ()") if owner else "unlinked"
        # Live from Battle.net like /player stats; the last GuildOS import is the fallback.
        try:
            cls = await get_checker("wowforever").class_name(g["ingame_link"], entry) if (entry.level or 0) >= 10 else None
        except CheckError:
            cls = None
        cls = cls or (r["class_name"] if r is not None and r["class_name"] else None) or "unknown"
        embed.add_field(name="📋 General Info", value=(
            f"Level: {entry.level if entry.level is not None else 'unknown'}\nClass: {cls}\n"
            f"Time in the guild: {'unknown' if facts.days is None else f'{facts.days} days'}\nDiscord: {discord_text}"
        ), inline=False)
        as_of = f" (GuildOS, {r['imported_at'][:10]})" if r is not None and r["imported_at"] else ""
        attendance = "no GuildOS data" if facts.attendance is None else f"{facts.attendance:g}%{as_of}"
        maxed = facts.maxed
        embed.add_field(name="🏅 Standing", value=(
            f"Raid attendance: {attendance}\n"
            f"Max-rank professions: {'unknown' if maxed is None else (', '.join(maxed) or 'none')}\n"
            f"Events led: {facts.events_led}"
        ), inline=False)
        record = await self.bot.db.get_level60(g["id"], entry_key(entry))
        if record is not None:
            board = list(await self.bot.db.level60_board(g["id"]))
            place = next((i for i, b in enumerate(board, start=1) if b["id"] == record["id"]), None)
            if place:
                embed.add_field(name="🏆 Hall of Fame", value=f"#{place} of {len(board)} on the Hall of Fewest Deaths", inline=False)
        history = await self.bot.db.ladder_history(g["id"], entry_key(entry))
        if history:
            embed.add_field(name="📜 Rank History", value="\n".join(
                f"{h['at'][:10]}: {rank_name(h['old_rank'])} → {rank_name(h['new_rank'])} ({REASONS.get(h['reason'], h['reason'])})"
                for h in history), inline=False)
        if owner is not None:
            others = [f"{esc(e.name)} ({rank_name(data.rank_of(e))})" for e in data.roster.entries
                      if e is not entry and owner_of(data.owners, e) is not None and owner_of(data.owners, e)[0] == owner[0]]
            if others:
                embed.add_field(name="👥 Other Characters", value=", ".join(others)[:1024], inline=False)
        embed.set_footer(text="Use /progress for the full checklist · Promotions every Saturday after 12 PM Pacific")
        return embed

    async def progress_embed(self, g, data: LadderData, entry: RosterEntry, now=None) -> discord.Embed:
        now = now or utcnow()
        facts = await self.live_facts(data, entry, local_today(now))
        st = self._status(data, entry, facts, now)
        rank = data.rank_of(entry)
        title = f"📈 Progress: {entry.name}"
        if st.next_rank is None:
            return discord.Embed(title=title, description=f"**{rank_name(rank)}**\n\n{status_line(st)}", colour=ICE)
        lines = [f"**{rank_name(rank)}** → **{rank_name(st.next_rank)}** ({RANK_SUMMARY[st.next_rank]})", ""]
        lines += [f"{MARK[c.met]} {c.text}" for c in st.checks]
        if st.activity is not None:
            lines.append(f"{'⚠️' if st.activity.met is None else MARK[st.activity.met]} {st.activity.text}")
        lines += ["", status_line(st)]
        embed = discord.Embed(title=title, description="\n".join(lines), colour=ICE)
        r = data.ladder.get(entry_key(entry))
        imported = r["imported_at"][:10] if r is not None and r["imported_at"] else "never"
        embed.set_footer(text=f"Attendance and last seen: GuildOS import of {imported} · Promotions every Saturday after 12 PM Pacific")
        return embed


async def setup(bot):
    await bot.add_cog(Ladder(bot))
    await bot.add_cog(RankCommands(bot))
