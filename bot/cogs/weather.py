"""The daily Weather Report: gathers yesterday's numbers and posts them at WEATHER_REPORT_TIME (08:30 Pacific).

Messages are read from Discord when the report is made; nothing about them is stored. Every text channel, thread
and forum post the bot can read counts towards the activity reading (each thread or post as a channel of its own), except each guild's officer and applications channels, the audit
log channel and anything on the Settings page's exclude list. The busiest channel and most reacted message only
come from channels everyone can see, so a staff channel is never named in a public post. Watched channels and
categories (images, videos and links, or messages) are counted wherever they are.
Settings are on the web page's Settings > Weather Report tab.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Optional

import discord
from discord.ext import commands, tasks

from ..events import daily_time
from ..weather import (
    Stats, WatchCount, build_embed, build_lines, builtin_quips, gemini_quips, merge_quips, report_window,
    thresholds_of, utc_iso,
)

log = logging.getLogger("rolebot")

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".bmp")
VIDEO_EXT = (".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v")
LINK = re.compile(r"https?://\S+", re.I)


def pictures_in(message) -> int:
    return sum(1 for a in message.attachments
               if (a.content_type or "").startswith("image/") or a.filename.lower().endswith(IMAGE_EXT))


def videos_in(message) -> int:
    """Links (YouTube, Spotify, anything) plus uploaded video files."""
    files = sum(1 for a in message.attachments
                if (a.content_type or "").startswith("video/") or a.filename.lower().endswith(VIDEO_EXT))
    return len(LINK.findall(message.content or "")) + files


OBFUSCATED = 1 << 17   # Discord's CHANNEL_OBFUSCATED flag; older discord.py versions don't name it


HIDDEN_NAME = "___hidden___"


def hidden_reason(channel) -> str:
    """Why a hidden channel counts as hidden, for the Settings page: Discord withholding it, or only the bot's own
    permission check (a channel Discord still names in full)."""
    if (getattr(getattr(channel, "flags", None), "value", 0) & OBFUSCATED
            or getattr(channel, "name", None) == HIDDEN_NAME):
        return "Discord hides it from the bot"
    return "the bot's permissions don't allow viewing"


def is_hidden(channel) -> bool:
    """A channel, category or forum the bot can't see. Since November 2026 Discord still lists those to bots, named
    "___hidden___", with the CHANNEL_OBFUSCATED flag and permissions reduced to "@everyone can't view".
    discord.py 2.7 drops the flags of text channels and categories, so the name and the bot's own permissions are
    checked too; any one of the three is enough."""
    if getattr(getattr(channel, "flags", None), "value", 0) & OBFUSCATED:
        return True
    if getattr(channel, "name", None) == HIDDEN_NAME:
        return True
    me = getattr(getattr(channel, "guild", None), "me", None)
    if me is None or not hasattr(channel, "permissions_for"):
        return False
    try:
        return not channel.permissions_for(me).view_channel
    except Exception:   # a half-built object; don't hide what we can't judge
        return False


def is_category(channel) -> bool:
    return getattr(channel, "type", None) == discord.ChannelType.category


THREAD_TYPES = (discord.ChannelType.public_thread, discord.ChannelType.private_thread, discord.ChannelType.news_thread)


def is_forum(channel) -> bool:
    return getattr(channel, "type", None) == discord.ChannelType.forum


def is_thread(channel) -> bool:
    return getattr(channel, "type", None) in THREAD_TYPES


def lookup(guild, target_id: int):
    """A channel, category, forum or (open) thread by id."""
    get = getattr(guild, "get_channel_or_thread", None) or guild.get_channel
    return get(target_id)


def room_ids(room, parent) -> set[int]:
    """The ids a watch or exclusion can name to cover this channel or thread: itself, its channel or forum,
    and that one's category."""
    top = parent or room
    return {room.id, top.id, getattr(top, "category_id", None)} - {None}


def readable(channel, me) -> bool:
    perms = channel.permissions_for(me)
    return bool(perms.view_channel and perms.read_message_history)


