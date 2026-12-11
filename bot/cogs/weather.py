"""The daily Weather Report: gathers yesterday's numbers and posts them at WEATHER_REPORT_TIME (08:30 Pacific).

Messages are read from Discord when the report is made; nothing about them is stored. Only channels everyone
can see count towards the activity reading, the busiest channel and the most reacted message, so staff
channels never show up in a public post. The Glacial Garden and videos channels are counted wherever they are.
Settings are on the web page's Settings > Weather Report tab.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Optional

import discord
from discord.ext import commands, tasks

from ..events import daily_time
from ..weather import (
    Stats, build_embed, build_lines, builtin_quips, gemini_quips, merge_quips, report_window, thresholds_of, utc_iso,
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


async def gather(bot, guild: discord.Guild, settings, start: datetime, end: datetime) -> Stats:
    stats = Stats(garden_channel=settings["garden_channel_id"], videos_channel=settings["videos_channel_id"])
    stats.new_members = sum(1 for m in guild.members if not m.bot and m.joined_at and start <= m.joined_at < end)
    for r in await bot.db.new_guild_members(guild.id, utc_iso(start), utc_iso(end)):
        stats.guild_joins.append((f"{r['name']} ({r['game_name']})", r["joined"]))
    # The roster check runs this morning (08:00) and compares with yesterday morning's roster.
    for r in await bot.db.list_roster_changes(guild.id, end.date().isoformat()):
        stats.roster.append((f"{r['name']} ({r['game_name']})", r["arrivals"], r["departures"]))

    me, everyone = guild.me, guild.default_role
    per_channel: dict[int, int] = {}
    for channel in guild.text_channels:
        public = channel.permissions_for(everyone).view_channel
        special = channel.id in (stats.garden_channel, stats.videos_channel)
        if not (public or special):
            continue
        mine = channel.permissions_for(me)
        if not (mine.view_channel and mine.read_message_history):
            continue
        stats.channel_names[channel.id] = channel.name
        try:
            async for message in channel.history(limit=None, after=start, before=end):
                if message.author.bot or message.is_system():
                    continue
                if public:
                    stats.messages += 1
                    per_channel[channel.id] = per_channel.get(channel.id, 0) + 1
                    reactions = sum(r.count for r in message.reactions)
                    if reactions and (stats.top_message is None or reactions > stats.top_message[1]):
                        stats.top_message = (message.jump_url, reactions, channel.id)
                if channel.id == stats.garden_channel:
                    stats.pictures += pictures_in(message)
                if channel.id == stats.videos_channel:
                    stats.videos += videos_in(message)
        except discord.HTTPException as exc:
            log.warning("Weather Report: couldn't read #%s: %s", channel.name, exc)
    if per_channel:
        busiest = max(per_channel.items(), key=lambda item: item[1])
        stats.busiest = busiest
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
            log.warning("Weather Report: the Message Content intent is off, so pictures and videos can't be counted")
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
