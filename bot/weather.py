"""The daily Weather Report: yesterday's activity, written up as a snowy forecast.

Pure parts only (no Discord calls apart from building the embed), so they are easy to test: the day's time
window, the activity temperature, the report lines, the built-in flavour text (an opener, one quip about the
day and a sign-off), and the optional Gemini call that writes fresh ones. Gathering the numbers and posting live in `bot/cogs/weather.py`.

Gemini only ever sees counts, channel names, the date and any holiday. It writes the flavour text; every
number, name and link in the post comes from the bot. Whatever it sends back is cleaned (no mentions, no
links, no numbers, short lines), and if it fails in any way the built-in text is used instead.
"""
from __future__ import annotations

import json
import logging
import math
import os
import random
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Optional

import aiohttp
import discord

from .db import parse_kinds
from .events import event_zone

log = logging.getLogger("rolebot")

TITLE = "❄️ Arctic Academy Weather Station"
COLOUR = discord.Colour(0x7FD3F7)
DEFAULT_THRESHOLDS = (25, 100, 300, 750)
# One band below the first threshold, one between each pair, and one above the last. The busier the day, the
# warmer: each band's temperature slides from its low to its high as the messages climb through it.
CONDITIONS = ("Deep freeze", "Frigid", "Crisp", "Mild", "Thaw")
CONDITION_EMOJI = ("🥶", "❄️", "🌨️", "☁️", "☀️")
BAND_TEMPS = ((-35, -25), (-25, -15), (-15, -5), (-5, 2), (2, 5))   # °C at the start and end of each band
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEFAULT_MODEL = "gemini-3.5-flash-lite"
QUIP_MAX = 160
HOLIDAYS = {
    (1, 1): "New Year's Day", (2, 14): "Valentine's Day", (3, 17): "St. Patrick's Day", (7, 1): "Canada Day",
    (10, 31): "Halloween", (12, 21): "the winter solstice", (12, 24): "Christmas Eve", (12, 25): "Christmas Day",
    (12, 26): "Boxing Day", (12, 31): "New Year's Eve",
}


# ---- the day ------------------------------------------------------------------------------------
def report_window(now: Optional[datetime] = None) -> tuple[date, datetime, datetime]:
    """(yesterday's date, its start, its end) in the bot's time zone, for a report made `now`."""
    zone = event_zone()
    today = (now or datetime.now(timezone.utc)).astimezone(zone).date()
    yesterday = today - timedelta(days=1)
    start = datetime.combine(yesterday, time(0), tzinfo=zone)
    return yesterday, start, datetime.combine(today, time(0), tzinfo=zone)


def utc_iso(moment: datetime) -> str:
    """The database's time format (UTC, seconds), for comparing with stored times."""
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def ordinal(n: int) -> str:
    suffix = "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def long_date(day: date) -> str:
    """"Friday December 11th 2026"."""
    return f"{day:%A} {day:%B} {ordinal(day.day)} {day.year}"


# ---- the activity reading ------------------------------------------------------------------------
def parse_thresholds(text: Any) -> tuple[int, ...]:
    """Four rising whole numbers ("25,100,300,750"). Raises ValueError with a message for the user."""
    try:
        values = tuple(int(part) for part in str(text).replace(" ", "").split(","))
    except ValueError:
        raise ValueError("The activity thresholds must be whole numbers.")
    if len(values) != len(CONDITIONS) - 1:
        raise ValueError(f"Give exactly {len(CONDITIONS) - 1} activity thresholds.")
    if values[0] < 1 or any(b <= a for a, b in zip(values, values[1:])):
        raise ValueError("The activity thresholds must start at 1 or more and each be bigger than the one before.")
    return values


def thresholds_of(settings) -> tuple[int, ...]:
    try:
        return parse_thresholds(settings["thresholds"])
    except (ValueError, KeyError, TypeError):
        return DEFAULT_THRESHOLDS