async def list_rooms(guild: discord.Guild, start: datetime) -> list[tuple]:
    """Every place people talk that the bot can see, as (channel or thread, its parent or None): text channels,
    their threads, and forum posts (threads of a forum). Threads that archived since `start` are looked up too,
    so a thread that was busy yesterday and went quiet overnight still counts."""
    parents = [c for c in list(guild.text_channels) + list(getattr(guild, "forums", [])) if not is_hidden(c)]
    open_threads = list(getattr(guild, "threads", []))
    rooms: list[tuple] = []
    for parent in parents:
        if not is_forum(parent):
            rooms.append((parent, None))
        threads = {t.id: t for t in open_threads if t.parent_id == parent.id and not is_hidden(t)}
        if readable(parent, guild.me):
            # Private threads can only be listed with Manage Threads; forums have no private posts.
            kinds = [{}] if is_forum(parent) else [{"private": False}] + (
                [{"private": True}] if getattr(parent.permissions_for(guild.me), "manage_threads", False) else [])
            for kind in kinds:
                try:
                    async for thread in parent.archived_threads(limit=None, **kind):
                        stamp = getattr(thread, "archive_timestamp", None)
                        if stamp is not None and stamp < start:
                            break   # newest first: everything after this archived before yesterday
                        threads.setdefault(thread.id, thread)
                except discord.HTTPException as exc:
                    log.warning("Weather Report: couldn't list archived threads in #%s: %s", parent.name, exc)
        rooms += [(thread, parent) for thread in threads.values()]
    return rooms


async def excluded_ids(bot, guild: discord.Guild, settings) -> set[int]:
    """Left out of the overall count: officer and applications channels, the audit log and the exclude list
    (channels, threads, forums or categories; a channel, forum or category takes its threads with it)."""
    out: set[int] = set(parse_ids(settings["excluded"]))
    for row in await bot.db.list_guilds(guild.id):
        out |= {row["officer_channel_id"], row["applications_channel_id"]}
    out.add((await bot.db.get_settings(guild.id))["audit_channel_id"])
    out.discard(None)
    return out


def parse_ids(text) -> list[int]:
    try:
        return [int(x) for x in json.loads(text or "[]")]
    except (ValueError, TypeError):
        return []


async def gather(bot, guild: discord.Guild, settings, start: datetime, end: datetime) -> Stats:
    stats = Stats()
    stats.new_members = sum(1 for m in guild.members
                            if not m.bot and getattr(m, "joined_at", None) and start <= m.joined_at < end)
    for r in await bot.db.new_guild_members(guild.id, utc_iso(start), utc_iso(end)):
        stats.guild_joins.append((f"{r['name']} ({r['game_name']})", r["joined"]))
    # The roster check runs this morning (08:00) and compares with yesterday morning's roster.
    for r in await bot.db.list_roster_changes(guild.id, end.date().isoformat()):
        stats.roster.append((f"{r['name']} ({r['game_name']})", r["arrivals"], r["departures"]))

    rooms = await list_rooms(guild, start)
    by_id = {room.id: room for room, _ in rooms}
    for w in await bot.db.list_watches(guild.id):
        target = lookup(guild, w["target_id"]) or by_id.get(w["target_id"])
        if target is None or is_hidden(target):
            log.warning("Weather Report: watched channel %s is gone or the bot can't see it", w["target_id"])
            continue
        stats.watches.append(WatchCount(w["kind"], w["target_id"], target.name, is_category(target)))

    excluded = await excluded_ids(bot, guild, settings)
    me, everyone = guild.me, guild.default_role
    per_channel: dict[int, int] = {}
    for room, parent in rooms:
        ids = room_ids(room, parent)
        counted = not (ids & excluded)
        watches = [w for w in stats.watches if w.target_id in ids]
        if not (counted or watches) or not readable(room, me):
            continue
        # Threads and forum posts count as channels of their own. One is public when its channel is and it isn't
        # a private thread.
        top = parent or room
        public = (counted and top.permissions_for(everyone).view_channel
                  and getattr(room, "type", None) != discord.ChannelType.private_thread)
        if public:
            stats.channel_names[room.id] = room.name
        try:
            async for message in room.history(limit=None, after=start, before=end):
                if message.author.bot or message.is_system():
                    continue
                if counted:
                    stats.messages += 1
                if public:
                    per_channel[room.id] = per_channel.get(room.id, 0) + 1
                    reactions = sum(r.count for r in message.reactions)
                    if reactions and (stats.top_message is None or reactions > stats.top_message[1]):
                        stats.top_message = (message.jump_url, reactions, room.id)
                for watch in watches:
                    if watch.kind == "all":
                        for kind, n in (("pictures", pictures_in(message)), ("videos", videos_in(message)), ("messages", 1)):
                            watch.parts[kind] = watch.parts.get(kind, 0) + n
                    n = {"pictures": pictures_in, "videos": videos_in}.get(watch.kind, lambda m: 1)(message)
                    if n:
                        watch.count += n
                        watch.per_channel[room.id] = watch.per_channel.get(room.id, 0) + n
        except discord.HTTPException as exc:
            log.warning("Weather Report: couldn't read #%s: %s", room.name, exc)
    if per_channel:
        stats.busiest = max(per_channel.items(), key=lambda item: item[1])
    return stats


