"""The daily Weather Report: yesterday's activity, written up as a snowy forecast.

Pure parts only (no Discord calls apart from building the embed), so they are easy to test: the day's time
window, the activity temperature, the report lines, the built-in quips, and the optional Gemini call that
writes fresh quips. Gathering the numbers and posting live in `bot/cogs/weather.py`.

Gemini only ever sees counts, channel names, the date and any holiday. It writes the flavour text; every
number, name and link in the post comes from the bot. Whatever it sends back is cleaned (no mentions, no
links, short lines), and if it fails in any way the built-in quips are used instead.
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
from typing import Any, Optional

import aiohttp
import discord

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


def degrees(temperature: int) -> str:
    """"-3°C", "0°C", "+4°C"."""
    return f"{temperature:+d}°C" if temperature else "0°C"


# ---- yesterday's numbers -------------------------------------------------------------------------
@dataclass
class WatchCount:
    """One watched channel or category and what it counted yesterday."""
    kind: str                         # "pictures", "videos" or "messages"
    target_id: int
    name: str                         # the channel's or category's name
    is_category: bool = False
    count: int = 0
    per_channel: dict[int, int] = field(default_factory=dict)

    @property
    def busiest(self) -> Optional[int]:
        """The category's channel with the most, if exactly one has the most."""
        if not self.is_category or not self.per_channel:
            return None
        top = max(self.per_channel.values())
        leaders = [cid for cid, n in self.per_channel.items() if n == top]
        return leaders[0] if top and len(leaders) == 1 else None


@dataclass
class Stats:
    messages: int = 0                                   # every counted channel, people only
    busiest: Optional[tuple[int, int]] = None           # (channel id, messages)
    top_message: Optional[tuple[str, int, int]] = None  # (jump url, reactions, channel id)
    new_members: int = 0                                # joined the Discord server
    guild_joins: list[tuple[str, int]] = field(default_factory=list)          # (guild label, players)
    roster: list[tuple[str, int, int]] = field(default_factory=list)          # (guild label, joined, left)
    watches: list[WatchCount] = field(default_factory=list)
    channel_names: dict[int, str] = field(default_factory=dict)              # for Gemini; never mentions


def plural(n: int, word: str, many: Optional[str] = None) -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


@dataclass
class Line:
    key: str                     # unique in the report; Gemini's quip key
    text: str                    # the fact, with the bot's own numbers and mentions
    count: int                   # for picking a quip that fits the size of the number
    quip_kind: Optional[str] = None   # which built-in quips fit, when not the key itself (watches)


WATCH_TEXT = {
    "pictures": ("📸", "new picture", "new pictures"),
    "videos": ("🎬", "video shared", "videos shared"),
    "messages": ("💬", "message", "messages"),
}


def watch_line(n: int, watch: WatchCount) -> Line:
    emoji, one, many = WATCH_TEXT[watch.kind]
    where = f"**{watch.name}**" if watch.is_category else f"<#{watch.target_id}>"
    text = f"{emoji} **{watch.count}** {one if watch.count == 1 else many} in {where}"
    if watch.busiest is not None:
        text += f" (most in <#{watch.busiest}>)"
    return Line(f"watch{n}", text, watch.count, quip_kind=watch.kind)