def band_of(messages: int, thresholds: tuple[int, ...] = DEFAULT_THRESHOLDS) -> int:
    return sum(messages >= t for t in thresholds)


def reading(messages: int, thresholds: tuple[int, ...] = DEFAULT_THRESHOLDS) -> tuple[int, str, str]:
    """(temperature in °C, condition, emoji) for a day's message count: the busier, the warmer.
    0 messages reads -35°C. Within a band the temperature slides with the count; the top band (Thaw) climbs
    from +2°C at the last threshold to +5°C at twice it, and stops there."""
    band = band_of(messages, thresholds)
    low = 0 if band == 0 else thresholds[band - 1]
    high = thresholds[band] if band < len(thresholds) else 2 * thresholds[-1]
    share = min(1.0, (messages - low) / (high - low))
    cold, warm = BAND_TEMPS[band]
    temperature = math.floor(cold + share * (warm - cold) + 0.5)   # round half up (Python's round() is to even)
    return temperature, CONDITIONS[band], CONDITION_EMOJI[band]


# Voice warms the reading too: every five minutes someone spends in voice counts as one message.
VOICE_SECONDS_PER_MESSAGE = 300


def activity_units(messages: int, voice_seconds: int) -> int:
    return messages + voice_seconds // VOICE_SECONDS_PER_MESSAGE


def duration(seconds: int) -> str:
    """"9h 40m", "35m", "2h"; under a minute reads "under a minute"."""
    minutes = int(seconds) // 60
    if minutes < 1:
        return "under a minute"
    hours, minutes = divmod(minutes, 60)
    return " ".join(x for x in (f"{hours}h" if hours else "", f"{minutes}m" if minutes else "") if x)


def degrees(temperature: int) -> str:
    """"-3°C", "0°C", "+4°C"."""
    return f"{temperature:+d}°C" if temperature else "0°C"


# ---- yesterday's numbers -------------------------------------------------------------------------
@dataclass
class WatchCount:
    """One watched channel or category and what it counted yesterday."""
    kind: str                         # as stored: one of "pictures" (shown as images), "videos", "messages", "voice",
                                      # a comma separated set of them, or "all" (every kind)
    target_id: int
    name: str                         # the channel's or category's name
    is_category: bool = False
    count: int = 0                    # for "all": messages
    per_channel: dict[int, int] = field(default_factory=dict)   # for "all": messages per channel
    parts: dict[str, int] = field(default_factory=dict)         # "all" only: pictures, videos, messages
    voice_seconds: int = 0            # time spent in its voice channels ("voice" and "all" watches show it)
    voice_people: int = 0

    @property
    def kinds(self) -> tuple[str, ...]:
        return parse_kinds(self.kind)

    @property
    def combined(self) -> bool:
        """Counts more than one kind: shown as one line (or block row set) with a part per kind, like "all"."""
        return len(self.kinds) > 1

    @property
    def shows_voice(self) -> bool:
        return "voice" in self.kinds and self.voice_seconds >= 60

    @property
    def has_news(self) -> bool:
        return bool(self.count or self.shows_voice)

    @property
    def busiest(self) -> Optional[int]:
        """The channel or thread with the most, if exactly one has the most. For a watched channel only when one of
        its threads leads (naming the channel itself would say nothing)."""
        if not self.per_channel:
            return None
        top = max(self.per_channel.values())
        leaders = [cid for cid, n in self.per_channel.items() if n == top]
        if not top or len(leaders) != 1 or (not self.is_category and leaders[0] == self.target_id):
            return None
        return leaders[0]