async def make_report(bot, guild: discord.Guild, settings, now: Optional[datetime] = None, test: bool = False
                      ) -> Optional[discord.Embed]:
    """Yesterday's report for a server, or None when there is nothing to report."""
    yesterday, start, end = report_window(now)
    thresholds = thresholds_of(settings)
    stats = await gather(bot, guild, settings, start, end)
    lines = build_lines(stats, thresholds)
    if not lines:
        return None
    today = end.date()
    quips = builtin_quips(lines, today)
    if settings["ai_quips"]:
        quips = merge_quips(await gemini_quips(lines, stats, today, thresholds), quips)
    return build_embed(lines, quips, today, yesterday, test=test)


def can_post(channel) -> bool:
    perms = channel.permissions_for(channel.guild.me)
    return perms.view_channel and perms.send_messages and perms.embed_links


class WeatherReport(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self) -> None:
        self.daily.start()

    async def cog_unload(self) -> None:
        self.daily.cancel()

    @tasks.loop(time=daily_time("WEATHER_REPORT_TIME", "08:30"))
    async def daily(self) -> None:
        if not self.bot.intents.message_content:
            log.warning("Weather Report: the Message Content intent is off, so images and links can't be counted")
        for guild in list(self.bot.guilds):
            try:
                await self.post(guild)
            except Exception:
                log.exception("Weather Report failed in server %s", guild.id)

    @daily.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def post(self, guild: discord.Guild, test: bool = False, now: Optional[datetime] = None) -> str:
        """Post yesterday's report: to the report channel, or with `test` to the audit log channel.
        Returns what happened, for the web page."""
        settings = await self.bot.db.get_weather(guild.id)
        if test:
            channel_id = (await self.bot.db.get_settings(guild.id))["audit_channel_id"]
            if channel_id is None:
                return "Set an audit log channel first: the test report is posted there."
        else:
            if not settings["enabled"]:
                return "The Weather Report is off."
            channel_id = settings["channel_id"]
            if channel_id is None:
                log.warning("Weather Report is on in %s but has no channel", guild.id)
                return "The Weather Report has no channel."
        channel = guild.get_channel(channel_id)
        if channel is None or not can_post(channel):
            log.warning("Weather Report: can't post in channel %s of %s", channel_id, guild.id)
            return "I can't post in that channel. I need View Channel, Send Messages and Embed Links there."
        embed = await make_report(self.bot, guild, settings, now=now, test=test)
        if embed is None:
            if test:
                await channel.send("Weather Report test: nothing happened yesterday, so there would be no post today.",
                                   allowed_mentions=discord.AllowedMentions.none())
                return f"Nothing to report for yesterday. A note was posted in #{channel.name}."
            return "Nothing to report for yesterday."
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        return f"Posted the report in #{channel.name}."


async def setup(bot):
    await bot.add_cog(WeatherReport(bot))
