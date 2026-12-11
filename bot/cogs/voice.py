"""Voice time for the Weather Report: who is in which voice channel, and for how long.

Discord keeps no history of voice, so the bot logs stays as they happen (`voice_sessions`): a stay opens when someone
joins a voice channel and closes when they leave or move. Bots, stage channels and the server's AFK channel are not
logged. Which channels count (public, not left out) is decided when the report is made, not here.

A restart can't see who left while the bot was down, so every few minutes the open stays are marked as still going
(`last_seen`); on (re)connect a stay whose person is gone is closed at that time, and anyone already sitting in voice
gets a stay opened. The report only ever shows totals, never who was in voice.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import discord
from discord.ext import commands, tasks

log = logging.getLogger("rolebot")

HEARTBEAT_MINUTES = 5


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def trackable(channel) -> bool:
    """A voice channel worth logging: not a stage, not the AFK channel."""
    if channel is None or getattr(channel, "type", None) != discord.ChannelType.voice:
        return False
    afk = getattr(getattr(channel, "guild", None), "afk_channel", None)
    return afk is None or afk.id != channel.id


class VoiceTracker(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self) -> None:
        self.heartbeat.start()

    async def cog_unload(self) -> None:
        self.heartbeat.cancel()

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before, after) -> None:
        if member.bot or before.channel == after.channel:
            return   # mutes, deafens, streams: same channel, nothing to log
        at = now_iso()
        try:
            await self.bot.db.close_voice(member.guild.id, member.id, at)
            if trackable(after.channel):
                await self.bot.db.open_voice(member.guild.id, after.channel.id, member.id, at)
        except Exception:
            log.exception("Voice time: couldn't log a voice change in %s", member.guild.id)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in list(self.bot.guilds):
            try:
                await self.reconcile(guild)
            except Exception:
                log.exception("Voice time: couldn't catch up with voice in %s", guild.id)

    async def reconcile(self, guild: discord.Guild) -> None:
        """Match the open stays with who is actually in voice now (after a start or a reconnect)."""
        present = {m.id: vc.id for vc in guild.voice_channels if trackable(vc) for m in vc.members if not m.bot}
        for stay in await self.bot.db.open_voice_sessions(guild.id):
            if present.get(stay["user_id"]) == stay["channel_id"]:
                present.pop(stay["user_id"])               # still there: the stay carries on
            else:
                await self.bot.db.end_voice_session(stay["id"], stay["last_seen"])   # left while we weren't looking
        at = now_iso()
        for user_id, channel_id in present.items():
            await self.bot.db.open_voice(guild.id, channel_id, user_id, at)

    @tasks.loop(minutes=HEARTBEAT_MINUTES)
    async def heartbeat(self) -> None:
        try:
            await self.bot.db.touch_voice(now_iso())
        except Exception:
            log.exception("Voice time: heartbeat failed")

    @heartbeat.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(VoiceTracker(bot))