@dataclass
class Stats:
    messages: int = 0                                   # every counted channel, people only
    busiest: Optional[tuple[int, int]] = None           # (channel id, messages)
    top_message: Optional[tuple[str, int, int]] = None  # (jump url, reactions, channel id)
    new_members: int = 0                                # joined the Discord server
    guild_joins: list[tuple[str, int]] = field(default_factory=list)          # (guild label, players)
    livestreams: int = 0                                # new messages in the live stream channel (only when one is set)
    watches: list[WatchCount] = field(default_factory=list)
    voice_seconds: int = 0                              # in public voice channels, people only
    voice_people: int = 0
    voice_busiest: Optional[tuple[int, int]] = None     # (voice channel id, seconds)
    channel_names: dict[int, str] = field(default_factory=dict)              # for Gemini; never mentions
    promotions: list[tuple[int, str]] = field(default_factory=list)          # (member id, new rank title)
    emotes: list[str] = field(default_factory=list)                          # the top emotes, most used first
    rankup_note: str = ""                                                    # what the rank-up read found, for the test report


# ---- promotions and emotes -----------------------------------------------------------------------
MAX_PROMOTIONS = 6      # names shown in the Promotions line; the rest become "and N more"
TOP_EMOTES = 3
_USER_MENTION = re.compile(r"<@!?(\d+)>")
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_RANK = re.compile(r"\bRank\s+(\d+)\b", re.I)


def parse_promotion(text: Any) -> Optional[tuple[int, str]]:
    """(member id, what to show after the name) from a rank-up bot's embed text, or None when it doesn't look like one.
    The player is the first @mention. The label is the rank's title when it has one (the first **bold** text on a line
    that also has a mention), otherwise the rank number from "Rank 23"; None when it has neither."""
    if not isinstance(text, str):
        return None
    mention = _USER_MENTION.search(text)
    if mention is None:
        return None
    title = ""
    for row in text.splitlines():
        if _USER_MENTION.search(row) and (bold := _BOLD.search(row)):
            title = clean(bold.group(1), 40)
            break
    if not title and (rank := _RANK.search(text)):
        title = rank.group(1)
    return (int(mention.group(1)), title) if title else None


VS16 = "\uFE0F"
_SKIN = "\U0001F3FB-\U0001F3FF"
# Standard emoji in messages. Symbols that also exist as plain text (✔ ❤ ▶ ™ ...) only count with the emoji
# marker (U+FE0F) after them, so a typed "→" or "™" is not an emoji; the BMP symbols that are always shown as
# emoji need no marker.
_BMP_ALWAYS = ("\u231A\u231B\u23E9-\u23EC\u23F0\u23F3\u25FD\u25FE\u2614\u2615\u2648-\u2653\u267F\u2693\u26A1"
               "\u26AA\u26AB\u26BD\u26BE\u26C4\u26C5\u26CE\u26D4\u26EA\u26F2\u26F3\u26F5\u26FA\u26FD\u2705"
               "\u270A\u270B\u2728\u274C\u274E\u2753-\u2755\u2757\u2795-\u2797\u27B0\u27BF\u2B1B\u2B1C"
               "\u2B50\u2B55")
_BMP_MARKED = ("\u00A9\u00AE\u203C\u2049\u2122\u2139\u2194-\u2199\u21A9\u21AA\u231A-\u23FF\u24C2\u25AA\u25AB"
               "\u25B6\u25C0\u25FB-\u25FE\u2600-\u27BF\u2934\u2935\u2B05-\u2B07\u2B1B\u2B1C\u2B50\u2B55"
               "\u3030\u303D\u3297\u3299")
_PART = (f"(?:[\U0001F300-\U0001FAFF\U0001F004\U0001F0CF\U0001F170\U0001F171\U0001F17E\U0001F17F\U0001F18E\U0001F191-\U0001F19A][{VS16}{_SKIN}]*|[{_BMP_ALWAYS}][{VS16}]?|[{_BMP_MARKED}]{VS16})")
EMOJI = re.compile(
    r"<a?:\w{2,32}:\d{15,21}>"                              # a custom server emoji
    r"|[\U0001F1E6-\U0001F1FF]{2}"                          # a flag
    rf"|[0-9#*]{VS16}?\u20E3"                                # a keycap
    rf"|{_PART}(?:\u200D{_PART})*"                           # one emoji, or several joined (family, profession, ...)
)
_CUSTOM_ID = re.compile(r"<a?:\w+:(\d+)>$")