def build_lines(stats: Stats, thresholds: tuple[int, ...] = DEFAULT_THRESHOLDS) -> list[Line]:
    """The report's lines, in order. Anything with nothing to report is left out."""
    lines: list[Line] = []
    if stats.messages:
        temp, condition, emoji = reading(stats.messages, thresholds)
        lines.append(Line("activity", f"{emoji} **{degrees(temp)}, {condition}**: {plural(stats.messages, 'message')} "
                                      "across the Academy", band_of(stats.messages, thresholds)))
    if stats.new_members:
        lines.append(Line("new_members", f"👋 **{stats.new_members}** new {'member' if stats.new_members == 1 else 'members'} "
                                         "joined the Discord", stats.new_members))
    if stats.guild_joins:
        total = sum(n for _, n in stats.guild_joins)
        where = ", ".join(f"{label} {n}" for label, n in stats.guild_joins)
        lines.append(Line("guild_joins", f"🎓 **{total}** {'player' if total == 1 else 'players'} officially joined a guild: "
                                         f"{where}", total))
    if stats.roster:
        parts = []
        for label, joined, left in stats.roster:
            change = " / ".join(x for x in (f"+{joined}" if joined else "", f"−{left}" if left else "") if x)
            parts.append(f"{label} {change}")
        total = sum(j + l for _, j, l in stats.roster)
        lines.append(Line("roster", "🧭 In-game roster changes: " + ", ".join(parts), total))
    for n, watch in enumerate(stats.watches, 1):
        if watch.count:
            lines.append(watch_line(n, watch))
    if stats.busiest:
        channel_id, count = stats.busiest
        lines.append(Line("busiest", f"🔥 <#{channel_id}> was the busiest channel ({plural(count, 'message')})", count))
    if stats.top_message:
        url, reactions, channel_id = stats.top_message
        lines.append(Line("top_message", f"🏆 Most reacted message ({plural(reactions, 'reaction')}) in <#{channel_id}>: "
                                         f"[jump to it]({url})", reactions))
    return lines


# ---- built-in quips --------------------------------------------------------------------------------
# Each list: (smallest count it fits, text). The pick is random among those that fit, seeded by the date.
# The activity quips go by band (its Line.count), one list per condition, quietest first.
ACTIVITY_QUIPS: tuple[tuple[str, ...], ...] = (
    ("The Academy hibernated. Someone light a fire.", "Not a peep on the tundra. Even the penguins left."),
    ("A frosty, quiet day. Bundle up and say hello.", "Icicles forming on the keyboards."),
    ("A crisp, chatty day. Nice weather for it.", "Fresh tracks in the snow all over the server."),
    ("So much chatter the snow is melting.", "Warm enough to take the mittens off."),
    ("Sunscreen over snow boots today.", "Heatwave in the Arctic! The igloos are sweating."),
)
QUIPS: dict[str, list[tuple[int, str]]] = {
    "new_members": [
        (1, "Someone lend them a scarf."), (1, "Fresh footprints at the Academy gates."),
        (5, "The igloo is getting crowded!"), (5, "A whole sled-load of newcomers."),
    ],
    "guild_joins": [
        (1, "New frost badges handed out."), (1, "Welcome to the ranks, recruits."),
        (5, "Enrolment is booming this season."),
    ],
    "roster": [
        (1, "The snow drifts shift a little in game."), (1, "Some footprints in, some footprints out."),
    ],
    "pictures": [
        (1, "A new frost-flower for the gallery."), (1, "Fresh snapshots for the gallery."),
        (5, "The garden is in full winter bloom."),
    ],
    "videos": [
        (1, "Put the kettle on and give them a listen."), (1, "Your watch-later list is shivering."),
        (5, "Enough to see you through a whole snowstorm."),
    ],
    "messages": [
        (1, "A few footprints in the fresh snow."), (1, "Somebody kept the fire going."),
        (50, "A busy little igloo."), (50, "The snowball fight is still going."),
    ],
    "busiest": [
        (0, "The warmest spot in the Arctic."), (0, "Everyone huddled around the fire there."),
    ],
    "top_message": [
        (0, "This one froze the crowd."), (0, "Yesterday's coolest take."),
    ],
}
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


