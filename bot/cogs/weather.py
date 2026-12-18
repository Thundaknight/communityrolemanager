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
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from discord.ext import commands, tasks

from ..events import daily_time
from ..weather import (
    Stats, WatchCount, build_embed, day_temperature, build_lines, builtin_quips, emotes_in, gemini_quips, merge_quips,
    parse_promotion, reaction_emote, report_window, thresholds_of, top_emotes, utc_iso,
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


# What one message adds to each kind of watch that counts messages (voice is counted from the voice tracker).
MESSAGE_COUNTS = {"pictures": pictures_in, "videos": videos_in, "messages": lambda message: 1}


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


def is_voice(channel) -> bool:
    return getattr(channel, "type", None) == discord.ChannelType.voice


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
    # Voice channels' own text chat. Stage channels are left out.
    rooms += [(vc, None) for vc in getattr(guild, "voice_channels", []) if not is_hidden(vc)]
    return rooms


async def public_roles(bot, guild: discord.Guild) -> list:
    """@everyone and every guild's member role: a channel any of them can see counts as public."""
    roles = [guild.default_role]
    for row in await bot.db.list_guilds(guild.id):
        role = guild.get_role(row["member_role_id"]) if row["member_role_id"] else None
        if role is not None and role not in roles:
            roles.append(role)
    return roles


def is_public(channel, roles) -> bool:
    for role in roles:
        try:
            if channel.permissions_for(role).view_channel:
                return True
        except Exception:
            continue
    return False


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

    rooms = await list_rooms(guild, start)
    by_id = {room.id: room for room, _ in rooms}
    for w in await bot.db.list_watches(guild.id):
        target = lookup(guild, w["target_id"]) or by_id.get(w["target_id"])
        if target is None or is_hidden(target):
            log.warning("Weather Report: watched channel %s is gone or the bot can't see it", w["target_id"])
            continue
        stats.watches.append(WatchCount(w["kind"], w["target_id"], target.name, is_category(target)))

    excluded = await excluded_ids(bot, guild, settings)
    roles = await public_roles(bot, guild)
    me = guild.me
    per_channel: dict[int, int] = {}
    emotes: dict[str, int] = {}
    for room, parent in rooms:
        ids = room_ids(room, parent)
        counted = not (ids & excluded)
        top = parent or room
        # Public: @everyone or a guild's member role can see it, and it isn't a private thread. Threads and forum
        # posts count as channels of their own. A voice channel's chat only counts at all when it is public.
        public = (counted and is_public(top, roles)
                  and getattr(room, "type", None) != discord.ChannelType.private_thread)
        if is_voice(room):
            counted = public
        watches = [w for w in stats.watches if w.target_id in ids]
        if not (counted or watches) or not readable(room, me):
            continue
        if public:
            stats.channel_names[room.id] = room.name
        try:
            async for message in room.history(limit=None, after=start, before=end):
                if message.author.bot or message.is_system():
                    continue
                if counted:
                    stats.messages += 1
                    count_emotes(message, emotes)
                if public:
                    per_channel[room.id] = per_channel.get(room.id, 0) + 1
                    reactions = sum(r.count for r in message.reactions)
                    if reactions and (stats.top_message is None or reactions > stats.top_message[1]):
                        stats.top_message = (message.jump_url, reactions, room.id)
                for watch in watches:
                    if watch.combined:
                        got = {k: fn(message) for k, fn in MESSAGE_COUNTS.items() if k in watch.kinds}
                        for kind, n in got.items():
                            watch.parts[kind] = watch.parts.get(kind, 0) + n
                        # Messages when it counts them (an image or link is a message too), else what it does count
                        n = got["messages"] if "messages" in got else sum(got.values())
                    elif watch.kinds == ("voice",):
                        continue   # voice watches count time in voice, added below
                    else:
                        n = MESSAGE_COUNTS[watch.kind](message)
                    if n:
                        watch.count += n
                        watch.per_channel[room.id] = watch.per_channel.get(room.id, 0) + n
        except discord.HTTPException as exc:
            log.warning("Weather Report: couldn't read #%s: %s", room.name, exc)
    if per_channel:
        stats.busiest = max(per_channel.items(), key=lambda item: item[1])
    await add_voice_time(bot, guild, stats, start, end, excluded, roles)
    stats.livestreams = await count_livestreams(guild, settings, start, end)
    stats.emotes = top_emotes(emotes, (e.id for e in getattr(guild, "emojis", ())))
    stats.promotions, stats.rankup_note = await read_promotions(guild, settings, start, end)
    return stats


def count_emotes(message, tally: dict[str, int]) -> None:
    """Add every emoji typed in a message, and every reaction on it, to the tally (one per use)."""
    for emote in emotes_in(message.content):
        tally[emote] = tally.get(emote, 0) + 1
    for reaction in message.reactions:
        emote = reaction_emote(getattr(reaction, "emoji", None))
        if emote:
            tally[emote] = tally.get(emote, 0) + reaction.count


def component_text(component) -> str:
    """All text in a message component and its children (Discord's newer layout: containers, sections, text displays)."""
    parts = [component.content] if isinstance(getattr(component, "content", None), str) else []
    for child in getattr(component, "children", None) or ():
        parts.append(component_text(child))
    return "\n".join(p for p in parts if p)


def message_texts(message) -> list[str]:
    """The texts a rank-up announcement can be in: each embed's description, each top-level component's text (a rank-up
    bot using the newer layout has no embeds), and the plain message text."""
    texts = [embed.description for embed in getattr(message, "embeds", ()) if embed.description]
    texts += [t for t in (component_text(c) for c in getattr(message, "components", None) or ()) if t]
    if getattr(message, "content", None):
        texts.append(message.content)
    return texts


async def read_promotions(guild: discord.Guild, settings, start: datetime, end: datetime
                          ) -> tuple[list[tuple[int, str]], str]:
    """(who the rank-up bot promoted yesterday as (member id, label), a note on what was found). Only messages from the
    configured bot in the configured channel count. Someone promoted twice shows their latest rank; someone who has
    since left the server is left out. The note ("" when no bot or channel is set) says why a result is empty."""
    channel_id = settings.get("rankup_channel_id")
    bot_id = settings.get("rankup_bot_id")
    if not channel_id or not bot_id:
        return [], ""
    channel = lookup(guild, channel_id)
    if channel is None or is_hidden(channel) or not readable(channel, guild.me):
        log.warning("Weather Report: the rank-up channel %s is gone or the bot can't read it", channel_id)
        return [], "Rank-up channel: I can't find or read it."
    found: dict[int, str] = {}
    seen = from_bot = texts = 0
    others: dict[str, int] = {}    # other bots and webhooks posting there, so a wrong ID is easy to spot
    try:
        async for message in channel.history(limit=None, after=start, before=end):
            seen += 1
            # The bot's user id, or its application id (usually the same number, but not always).
            if bot_id not in (message.author.id, getattr(message, "application_id", None)):
                if message.author.bot or getattr(message, "webhook_id", None):
                    who = f"{message.author.name} ({message.author.id})"
                    others[who] = others.get(who, 0) + 1
                continue
            from_bot += 1
            for text in message_texts(message):
                texts += 1
                parsed = parse_promotion(text)
                if parsed:
                    found[parsed[0]] = parsed[1]
    except discord.HTTPException as exc:
        log.warning("Weather Report: couldn't read the rank-up channel: %s", exc)
    people = [(member_id, label) for member_id, label in found.items() if guild.get_member(member_id) is not None]
    note = (f"Rank-up channel: {seen} messages on {start:%b} {start.day}, {from_bot} from the rank-up bot "
            f"({texts} with text), {len(found)} promotions read, {len(people)} shown.")
    if others:
        note += " Other bots there: " + ", ".join(f"{who} x{n}" for who, n in others.items()) + "."
    log.info("Weather Report: %s", note)
    return people, note


async def count_livestreams(guild: discord.Guild, settings, start: datetime, end: datetime) -> int:
    """New messages in the live stream channel yesterday. Stream announcements usually come from a bot or webhook,
    so those count (only system messages don't). 0 when no channel is set or the bot can't read it."""
    channel_id = settings["livestream_channel_id"] if "livestream_channel_id" in settings.keys() else None
    channel = lookup(guild, channel_id) if channel_id else None
    if channel is None or is_hidden(channel) or not readable(channel, guild.me):
        if channel_id:
            log.warning("Weather Report: the live stream channel %s is gone or the bot can't read it", channel_id)
        return 0
    count = 0
    try:
        async for message in channel.history(limit=None, after=start, before=end):
            if not message.is_system():
                count += 1
    except discord.HTTPException as exc:
        log.warning("Weather Report: couldn't read the live stream channel: %s", exc)
    return count


async def add_voice_time(bot, guild, stats: Stats, start: datetime, end: datetime, excluded: set[int], roles) -> None:
    """Time people spent in voice yesterday, from the stays the voice tracker logged. The total, the people and the
    busiest voice channel only count public voice channels that aren't left out; watches count theirs anyway."""
    now = datetime.now(timezone.utc)
    per_voice: dict[int, float] = {}
    people: set[int] = set()
    watch_people: dict[int, set[int]] = {}
    for stay in await bot.db.voice_sessions_between(guild.id, utc_iso(start), utc_iso(end)):
        channel = guild.get_channel(stay["channel_id"])
        if channel is None or not is_voice(channel) or is_hidden(channel):
            continue
        began = max(datetime.fromisoformat(stay["started_at"]), start)
        ended = min(datetime.fromisoformat(stay["ended_at"]) if stay["ended_at"] else now, end)
        seconds = (ended - began).total_seconds()
        if seconds <= 0:
            continue
        ids = room_ids(channel, None)
        for watch in stats.watches:
            if watch.target_id in ids:
                watch.voice_seconds += int(seconds)
                watch_people.setdefault(id(watch), set()).add(stay["user_id"])
                if watch.kinds == ("voice",):   # its busiest channel is the one with the most time in voice
                    watch.per_channel[channel.id] = watch.per_channel.get(channel.id, 0) + int(seconds)
        if ids & excluded or not is_public(channel, roles):
            continue
        per_voice[channel.id] = per_voice.get(channel.id, 0) + seconds
        people.add(stay["user_id"])
        stats.channel_names[channel.id] = channel.name
    for watch in stats.watches:
        watch.voice_people = len(watch_people.get(id(watch), ()))
    stats.voice_seconds = int(sum(per_voice.values()))
    stats.voice_people = len(people)
    if per_voice:
        channel_id, seconds = max(per_voice.items(), key=lambda item: item[1])
        stats.voice_busiest = (channel_id, int(seconds))


async def make_report(bot, guild: discord.Guild, settings, now: Optional[datetime] = None, test: bool = False,
                      notes: Optional[list] = None) -> Optional[discord.Embed]:
    """Yesterday's report for a server, or None when there is nothing to report."""
    yesterday, start, end = report_window(now)
    thresholds = thresholds_of(settings)
    stats = await gather(bot, guild, settings, start, end)
    if notes is not None and stats.rankup_note:
        notes.append(stats.rankup_note)
    day_before = (yesterday - timedelta(days=1)).isoformat()
    previous = settings.get("last_temp") if settings.get("last_temp_date") == day_before else None
    lines = build_lines(stats, thresholds, previous)
    if not lines:
        return None
    temp = day_temperature(stats, thresholds)
    if temp is not None and not test:
        await bot.db.set_weather(guild.id, last_temp=temp, last_temp_date=yesterday.isoformat())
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
        if not test:
            cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=30)
            await self.bot.db.prune_voice(utc_iso(cutoff))   # stays are only needed for a day's report
        notes: list[str] = []
        embed = await make_report(self.bot, guild, settings, now=now, test=test, notes=notes)
        extra = ("\n" + "\n".join(notes)) if test and notes else ""
        if embed is None:
            if test:
                await channel.send("Weather Report test: nothing happened yesterday, so there would be no post today.",
                                   allowed_mentions=discord.AllowedMentions.none())
                return f"Nothing to report for yesterday. A note was posted in #{channel.name}.{extra}"
            return "Nothing to report for yesterday."
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        return f"Posted the report in #{channel.name}.{extra}"


async def setup(bot):
    await bot.add_cog(WeatherReport(bot))