def canonical_emote(text: str) -> str:
    """One spelling per emoji: a lone symbol always carries the emoji marker, so ❄ and ❄️ are the same emote."""
    return text + VS16 if len(text) == 1 and ord(text) < 0x10000 else text


def emotes_in(text: Any) -> list[str]:
    """Every emoji in a message's text, once per use."""
    return [canonical_emote(m) for m in EMOJI.findall(text)] if isinstance(text, str) else []


def reaction_emote(emoji: Any) -> Optional[str]:
    """A reaction's emoji in the same spelling as `emotes_in`: a str for a standard emoji, an object with an id and a
    name for a custom one."""
    if isinstance(emoji, str):
        return canonical_emote(emoji) if emoji else None
    emoji_id, name = getattr(emoji, "id", None), getattr(emoji, "name", None)
    if emoji_id and name:
        return f"<{'a' if getattr(emoji, 'animated', False) else ''}:{name}:{emoji_id}>"
    return None


def top_emotes(tally: dict[str, int], known_custom: Iterable[int], limit: int = TOP_EMOTES) -> list[str]:
    """The most used emotes, most first (a tie goes to the one seen first). A custom emoji only counts when it is one of
    this server's, since a deleted or foreign one shows up as plain ":name:" text."""
    known = set(known_custom)
    ranked = [(emote, n) for emote, n in tally.items()
              if not (m := _CUSTOM_ID.match(emote)) or int(m.group(1)) in known]
    ranked.sort(key=lambda item: -item[1])   # stable: the first seen stays first on a tie
    return [emote for emote, _ in ranked[:limit]]


def people(n: int) -> str:
    return f"{n} {'person' if n == 1 else 'people'}"


def plural(n: int, word: str, many: Optional[str] = None) -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


@dataclass
class Line:
    key: str      # unique in the report ("activity", "watch1", ...)
    text: str     # the fact, with the bot's own numbers and mentions
    count: int    # the number behind it; for "activity", the temperature band


WATCH_TEXT = {
    "pictures": ("📸", "new image", "new images"),
    "videos": ("🎬", "video shared", "videos shared"),
    "messages": ("💬", "message", "messages"),
}


ALL_TEXT = {
    "pictures": ("📸", "image", "images"),
    "videos": ("🎬", "video or link", "videos and links"),
    "messages": ("💬", "message", "messages"),
}


def watch_line(n: int, watch: WatchCount) -> Line:
    where = f"**{watch.name}**" if watch.is_category else f"<#{watch.target_id}>"
    if watch.combined:
        parts = [f"{emoji} **{watch.parts[k]}** {one if watch.parts[k] == 1 else many}"
                 for k, (emoji, one, many) in ALL_TEXT.items() if k in watch.kinds and watch.parts.get(k)]
        if watch.shows_voice:
            parts.append(f"🎙️ **{duration(watch.voice_seconds)}** in voice")
        text = f"❄️ {where}: " + " · ".join(parts)
    elif watch.kinds == ("voice",):
        text = f"🎙️ **{duration(watch.voice_seconds)}** in voice in {where} ({people(watch.voice_people)})"
    elif watch.count:
        emoji, one, many = WATCH_TEXT[watch.kind]
        text = f"{emoji} **{watch.count}** {one if watch.count == 1 else many} in {where}"
    else:
        text = f"🎙️ **{duration(watch.voice_seconds)}** in voice in {where}"
    if watch.busiest is not None:
        text += f" (most active: <#{watch.busiest}>)"
    return Line(f"watch{n}", text, watch.count)