def builtin_quips(lines: list[Line], today: date) -> dict[str, Any]:
    rng = random.Random(today.toordinal())   # the same day always gives the same picks
    quips = {}
    for line in lines:
        if line.key == "activity":
            fitting = list(ACTIVITY_QUIPS[min(line.count, len(ACTIVITY_QUIPS) - 1)])
        else:
            fitting = [text for least, text in QUIPS.get(line.quip_kind or line.key, []) if line.count >= least]
        if fitting:
            quips[line.key] = rng.choice(fitting)
    opener = WEEKDAY_OPENERS.get(today.weekday()) or rng.choice(OPENERS)
    return {"opener": opener, "signoff": rng.choice(SIGNOFFS), "quips": quips}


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
            temp, condition, _ = reading(stats.messages, thresholds)
            facts["activity"] = {"messages": stats.messages, "temperature_c": temp, "condition": condition,
                                 "scale": "the busier the day, the warmer; above 0°C is a rare, very busy day"}
        elif line.key == "busiest" and stats.busiest:
            facts["busiest"] = {"channel": stats.channel_names.get(stats.busiest[0], "a channel"), "messages": stats.busiest[1]}
        elif line.key == "top_message" and stats.top_message:
            facts["top_message"] = {"reactions": stats.top_message[1]}
        elif line.key == "guild_joins":
            facts["guild_joins"] = {label: n for label, n in stats.guild_joins}
        elif line.key == "roster":
            facts["roster"] = {label: {"joined": j, "left": l} for label, j, l in stats.roster}
        elif line.quip_kind is not None:
            watch = stats.watches[int(line.key.removeprefix("watch")) - 1]
            facts[line.key] = {"counts": {"pictures": "pictures posted", "videos": "videos and links shared",
                                          "messages": "messages"}[watch.kind],
                               "where": watch.name, "count": watch.count}
        else:
            facts[line.key] = line.count
    holiday = HOLIDAYS.get((today.month, today.day))
    return {"today": long_date(today), "holiday_today": holiday, "facts": facts}


def prompt_for(lines: list[Line], stats: Stats, today: date, thresholds: tuple[int, ...] = DEFAULT_THRESHOLDS) -> str:
    keys = ", ".join(line.key for line in lines)
    return (
        "You write the flavour text for the 'Arctic Academy Weather Station', a daily morning post in a friendly "
        "gaming community's Discord. The community's theme is snow, frost and ice; the post is written as a "
        "cheerful winter weather report about yesterday's activity.\n"
        "Reply with JSON only, shaped {\"opener\": str, \"signoff\": str, \"quips\": {key: str}}.\n"
        f"- quips: exactly one per key, for these keys: {keys}. Each under 120 characters, playful, on theme, "
        "and it must fit the size of the number (small numbers get gentle quips, big numbers get excited ones).\n"
        "- opener: one sentence greeting 'Arctic Academy' for the morning; mention the holiday if there is one.\n"
        "- signoff: a short closing line.\n"
        "- Never repeat the numbers, never invent facts, no names of people, no links, no @mentions, no hashtags.\n"
        "Yesterday's numbers:\n" + json.dumps(facts_for_ai(lines, stats, today, thresholds))
    )


def parse_ai(text: str, lines: list[Line]) -> Optional[dict[str, Any]]:
    """The cleaned quips from Gemini's reply, or None if it isn't usable. Keys it skipped fall back later."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("quips"), dict):
        return None
    quips = {}
    for line in lines:
        quip = clean(data["quips"].get(line.key))
        if quip:
            quips[line.key] = quip
    return {"opener": clean(data.get("opener"), 200), "signoff": clean(data.get("signoff"), 120), "quips": quips}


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
    result = parse_ai(text, lines)
    if result is None:
        log.warning("Weather Report: Gemini's answer wasn't usable, using the built-in quips")
    return result


def merge_quips(ai: Optional[dict[str, Any]], fallback: dict[str, Any]) -> dict[str, Any]:
    """Gemini's text where it gave some, the built-in text everywhere else."""
    if not ai:
        return fallback
    return {
        "opener": ai.get("opener") or fallback["opener"],
        "signoff": ai.get("signoff") or fallback["signoff"],
        "quips": {**fallback["quips"], **ai.get("quips", {})},
    }


# ---- the post ----------------------------------------------------------------------------------------
def build_embed(lines: list[Line], quips: dict[str, Any], today: date, yesterday: date, test: bool = False
                ) -> discord.Embed:
    parts = [quips["opener"], f"Today is **{long_date(today)}**, and here's what happened yesterday!", ""]
    for line in lines:
        parts.append(line.text)
        if quips["quips"].get(line.key):
            parts.append(f"*{quips['quips'][line.key]}*")
    parts += ["", quips["signoff"]]
    embed = discord.Embed(title=TITLE, description="\n".join(parts)[:4000], colour=COLOUR)
    footer = f"Report for {yesterday:%A}, {yesterday:%B} {yesterday.day}"
    embed.set_footer(text=footer + (" · test, posted on request" if test else ""))
    return embed
