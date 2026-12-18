# Arctic Academy Weather Station — the daily Weather Report

Every morning the bot posts a snowy "weather report" of **yesterday** in a channel you choose (usually #general-chat). It is an icy-blue embed titled **❄️ Arctic Academy Weather Station**.

- **When:** `WEATHER_REPORT_TIME`, default **08:30 Pacific** (`America/Vancouver`, from `EVENT_TIMEZONE`).
- **What day:** yesterday, midnight to midnight Pacific.
- **Default state:** **off** until someone turns it on in the web Settings page.
- **Pings:** none. The post never mentions anyone.
- **Empty days:** a line with nothing to report is left out. If every line is empty, nothing is posted.

Code: `bot/weather.py` (pure logic: reading, lines, quips, Gemini, embed) and `bot/cogs/weather.py` (gathering numbers from Discord and posting). Voice time comes from `bot/cogs/voice.py`.

---

## 1. What the post looks like

```
<opener>
Today is **Saturday December 12th 2026**, and here's what happened yesterday!

🌨️ **-8°C, Crisp**: 140 messages and 9h 40m in voice across the Academy
👋 **3** new members joined the Discord
🎙️ **12** people spent **9h 40m** in voice
   └ busiest: #voice-lounge (4h 10m)
🎓 **2** players officially joined a guild: Frostbite (SWGOH) 2
🏅 **Promotions:** @Joshuamaximus > Tundra Thief, @Frost Forever > 23
🔴 **1** live stream
📂 **Glacial Garden**
   └ 📸 **7** images
   └ most active: #snowscapes
🔥 #general-chat was the busiest channel (80 messages)
🎭 **Top Emotes:** ❄️😂👌
🏆 Most reacted message (6 reactions) in #general-chat: jump to it

*<one quip about the day>*

<sign-off>
```
Footer: `Report for Friday, December 11`

### The lines

| Line | What it counts |
| --- | --- |
| 🌡️ **Activity reading** | Messages from people in every readable text channel, thread and forum post, plus time in voice (see §2). |
| 👋 **New members** | People (not bots) who joined the Discord server yesterday and are still in it. |
| 🎙️ **Voice** | How many people spent how long in voice, and the busiest voice channel. Only public voice channels; totals only, never who. |
| 🎓 **Joined a guild** | Players approved through an application or added with `/players add`, per guild. `/linkname` is not counted. |
| 🔴 **Live streams** | Only when a **Live stream channel** is set: new messages there yesterday (bots/webhooks count, since stream posts usually come from one). |
| 🏅 **Promotions** | Only when a **Rank-up channel** and **Rank-up bot user ID** are set: who that bot promoted yesterday, `@player > Title`, or `@player > 23` (the rank number) for ranks without a title. The player is the first @mention in the bot's embed; the title is the first bold text on a line that mentions the player. Someone promoted twice shows their latest rank; members who left are left out; more than 6 become "and N more". |
| 📸 🎬 💬 🎙️ **Watched channels** | Per-channel / per-category counts you configure (see §4). |
| 🔥 **Busiest channel** | Public channel (or thread) with the most messages. |
| 🎭 **Top Emotes** | The three most used emoji, most to least, no counts. Emoji typed in people's messages plus reactions, one per use, in the overall-count channels; bots ignored; standard emoji and this server's custom emoji only (a typed ✔ or ™ without the emoji marker isn't one). Ties go to the first seen. Never sent to Gemini. |
| 🏆 **Most reacted** | Public message with the most reactions, with a jump link. Earliest wins a tie. |

The old "in-game roster changes" line was removed on 2026-12-12; the daily roster check still reports roster changes to each guild's officer channel.

---

## 2. The temperature

The busier the day, the **warmer** it reads. Activity units = messages + (seconds in voice ÷ 300), so every 5 minutes in voice counts as one message.

| Band | Condition | Range | Starts at (default) |
| --- | --- | --- | --- |
| 0 | 🥶 Deep freeze | −35 → −25 °C | 0 |
| 1 | ❄️ Frigid | −25 → −15 °C | 25 |
| 2 | 🌨️ Crisp | −15 → −5 °C | 100 |
| 3 | ☁️ Mild | −5 → +2 °C | 300 |
| 4 | ☀️ Thaw | +2 → +5 °C | 750 |

- Within a band the temperature slides from its low to its high as the count climbs. Thaw tops out at +5 °C at **twice** the last threshold.
- 0 activity reads −35 °C.
- **Change from the day before:** the reading shows how much warmer or colder it is than the previous day's report, e.g. `-8°C, Crisp (+3° from the day before)` (or `(same as the day before)`). The bot saves each real report's temperature and the day it covered; the comparison only appears when the saved one is for the day before. So it is missing on the first report, after a day with no report, and in test reports (which compare but never save). DB schema v29.
- The four thresholds (`25,100,300,750`) are editable on the Weather Report tab. They must be whole numbers, start at 1 or more, and rise strictly. Bad values fall back to the defaults.

---

## 3. What counts, what doesn't

**Overall count (the temperature and message totals)** — every text channel, thread, forum post and **public** voice channel's text chat the bot can read (each thread or forum post counts as its own channel), **except:**
- each guild's **officer** and **applications** channels
- the **audit log** channel
- anything on the **exclude list** (a channel, thread, forum or category; excluding a channel/forum/category also excludes its threads)
- bot messages and system messages
- channels the bot can't see

**Public** (used for "busiest channel", "most reacted", and the voice line) means `@everyone` **or any guild's member role** can view the channel. A thread or forum post is public when its parent is, except private threads, which are never public. So staff channels are never named in the post.

**Watches** are counted wherever they are, even in private or excluded channels.

**Voice time**
- Logged by `VoiceTracker` as people join, move and leave (Discord keeps no history). Mute/deafen changes are ignored; bots, stage channels and the AFK channel are skipped.
- A 5-minute heartbeat keeps the log accurate; on restart the bot reconciles who is still in voice. Time while the bot was down counts only for people who stayed.
- Stays older than 30 days are pruned on each daily post.

**Hidden channels** — since Nov 2026 Discord shows channels a bot can't view as `___hidden___`. They're skipped. To fix, give the bot's role **View Channel** + **Read Message History** on that channel or category (a server-level permission isn't enough if the channel denies `@everyone`).

---

## 4. Watched channels

A **watch** is a channel, thread, forum, voice channel or whole category plus a **kind**:

| Kind | Counts |
| --- | --- |
| Images | Image attachments (png, jpg, jpeg, gif, webp, heic, bmp or an `image/*` type) |
| Videos and links | Every `http(s)` link plus uploaded video files (mp4, mov, webm, mkv, avi, m4v) |
| Messages | Messages only |
| Voice | Time in voice and number of people |

A watch counts **any combination** of these, ticked as checkboxes in the Counts dropdown (the old "All" is just all four ticked; existing "All" watches still work). With one thing ticked it displays as before; with several ticked it is one line (or one block) listing only the ticked counts, e.g. `❄️ #raid: 💬 **7** messages · 🎙️ **25m** in voice`.

How they display:
- A **channel** gets one line, e.g. `🎬 **2** videos shared in #music-and-videos`.
- A **category** gets a small block: its name, one indented row per count, and "most active" if one channel clearly leads. Several watches on the same category share one block.
- A watched channel/forum includes its threads; a category includes everything in it (including channels added later).

Typical setup: a **Glacial Garden** watch (Images) and a **#music-and-videos** watch (Videos and links).

---

## 5. Flavour text and Gemini

The lines are plain facts. The only flavour text is an **opener**, **one quip about the day** and a **sign-off**.

- **Built-in quips** (always available): picked by random seeded on the date (same picks all day). The day quip matches the temperature band. Monday and Friday have special openers.
- **AI quips** (optional): with the toggle on and `GEMINI_API_KEY` set, Gemini writes them fresh each day.
  - Gemini is sent **only** counts, channel names, the date and any holiday. **No usernames, no message text.**
  - It replies as JSON `{opener, summary, signoff}`. The bot strips mentions, links and markdown, caps length (summary 160 chars), and **throws out any part containing a digit**, since the bot writes every number itself.
  - Any failure (no key, HTTP error, timeout of 30 s, unusable answer) silently falls back to the built-in text, with a `Weather Report: Gemini ...` line in the log. A partly usable answer is merged: Gemini where it gave text, built-in elsewhere.
  - Uses plain REST via `aiohttp` (no extra dependency). Default model `gemini-3.5-flash-lite`.

Holidays Gemini is told about: New Year's Day, Valentine's Day, St. Patrick's Day, Canada Day, Halloween, the winter solstice, Christmas Eve/Day, Boxing Day, New Year's Eve.

---

## 6. Setup

### 6.1 Discord developer portal
Under **Bot → Privileged Gateway Intents** enable:
- **Message Content Intent** (needed to see images and links — without it the bot logs a warning and counts can't be trusted)
- **Server Members Intent**

If the bot fails to start with `PrivilegedIntentsRequired`, one of these is off. (Voice tracking uses the normal voice-states intent; nothing to enable.)

### 6.2 Bot permissions
- In the **report channel**: View Channel, Send Messages, **Embed Links**.
- In every channel it should count: View Channel + Read Message History.
- For **private threads**: Manage Threads on the bot's role (or the bot added to the thread), otherwise they're skipped.

### 6.3 `.env`

| Variable | Default | Purpose |
| --- | --- | --- |
| `WEATHER_REPORT_TIME` | `08:30` | `HH:MM` in Pacific time. Bad values fall back to 08:30. |
| `ROSTER_CHECK_TIME` | `08:00` | The daily roster check. Keep it **before** the report time. Replaces `ROSTER_CHECK_HOUR_UTC` (remove that). |
| `GEMINI_API_KEY` | empty | Google AI Studio key for AI quips. Empty = built-in quips only. |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Optional model override. |
| `EVENT_TIMEZONE` | `America/Vancouver` | Time zone for "yesterday" and the schedule. Needs a recent `tzdata` (2026.2+ has BC on UTC−7 year-round). |

The web page itself needs `WEB_BASE_URL`, `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET` and `WEB_SESSION_SECRET`.

### 6.4 Deploy
```
git pull
docker compose -p frostgate up -d --build
```
Database migrations run on start. **Never edit an old migration** — every schema change gets a new version (this bit us twice in December 2026).

### 6.5 Turn it on (web page)
1. Open the web page (`WEB_BASE_URL`, e.g. `https://frostgate.stormburst.ca`) and log in with Discord. Access: **Manage Server**, the `/config adminrole` role, or Discord **Administrator**.
2. Go to **Settings → Weather Report** for your server.
3. Pick the **report channel**, tick **on**, and save. (The page refuses to turn it on with no channel.)
4. Optionally set the **Live stream channel**, tick/untick **AI quips**, and adjust the **activity thresholds**.
5. Add **watches** and **excludes** (below).
6. Click **Send a test report now**.

Every change is written to the audit log, marked "(via the web page)".

---

## 7. Configuration reference (Settings → Weather Report tab)

| Setting | Notes |
| --- | --- |
| **On / off** | Needs a report channel before it can be on. |
| **Report channel** | Where the daily post goes. |
| **Live stream channel** | Optional; adds the 🔴 line. |
| **Rank-up channel** + **Rank-up bot user ID** | Optional; both needed for the 🏅 Promotions line (DB schema v28). |
| **AI quips** | On/off. Needs `GEMINI_API_KEY` to have any effect. |
| **Activity thresholds** | Four rising whole numbers, default `25,100,300,750`. |
| **Send a test report now** | Posts yesterday's report to the **audit log channel** (not the report channel), footer marked "test, posted on request". If nothing happened yesterday, it posts a short note saying there would be no post. Needs an audit channel set under the Server tab. |
| **Watched channels** | Add a channel/thread/forum/voice channel/category + kind; tick what it counts in the Counts dropdown (checkboxes) and press **Change**; **Remove**. |
| **Exclude list** | Shows what's always left out (officer/applications/audit channels); add or remove extras. |
| **Show channels the bot can't see** | Checkbox at the top of Settings (remembered). Lists hidden channels as "🔒 hidden channel …1234" so you can pre-configure a watch or exclusion that starts working once the bot can see it. A channel the bot must post in can't be one. |

The tab's other siblings: **Server** (audit channel, stats channel, admin role), **Guilds** (roles/channels per guild) and **Audit log** (read-only history, 50 per page).

---

## 8. How a run works (for debugging)

1. `WeatherReport.daily` (a `discord.ext.tasks` loop at `WEATHER_REPORT_TIME`) runs for every server the bot is in; one server failing doesn't stop the others.
2. `post()` checks: enabled, a channel is set, the bot can post there. It also prunes voice stays older than 30 days.
3. `make_report()` → `gather()` reads Discord history for yesterday (nothing about messages is stored) and merges the stored voice stays and guild-join records.
4. `build_lines()` drops empty lines; if none remain, no post.
5. Built-in quips are generated; if AI quips are on, `gemini_quips()` is tried and merged over them.
6. `build_embed()` posts with mentions disabled.

`post()` returns a one-line result ("Posted the report in #…", "Nothing to report for yesterday.", "The Weather Report is off.", etc.) that the web page shows after a test.

---

## 9. Troubleshooting

| Symptom | Check |
| --- | --- |
| Nothing posted | It's on with a channel; yesterday wasn't completely empty; the log for `Weather Report:` lines; the bot has View/Send/Embed Links in the channel. **Send a test report now** shows what would post. |
| Images/links counted as 0 | Message Content Intent is off (log warns about it). |
| Quips never change | `GEMINI_API_KEY` missing, AI quips off, or Gemini failing (`Weather Report: Gemini ...` in the log). |
| Channel missing from the dropdowns / "can't see N channels" | Hidden channel — grant the bot View Channel + Read Message History on the channel/category, or tick "Show channels the bot can't see". |
| Voice time missing after a restart | Expected for people who left while the bot was down; people who stayed are caught up. |
| Report shows at the wrong time of day | `WEATHER_REPORT_TIME` is Pacific, not UTC. Check `EVENT_TIMEZONE` and `tzdata`. |
| Temperature feels off | Tune the thresholds on the tab (defaults were guesses; adjust after a week of real data). |

---

## 10. History (short)

- **2026-12-10/11:** first build, web Settings page, watches (channels/categories), voice tracking, threads/forums, `___hidden___` handling, Polar Night redesign + Audit log tab.
- **2026-12-17:** temperature shows the change from the day before (DB schema v29); Promotions and Top Emotes lines; rank-up channel and bot ID settings (DB schema v28).
- **2026-12-12:** roster-changes line removed; Live stream channel added (DB schema v26).
- Roster check moved from 9:00 to 8:00 Pacific so the daily check finishes before the 8:30 post.

Fuller details: `BOT_GUIDE.md` → "Weather Report" and the 2026-12-10…12 changelog entries.

---
---

# Part 2 — Porting guide: rebuilding this in another Discord bot

Everything below is what you need to reproduce the feature from scratch in a different bot (different codebase, or a different language such as discord.js). The reference implementation is Python 3.10+, `discord.py >= 2.6`, `aiosqlite`, `aiohttp`, `tzdata`.

## A. Architecture at a glance

```
            ┌────────────────────────────┐
 Discord ──▶│ VoiceTracker (event-driven)│──▶ voice_sessions table
 gateway    └────────────────────────────┘                │
                                                          ▼
 08:30 tick ─▶ WeatherReport.daily ─▶ gather() ──────────▶ Stats ─▶ build_lines() ─▶ Line[]
                    │                   ▲                                              │
                    │      reads Discord history (REST), members, DB                   ▼
                    │                                              builtin_quips() ─▶ merge ◀─ gemini_quips()
                    ▼                                                                  │
              channel.send(embed, allowed_mentions=none) ◀──────── build_embed() ◀─────┘
```

Design principles worth keeping:
1. **Pure vs. Discord-touching code are separate.** `weather.py` (reading, lines, quips, Gemini, embed) has no Discord calls except constructing the embed, so it's unit-testable with plain data. The cog does all the gathering and posting.
2. **Nothing about messages is stored.** The report reads channel history *at post time* (`history(after=start, before=end)`). Only two things are persisted: settings/watches, and voice stays (Discord has no voice history API).
3. **The bot writes every number; the AI writes only flavour.** Gemini output is sanitised and any part containing a digit is discarded.
4. **Fail soft.** One server failing doesn't stop others; Gemini failing falls back to built-in text; an unreadable channel is logged and skipped.

## B. Minimal requirements

| Need | Detail |
| --- | --- |
| Gateway intents | `guilds`, `members` (privileged), `message_content` (privileged — needed to see attachments' content types in practice and to find links in `content`), `voice_states`. `discord.Intents.default()` already includes `voice_states`; add `members` and `message_content` explicitly. |
| Permissions | Report channel: View Channel, Send Messages, Embed Links. Counted channels: View Channel + Read Message History. Private threads: Manage Threads (to list them). |
| Persistence | Any SQL/KV store. 3 tables (below). |
| Scheduler | One daily job at a wall-clock time **in a named time zone** (`discord.ext.tasks.loop(time=...)` with a tz-aware `datetime.time`; node-cron with `timezone`). |
| Time zone data | `tzdata` must be new enough for your zone (BC went permanent UTC−7 in 2026; tz release 2026.2+). Always compute "yesterday" with the zone's rules, never a fixed offset. |
| HTTP client | Plain REST for Gemini; no SDK needed. |

## C. Data model

Store timestamps as **UTC ISO-8601 strings with seconds** (`2026-12-11T20:15:00+00:00`) so string comparison equals time comparison.

```sql
-- one row of settings per Discord server
CREATE TABLE weather (
    server_id            INTEGER PRIMARY KEY,
    enabled              INTEGER NOT NULL DEFAULT 0,        -- off until an admin turns it on
    channel_id           INTEGER,                           -- where the daily post goes
    ai_quips             INTEGER NOT NULL DEFAULT 1,
    thresholds           TEXT    NOT NULL DEFAULT '25,100,300,750',
    excluded             TEXT    NOT NULL DEFAULT '[]',     -- JSON list of channel/thread/forum/category ids
    livestream_channel_id INTEGER                           -- optional
);

-- what to count in specific places
CREATE TABLE weather_watches (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id INTEGER NOT NULL,
    target_id INTEGER NOT NULL,                              -- channel, thread, forum, voice channel or category id
    kind      TEXT    NOT NULL,                          -- 'messages', 'messages,voice' (canonical order), or 'all' = every kind; validated in code
    UNIQUE (server_id, target_id, kind)
);

-- voice stays: one row per person per channel stay
CREATE TABLE voice_sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id  INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    started_at TEXT    NOT NULL,
    last_seen  TEXT    NOT NULL,   -- heartbeat; bounds a stay the bot missed the end of
    ended_at   TEXT                -- NULL while the person is still there
);
CREATE INDEX idx_voice_open ON voice_sessions (server_id, ended_at);
```

Plus whatever your bot already has for "players who joined a guild" — in this bot, a `members` table with `server_id`, `guild_id`, `source` (`application` | `manual` | `self`) and `added_at`. The "🎓 joined a guild" line is just:
```sql
SELECT gu.name, ga.name AS game, COUNT(*) FROM members m JOIN guilds gu ... JOIN games ga ...
WHERE m.server_id=? AND m.source IN ('application','manual') AND m.added_at >= ? AND m.added_at < ?
GROUP BY m.guild_id ORDER BY COUNT(*) DESC
```
If your bot has no such concept, drop that line.

A watch's kinds are stored as one comma-separated string in canonical order (`pictures,videos,messages,voice`; all four = `all`); `parse_kinds`/`join_kinds` in `db.py` are the only place that reads or writes that form. Kinds are stored as `pictures` but displayed as "images" — keep a stored-value/label split so you can reword UI without migrations.

**Migration rule learned the hard way:** never edit a migration that might have shipped. SQLite can't alter a CHECK constraint, so adding a watch kind means: create `weather_watches_new` with the new CHECK, copy rows, drop old, rename (a new schema version each time). Better: skip the CHECK and validate kinds in code.

## D. The reporting window

```python
zone = ZoneInfo("America/Vancouver")
today = now_utc.astimezone(zone).date()
yesterday = today - timedelta(days=1)
start = datetime.combine(yesterday, time(0), tzinfo=zone)   # inclusive
end   = datetime.combine(today,     time(0), tzinfo=zone)   # exclusive
```
Pass these tz-aware datetimes directly to `channel.history(after=start, before=end)`; convert to UTC ISO strings (`utc_iso`) for DB comparisons. Using `zoneinfo` (not a fixed offset) keeps DST transitions correct.

## E. Gathering the numbers (the core algorithm)

```text
rooms = every text channel + forum, minus hidden channels
      + each one's open threads
      + threads archived since `start` (parent.archived_threads(), newest first; stop at the first one archived before `start`)
      + voice channels (their built-in text chat)
      (forum parents are NOT rooms themselves; their posts are)
public_roles = [@everyone] + each guild's member_role   -- config: the roles that mean "an ordinary member"
excluded     = settings.excluded ∪ each guild's officer+applications channels ∪ audit channel

for (room, parent) in rooms:
    ids     = {room.id, (parent or room).id, category_id_of(parent or room)}   # what a watch/exclusion can name
    counted = ids ∩ excluded == ∅
    public  = counted and any(top.permissions_for(role).view_channel for role in public_roles)
              and room is not a private thread          # top = parent or room
    if room is voice: counted = public                  # a voice chat only counts when the voice channel is public
    watches = [w for w in watches if w.target_id in ids]
    if not (counted or watches) or not readable(room): continue
    async for m in room.history(after=start, before=end):
        if m.author.bot or m.is_system(): continue
        if counted: messages += 1
        if public:  per_channel[room.id] += 1
                    reactions = sum(r.count for r in m.reactions)
                    if reactions > best.reactions: best = (m.jump_url, reactions, room.id)   # strict > : earliest wins ties
        for w in watches: add images / videos+links / 1 depending on w.kind
busiest = argmax(per_channel)   # only public rooms
```

Key details:
- **"Public" is deliberately about *any member role*, not just `@everyone`**, because many servers hide everything behind a "member" role. Staff channels never appear in the post.
- **Threads/forum posts are channels of their own** (can be busiest, hold the top message). Their *exclusion/watch* ids include the parent and category, so excluding a category excludes everything inside.
- **Reaction count** = sum of all reaction counts on the message (not distinct users).
- **Images** = attachments whose `content_type` starts with `image/` or whose filename ends in an image extension. **Videos+links** = number of `https?://\S+` matches in `content` + video attachments. Embeds are ignored.
- **New members** = `guild.members` with `joined_at` in the window, not bots (needs the Members intent and a populated member cache; call `guild.chunk()` or enable member caching).
- **Live-stream line** = count of non-system messages (bots and webhooks included) in one designated channel.
- Wrap each channel's history read in `try/except discord.HTTPException` so one 403 doesn't kill the report.
- Exclude your own bot posts (`author.bot`) so the report itself and other bots never inflate activity.

### Discord gotchas that bit this project
- **`___hidden___` channels.** Since Nov 2026 Discord lists channels a bot can't view to it, named `___hidden___` with the `CHANNEL_OBFUSCATED` flag (`1 << 17`). discord.py 2.7.1 only keeps `flags` on threads/forums, so detect hidden as: flag set **or** name == `___hidden___` **or** `not channel.permissions_for(guild.me).view_channel`. Server-level View Channel on the bot's role is *not* enough if a channel/category denies `@everyone`; the channel override wins, so add the bot's role to that channel/category's permissions.
- **Private threads** can only be listed with Manage Threads.
- **Forums have no private posts**, and `archived_threads()` on a forum takes no `private=` argument.
- **Test with real library objects, not only fakes.** The hidden-channel bug passed on fakes and failed on real `discord.py` objects.
- `allowed_mentions=discord.AllowedMentions.none()` on the send so `<#channel>` links render but nothing pings.
- Use channel mentions `<#id>` and message `jump_url` for navigation. Never print usernames in the post.

## F. Voice time tracking

Discord has **no API for voice history**, so you must log it.

```text
on_voice_state_update(member, before, after):
    if member.bot or before.channel == after.channel: return      # mute/deafen/stream changes: ignore
    at = now_utc_iso()
    close_voice(server, user, at)                                  # UPDATE ... SET ended_at=at WHERE user & ended_at IS NULL
    if trackable(after.channel): open_voice(server, after.channel.id, user, at)   # moving channels = close + open

trackable(ch) = ch is a normal voice channel (not stage) and ch != guild.afk_channel

every 5 min:  UPDATE voice_sessions SET last_seen = now WHERE ended_at IS NULL

on_ready (also after reconnects): reconcile(guild)
    present = {user: channel} for every non-bot member currently in a trackable voice channel
    for each open stay:
        if present[user] == stay.channel: keep it (remove from present)
        else: set ended_at = stay.last_seen            # they left while we were down; don't stretch over the downtime
    for each remaining (user, channel) in present: open a new stay now
```
Report-time math (`add_voice_time`):
```text
for stay overlapping [start, end):             # started_at < end AND (ended_at IS NULL OR ended_at > start)
    seconds = min(ended_at or now, end) - max(started_at, start)
    total/people/busiest: only if channel is public and not excluded
    per-watch seconds + distinct users: counted regardless of public/excluded
```
Report shows only **totals** (people, hours, busiest channel) — never who. Prune ended stays older than 30 days daily.

## G. Activity temperature (all constants)

```python
DEFAULT_THRESHOLDS = (25, 100, 300, 750)
CONDITIONS = ("Deep freeze", "Frigid", "Crisp", "Mild", "Thaw")
EMOJI      = ("🥶", "❄️", "🌨️", "☁️", "☀️")
BAND_TEMPS = ((-35,-25), (-25,-15), (-15,-5), (-5,2), (2,5))       # °C at band start / end
VOICE_SECONDS_PER_MESSAGE = 300

units = messages + voice_seconds // 300
band  = sum(units >= t for t in thresholds)
low   = 0 if band == 0 else thresholds[band-1]
high  = thresholds[band] if band < 4 else 2*thresholds[-1]          # top band tops out at 2× last threshold
share = min(1.0, (units - low) / (high - low))
cold, warm = BAND_TEMPS[band]
temp  = floor(cold + share*(warm-cold) + 0.5)                        # round half UP (Python round() is banker's)
```
Validation for admin-entered thresholds: exactly 4 whole numbers, first ≥ 1, strictly increasing; otherwise fall back to defaults. **Tune thresholds to your server's size** — these defaults are guesses from a small community; a good method is to pull a week of real daily message counts and put the thresholds at roughly the 20th/50th/80th/95th percentiles.

## H. Rendering

- One embed: title `❄️ Arctic Academy Weather Station`, colour `0x7FD3F7`, footer `Report for {Weekday}, {Month} {day}` (+ ` · test, posted on request` for tests). Description is capped at 4000 chars (embed limit is 4096).
- Description layout: `opener`, `Today is **{long date}**, and here's what happened yesterday!`, blank, one text per line, blank, `*{summary quip}*`, blank, `{sign-off}`.
- Sub-rows use an **em space (U+2003) + `└ `** because Discord strips ordinary leading spaces.
- Category names get decorative box-drawing/block characters (U+2500–U+259F, ▬) stripped, then are bolded; prefixed with 📂 unless the name already starts with an emoji/symbol.
- Singular/plural handled everywhere ("1 person", "2 people"). Durations: `9h 40m`, `35m`, `2h`, `under a minute`. Temperatures: `-3°C`, `0°C`, `+4°C`.
- Lines are produced in a fixed order: activity, new members, voice, guild joins, live streams, watches (each watched category once, as a block), busiest, most reacted. Empty lines are dropped; no lines → no post.
- Voice appears on the activity line only when ≥ 60 s; voice line only when people > 0 and ≥ 60 s.

## I. Gemini integration

**Request** (REST, no SDK):
```
POST https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent
Headers: x-goog-api-key: <GEMINI_API_KEY>, Content-Type: application/json
Body: {
  "contents": [{"role": "user", "parts": [{"text": <prompt>}]}],
  "generationConfig": {"responseMimeType": "application/json", "temperature": 1.0, "maxOutputTokens": 1024}
}
Response text = "".join(part["text"] for part in data["candidates"][0]["content"]["parts"])
```
Default model: `gemini-3.5-flash-lite` (override with `GEMINI_MODEL`). **Confirm the current model name and rate limits in Google's docs when you build** — model names change. Timeout 30 s total. Put the key in a header, not the URL, so it never lands in logs.

**Prompt** (facts JSON appended at the end):
```
You write the flavour text for the 'Arctic Academy Weather Station', a daily morning post in a friendly
gaming community's Discord. The community's theme is snow, frost and ice; the post is written as a
cheerful winter weather report about yesterday's activity. The bot lists every number itself.
Reply with JSON only, shaped {"opener": str, "summary": str, "signoff": str}.
- opener: one sentence greeting 'Arctic Academy' for the morning; mention the holiday if there is one.
- summary: one playful sentence under 140 characters about how the day felt overall, as winter weather. It must fit the activity reading: a quiet day is cold and still, a busy day is warm and lively.
- signoff: a short closing line.
- Use no digits or numbers at all, never invent facts, no names of people, no links, no @mentions, no hashtags.
Yesterday's numbers:
{"today": "Saturday December 12th 2026", "holiday_today": null, "facts": {...}}
```
`facts` contains **counts and channel names only** (activity: messages, voice minutes, temperature, condition, and a one-line scale explanation; busiest channel name; top-message reaction count; voice people/minutes; per-guild join counts; per-watch counts). No usernames, no message text — this is a privacy rule, keep it.

**Sanitiser** (`clean`) applied to each field: reject non-strings; remove `<@…>/<#…>` mentions and custom emoji, URLs; delete `@ ` backtick `*` `_` `|` `[` `]` `#`; collapse whitespace; cap length (opener 200, summary 160, sign-off 120) cutting at a word boundary and adding `…`.
**Number ban** (`parse_ai`): after cleaning, any field containing a digit is blanked (the bot states all numbers). If JSON is invalid, not an object, or all three fields are blank → treat as failure.
**Merge:** per field, use Gemini's text if non-empty else the built-in one. So a half-good answer still helps.
**Failure handling:** non-200, timeout, malformed response → log one line (`Weather Report: Gemini ...` with HTTP status or exception type, never the key) and use built-in text.
Holidays map (month, day) → name is sent as `holiday_today`.

## J. Built-in quips (the no-AI path)

Seeded by `random.Random(today.toordinal())` so the same date always picks the same lines (stable across restarts/retests).
- Opener: Monday and Friday have fixed special openers; otherwise random from 4 openers.
- Summary: random from 2 quips for the day's temperature band (5 bands × 2).
- Sign-off: random from 4.
Write your own in your community's voice; keep ≥ 2 per band so days differ.

## K. Settings UI (optional but this bot has it)

The reference bot exposes everything on an aiohttp web page (Discord OAuth `identify`, 7-day sessions, CSRF tokens, access = Manage Server / configured admin role / Administrator, re-checked on every request). If you'd rather use slash commands, the equivalent set is:

| Action | Suggested command |
| --- | --- |
| Turn on/off | `/weather enable|disable` |
| Report channel | `/weather channel` |
| Live-stream channel | `/weather livestream` |
| AI quips toggle | `/weather ai on|off` |
| Thresholds | `/weather thresholds 25,100,300,750` |
| Add/change/remove watch | `/weather watch add <channel-or-category> <kind>` etc. |
| Exclude / un-exclude | `/weather exclude add|remove` |
| Test | `/weather test` |

Behaviours worth copying:
- Refuse to enable with no report channel.
- Test report goes to the **audit/log channel**, not the public channel, and says so in its footer; if nothing happened yesterday it posts a short "would be no post" note.
- Duplicate watch (same target+kind) → friendly error from the unique constraint.
- Every config change is audit-logged with who changed what.
- Dropdowns list channels, threads, forums, voice channels (labelled "🔊 name (voice)") and categories; hidden channels are hidden unless an admin ticks "show channels the bot can't see" (then labelled with the last 4 digits of the id since Discord gives them all the same name).
- Check the bot can actually post (`View Channel`, `Send Messages`, `Embed Links`) both when saving and when posting, and return a plain-English reason if not.

## L. Scheduling & ordering details
- The loop fires once a day at `HH:MM` in the configured zone; parse the env value defensively (`"08:30"`, fall back to a default on junk).
- `before_loop`: `await bot.wait_until_ready()`.
- Iterate `bot.guilds` with a per-guild `try/except` + `log.exception`.
- If another daily job produces data the report needs (here, a roster check), schedule it **earlier** (08:00 vs 08:30) and have it *store* its result; the report reads the stored value and omits the line if it's missing, rather than waiting.
- Log a warning each run if `bot.intents.message_content` is off.
- A bot that restarts at 08:29 or 08:31 can miss/duplicate the post; if that matters, record "last posted date" per server and skip if already posted.

## M. Testing checklist (the reference bot has 28 weather tests)

Unit-test the pure module with plain data:
- `report_window` across a DST change and a UTC-midnight edge.
- `reading()` at every threshold boundary (24/25/99/100/…/750/1500/huge); 0 messages = −35; round-half-up cases.
- `parse_thresholds`: wrong count, non-numbers, non-increasing, zero.
- `build_lines`: each line alone, all together, empty → `[]`; category block merging; voice < 60 s hidden; singular/plural.
- `clean`/`parse_ai`: mentions, URLs, markdown, digits, over-long text, invalid JSON, partial answers.
- `merge_quips`, `builtin_quips` determinism by date.
- Gemini call with a mocked session: 200 good, 200 garbage, 500, timeout, no key.

Integration-test with **real discord.py objects** where possible (permissions, hidden channels, threads), and with a temp SQLite DB: voice open/close/move/reconcile after restart, overlap math across midnight, pruning, watch uniqueness, upgrade of every older schema version with data in it.

## N. Porting checklist

1. Enable intents (Members, Message Content) in the developer portal and in code.
2. Create the 3 tables (or equivalents) and a settings accessor with defaults for servers with no row.
3. Implement the window, `reading()`, constants and line builders (pure module + tests).
4. Implement `gather()` exactly as in §E (rooms, public/excluded/watch logic, history read, image/link detection).
5. Implement the voice tracker (§F) and the report-time voice math.
6. Add built-in quips; then Gemini + sanitiser + merge.
7. Build the embed; post with `AllowedMentions.none()`.
8. Add the daily loop at a wall-clock time in a named zone.
9. Add config (commands or web page), audit logging, and a "send test report" action.
10. Run a test report in a real server with a variety of channels (private, hidden, forum, thread, voice, category) and compare against hand counts.
11. After a week, tune the thresholds.

## O. Things I would do differently / extend

- Store "last posted date" to make the post idempotent across restarts.
- Cache nothing about messages, but consider caching `archived_threads` lookups if the server has thousands of threads (listing archived threads is the slowest REST part).
- Add `history(limit=None)` rate-limit awareness for very large servers: discord.py paces requests, but a 100k-message day will take minutes — run `gather` per channel concurrently with a small semaphore (e.g. 3–5), not one huge gather.
- Per-guild-role (not just server-wide) report variants if you run many communities in one server.
- Optional second post: a weekly roundup built from the same counts if you start persisting daily totals.