INDENT = "\u2003└ "   # an em space: Discord drops ordinary leading spaces
_DECORATION = re.compile(r"[\u2500-\u257F\u2580-\u259F\u25AC\u25AD]+")   # box-drawing bars and blocks: ═══ ━━ ▬▬


def tidy_name(name: str) -> str:
    """A category name without the decorative bars Discord servers like ("📢═══ ICEFALL HALL ═══" -> "📢 ICEFALL HALL")."""
    return " ".join(_DECORATION.sub(" ", name).split()) or name


def heading(name: str) -> str:
    """The category's name in bold, after a 📂 unless the name starts with its own emoji or symbol."""
    name = tidy_name(name)
    return f"**{name}**" if not name[:1].isalnum() else f"📂 **{name}**"


def category_block(n: int, watches: list[WatchCount]) -> Line:
    """A watched category as a small block: its name, then one indented row per count, then its busiest channel.
    Several watches on the same category share one block."""
    counts: dict[str, int] = {}
    for watch in watches:
        found = watch.parts if watch.combined else {watch.kind: watch.count}
        for kind, value in found.items():
            counts.setdefault(kind, value)
    parts = [f"{emoji} **{counts[k]}** {one if counts[k] == 1 else many}"
             for k, (emoji, one, many) in ALL_TEXT.items() if counts.get(k)]
    voiced = next((w for w in watches if w.shows_voice), None)
    if voiced is not None:
        parts.append(f"🎙️ **{duration(voiced.voice_seconds)}** in voice ({people(voiced.voice_people)})")
    # The busiest channel by messages when a watch counts them, otherwise by whatever the first watch counts
    # (for a voice watch: time in voice).
    ranked = sorted(watches, key=lambda w: "messages" not in w.kinds)
    busiest = next((w.busiest for w in ranked if w.busiest is not None), None)
    rows = [heading(watches[0].name)] + [INDENT + part for part in parts]   # one indented row per count
    if busiest is not None:
        rows.append(f"{INDENT}most active: <#{busiest}>")
    return Line(f"watch{n}", "\n".join(rows), sum(counts.values()))


def day_temperature(stats: Stats, thresholds: tuple[int, ...] = DEFAULT_THRESHOLDS) -> Optional[int]:
    """The day's temperature in °C, or None on a day with no activity reading."""
    if not (stats.messages or stats.voice_seconds >= 60):
        return None
    return reading(activity_units(stats.messages, stats.voice_seconds), thresholds)[0]


def change_text(temp: int, previous: Optional[int]) -> str:
    """" (+3° from the day before)", or "" when there is no previous temperature to compare with."""
    if previous is None:
        return ""
    delta = temp - previous
    return " (same as the day before)" if delta == 0 else f" ({delta:+d}° from the day before)"


def build_lines(stats: Stats, thresholds: tuple[int, ...] = DEFAULT_THRESHOLDS, previous: Optional[int] = None
                ) -> list[Line]:
    """The report's lines, in order. Anything with nothing to report is left out. `previous` is the day before's
    temperature, when known."""
    lines: list[Line] = []
    units = activity_units(stats.messages, stats.voice_seconds)
    if stats.messages or stats.voice_seconds >= 60:
        temp, condition, emoji = reading(units, thresholds)
        what = " and ".join(x for x in (
            plural(stats.messages, "message") if stats.messages else "",
            f"{duration(stats.voice_seconds)} in voice" if stats.voice_seconds >= 60 else "") if x)
        lines.append(Line("activity", f"{emoji} **{degrees(temp)}, {condition}**{change_text(temp, previous)}: {what} across the Academy",
                          band_of(units, thresholds)))
    if stats.new_members:
        lines.append(Line("new_members", f"👋 **{stats.new_members}** new {'member' if stats.new_members == 1 else 'members'} "
                                         "joined the Discord", stats.new_members))
    if stats.voice_people and stats.voice_seconds >= 60:
        rows = [f"🎙️ **{stats.voice_people}** {'person' if stats.voice_people == 1 else 'people'} spent "
                f"**{duration(stats.voice_seconds)}** in voice"]
        if stats.voice_busiest:
            channel_id, seconds = stats.voice_busiest
            rows.append(f"{INDENT}busiest: <#{channel_id}> ({duration(seconds)})")
        lines.append(Line("voice", "\n".join(rows), stats.voice_people))
    if stats.guild_joins:
        total = sum(n for _, n in stats.guild_joins)
        where = ", ".join(f"{label} {n}" for label, n in stats.guild_joins)
        lines.append(Line("guild_joins", f"🎓 **{total}** {'player' if total == 1 else 'players'} officially joined a guild: "
                                         f"{where}", total))
    if stats.promotions:
        shown = stats.promotions[:MAX_PROMOTIONS]
        text = ", ".join(f"<@{member_id}> > {title}" for member_id, title in shown)
        if len(stats.promotions) > len(shown):
            text += f" and {len(stats.promotions) - len(shown)} more"
        lines.append(Line("promotions", f"🏅 **Promotions:** {text}", len(stats.promotions)))
    if stats.livestreams:
        lines.append(Line("livestreams", f"🔴 **{stats.livestreams}** live {'stream' if stats.livestreams == 1 else 'streams'}",
                          stats.livestreams))
    categories: dict[int, list[WatchCount]] = {}
    for watch in stats.watches:
        if watch.is_category:
            categories.setdefault(watch.target_id, []).append(watch)
    shown: set[int] = set()
    for n, watch in enumerate(stats.watches, 1):
        if not watch.is_category:
            if watch.has_news:
                lines.append(watch_line(n, watch))
        elif watch.target_id not in shown:
            shown.add(watch.target_id)
            group = [w for w in categories[watch.target_id] if w.has_news]
            if group:
                lines.append(category_block(n, group))
    if stats.busiest:
        channel_id, count = stats.busiest
        lines.append(Line("busiest", f"🔥 <#{channel_id}> was the busiest channel ({plural(count, 'message')})", count))
    if stats.emotes:
        lines.append(Line("emotes", f"🎭 **Top Emotes:** {''.join(stats.emotes)}", len(stats.emotes)))
    if stats.top_message:
        url, reactions, channel_id = stats.top_message
        lines.append(Line("top_message", f"🏆 Most reacted message ({plural(reactions, 'reaction')}) in <#{channel_id}>: "
                                         f"[jump to it]({url})", reactions))
    return lines


# ---- built-in flavour text -----------------------------------------------------------------------------
# One quip about the day, by temperature band (quietest first), picked at random but the same all day.
DAY_QUIPS: tuple[tuple[str, ...], ...] = (
    ("The Academy hibernated. Someone light a fire.", "Not a peep on the tundra. Even the penguins left."),
    ("A frosty, quiet day. Bundle up and say hello.", "Icicles forming on the keyboards."),
    ("A crisp, chatty day. Nice weather for it.", "Fresh tracks in the snow all over the server."),
    ("So much chatter the snow is melting.", "Warm enough to take the mittens off."),
    ("Sunscreen over snow boots today.", "Heatwave in the Arctic! The igloos are sweating."),
)
OPENERS = (
    "Good morning, Arctic Academy! Grab a hot cocoa.",
    "Rise and shine, frostlings! ☕",
    "The snowplows have cleared the roads. Good morning, Arctic Academy!",
    "Good morning, Arctic Academy! Bundle up.",
)
WEEKDAY_OPENERS = {
    0: "Monday. Cold. Inevitable. Good morning, Arctic Academy!",
    4: "It's Friday! The ice is thin and the vibes are thick. Good morning, Arctic Academy!",
}
SIGNOFFS = ("Stay frosty. ❄️", "Bundle up, it's a big day out there.", "Keep your boots dry. ❄️",
            "See you at the next snowfall.")


def builtin_quips(lines: list[Line], today: date) -> dict[str, str]:
    """{"opener", "summary", "signoff"}: the same day always gives the same picks."""
    rng = random.Random(today.toordinal())
    band = next((line.count for line in lines if line.key == "activity"), 0)
    opener = WEEKDAY_OPENERS.get(today.weekday()) or rng.choice(OPENERS)
    summary = rng.choice(DAY_QUIPS[min(band, len(DAY_QUIPS) - 1)])
    return {"opener": opener, "summary": summary, "signoff": rng.choice(SIGNOFFS)}


# ---- Gemini ---------------------------------------------------------------------------------------
_MENTION = re.compile(r"<[@#][!&]?\d+>|<a?:\w+:\d+>")
_URL = re.compile(r"(?:https?://|www\.)\S+", re.I)


def clean(text: Any, limit: int = QUIP_MAX) -> str:
    """Make AI text safe to post: one line, no mentions or links, no markdown tricks, capped length."""
    if not isinstance(text, str):
        return ""
    text = _URL.sub("", _MENTION.sub("", text))
    text = text.replace("@", "").replace("`", "").replace("*", "").replace("_", "").replace("|", "")
    text = text.replace("[", "").replace("]", "").replace("#", "")
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:-") + "…"
    return text


def facts_for_ai(lines: list[Line], stats: Stats, today: date,
                 thresholds: tuple[int, ...] = DEFAULT_THRESHOLDS) -> dict[str, Any]:
    """What Gemini is told: counts and channel names only. No usernames, no message text."""
    facts: dict[str, Any] = {}
    for line in lines:
        if line.key == "activity":
            temp, condition, _ = reading(activity_units(stats.messages, stats.voice_seconds), thresholds)
            facts["activity"] = {"messages": stats.messages, "voice_minutes": stats.voice_seconds // 60,
                                 "temperature_c": temp, "condition": condition,
                                 "scale": "the busier the day, the warmer; above 0°C is a rare, very busy day"}
        elif line.key == "busiest" and stats.busiest:
            facts["busiest"] = {"channel": stats.channel_names.get(stats.busiest[0], "a channel"), "messages": stats.busiest[1]}
        elif line.key == "top_message" and stats.top_message:
            facts["top_message"] = {"reactions": stats.top_message[1]}
        elif line.key == "emotes":
            continue
        elif line.key == "voice":
            facts["voice"] = {"people": stats.voice_people, "minutes": stats.voice_seconds // 60}
        elif line.key == "guild_joins":
            facts["guild_joins"] = {label: n for label, n in stats.guild_joins}
        elif line.key.startswith("watch"):
            watch = stats.watches[int(line.key.removeprefix("watch")) - 1]
            if watch.kinds == ("voice",):
                facts[line.key] = {"where": watch.name, "voice_minutes": watch.voice_seconds // 60,
                                   "people_in_voice": watch.voice_people}
            elif watch.combined:
                facts[line.key] = {"where": watch.name}
                for kind, label in (("pictures", "images"), ("videos", "videos_and_links"), ("messages", "messages")):
                    if kind in watch.kinds:
                        facts[line.key][label] = watch.parts.get(kind, 0)
                if "voice" in watch.kinds:
                    facts[line.key].update(voice_minutes=watch.voice_seconds // 60, people_in_voice=watch.voice_people)
            else:
                facts[line.key] = {"counts": {"pictures": "images posted", "videos": "videos and links shared",
                                              "messages": "messages"}[watch.kind],
                                   "where": watch.name, "count": watch.count}
        else:
            facts[line.key] = line.count
    holiday = HOLIDAYS.get((today.month, today.day))
    return {"today": long_date(today), "holiday_today": holiday, "facts": facts}


def prompt_for(lines: list[Line], stats: Stats, today: date, thresholds: tuple[int, ...] = DEFAULT_THRESHOLDS) -> str:
    return (
        "You write the flavour text for the 'Arctic Academy Weather Station', a daily morning post in a friendly "
        "gaming community's Discord. The community's theme is snow, frost and ice; the post is written as a "
        "cheerful winter weather report about yesterday's activity. The bot lists every number itself.\n"
        "Reply with JSON only, shaped {\"opener\": str, \"summary\": str, \"signoff\": str}.\n"
        "- opener: one sentence greeting 'Arctic Academy' for the morning; mention the holiday if there is one.\n"
        "- summary: one playful sentence under 140 characters about how the day felt overall, as winter weather. "
        "It must fit the activity reading: a quiet day is cold and still, a busy day is warm and lively.\n"
        "- signoff: a short closing line.\n"
        "- Use no digits or numbers at all, never invent facts, no names of people, no links, no @mentions, "
        "no hashtags.\n"
        "Yesterday's numbers:\n" + json.dumps(facts_for_ai(lines, stats, today, thresholds))
    )


def parse_ai(text: str) -> Optional[dict[str, str]]:
    """Gemini's cleaned opener, summary and sign-off, or None if the reply isn't usable. A part that is missing,
    empty or contains a number is left blank, so the built-in text is used for it."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    out = {}
    for key, limit in (("opener", 200), ("summary", QUIP_MAX), ("signoff", 120)):
        value = clean(data.get(key), limit)
        out[key] = "" if re.search(r"\d", value) else value
    return out if any(out.values()) else None


async def gemini_quips(lines: list[Line], stats: Stats, today: date, thresholds: tuple[int, ...] = DEFAULT_THRESHOLDS,
                       session: Optional[aiohttp.ClientSession] = None) -> Optional[dict[str, Any]]:
    """Fresh quips from Gemini, or None (no key, an error, a timeout or an unusable answer)."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key or not lines:
        return None
    model = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_MODEL
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt_for(lines, stats, today, thresholds)}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 1.0, "maxOutputTokens": 1024},
    }
    own = session is None
    http = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
    try:
        async with http.post(GEMINI_URL.format(model=model), json=body,
                             headers={"x-goog-api-key": key, "Content-Type": "application/json"}) as resp:
            if resp.status != 200:
                log.warning("Weather Report: Gemini answered HTTP %s, using the built-in quips", resp.status)
                return None
            data = await resp.json()
        text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
    except (aiohttp.ClientError, TimeoutError, KeyError, IndexError, TypeError, ValueError) as exc:
        log.warning("Weather Report: Gemini failed (%s), using the built-in quips", type(exc).__name__)
        return None
    finally:
        if own:
            await http.close()
    result = parse_ai(text)
    if result is None:
        log.warning("Weather Report: Gemini's answer wasn't usable, using the built-in quips")
    return result


def merge_quips(ai: Optional[dict[str, str]], fallback: dict[str, str]) -> dict[str, str]:
    """Gemini's text where it gave some, the built-in text everywhere else."""
    return {key: (ai or {}).get(key) or fallback[key] for key in ("opener", "summary", "signoff")}


# ---- the post ----------------------------------------------------------------------------------------
def build_embed(lines: list[Line], quips: dict[str, Any], today: date, yesterday: date, test: bool = False
                ) -> discord.Embed:
    parts = [quips["opener"], f"Today is **{long_date(today)}**, and here's what happened yesterday!", ""]
    for i, line in enumerate(lines):
        if i and line.key.startswith("watch") and not lines[i - 1].key.startswith("watch"):
            parts.append("")   # a blank line between the general facts and the watched channels
        parts.append(line.text)
    parts += ["", f"*{quips['summary']}*", "", quips["signoff"]]
    embed = discord.Embed(title=TITLE, description="\n".join(parts)[:4000], colour=COLOUR)
    footer = f"Report for {yesterday:%A}, {yesterday:%B} {yesterday.day}"
    embed.set_footer(text=footer + (" · test, posted on request" if test else ""))
    return embed
