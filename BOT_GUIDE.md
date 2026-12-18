# Arctic Academy Role Manager: Bot Guide

A Discord bot that runs guild and alliance membership for the Arctic Academy server: join
applications, member and officer roles, rosters, alts, and daily checks against each game's own
roster data.

This guide covers what the bot does, how to set it up (Discord, Docker, Unraid), every command,
and a changelog. **Whenever the bot is changed, add an entry to the [Changelog](#changelog) and
update any section the change affects.**

---

## Contents

1. [What the bot does](#what-the-bot-does)
2. [Discord setup](#discord-setup)
3. [Docker setup](#docker-setup)
4. [Server setup (Unraid)](#server-setup-unraid)
5. [Environment variables](#environment-variables)
6. [First-time configuration in Discord](#first-time-configuration-in-discord)
7. [Command reference](#command-reference)
8. [Permissions: who counts as admin, officer and Officer+](#permissions)
9. [How joining works](#how-joining-works)
10. [Roster checks by game](#roster-checks-by-game)
11. [Daily checks](#daily-checks)
12. [Welcome message placeholders](#welcome-message-placeholders)
13. [Maintenance and troubleshooting](#maintenance-and-troubleshooting)
14. [Development](#development)
15. [Changelog](#changelog)

---

## What the bot does

| Area | Functions |
| --- | --- |
| **Games and guilds** | Keeps a list of games, each with an optional roster checker (STFC, SWGOH, WoW: Forever, EVE Online). Each guild belongs to a game and has a member role, an officer role, and optional Officer+ and initiate roles, plus application, welcome and officer channels. Guild names only need to be unique within their game. |
| **Join flow** | Posts a Join/Leave panel per guild. Players apply through a form; officers approve or deny with buttons. Approval gives the member role, removes the initiate role, records the player and posts a welcome message. Moving between guilds of the same game is handled automatically. |
| **Reminders and clean-up** | Pings the officer role once if an application is undecided after 48 hours. Decided, withdrawn or closed applications are deleted from the channel; the record stays in the audit log. |
| **Roster tools** | Add, edit, remove and list players without an application; re-send welcome messages; members who already had a role before the bot can link their own in-game name. |
| **Alts** | Players can register extra characters under their main. Alts show in rosters and lookups and are removed with the main. |
| **Lookups** | `/whois` by member or in-game name (mains and alts), `/mynames` for your own registrations, `/player stats` character cards for WoW: Forever. |
| **Roster checks** | Every application shows whether the character is really in the in-game guild. `/rostercheck` compares Discord roles, the bot's roster and the in-game roster on demand. |
| **Champion roles** | The top player on each level-60 leaderboard (fewest deaths, most quests, most honorable kills) holds a role that moves automatically; `/guild champions` sets the three roles. |
| **Level-60 announcements** | Every 15 minutes (WoW: Forever) the bot looks for guild members who just reached level 60 and announces them in the guild's welcome channel: deaths on the way up (not counting battlegrounds), quests completed, their place in the Hall of Fewest Deaths and a flavor line. Pings the player if registered. `/deathboard`, `/questboard` and `/honorboard` show the rankings. |
| **Events** | Officer+ and admins run stat-tracking events for a WoW: Forever guild (`/event create`, `start`, `end`): honorable kills, quests or creatures killed gained between start and end, with an optional reward. `/event status` shows the top five while it runs; results go to the welcome channel. |
| **Daily checks** | Every morning at 8:00 Pacific, posts mismatches to each guild's officer channel, and (STFC, SWGOH, WoW: Forever) who joined or left the guild in game since yesterday. Also tracks how long each character has been in the guild. |
| **Weather Report** | Every morning at 8:30 Pacific, a snowy "weather report" of yesterday in a channel you choose (usually #general-chat): time spent in voice, new Discord members, players who joined a guild, live streams (when a live stream channel is set), images, videos or messages in the channels and categories you choose to watch (e.g. the Glacial Garden), the busiest channel and the most reacted message. Gemini can write fresh quips each day. |
| **Officers** | Officers and Officer+ come from holding the guild's role in Discord or from being assigned with `/officer`. |
| **Audit log** | Every bot action, decision and denial reason is logged to a channel you choose. |
| **Departures** | When someone leaves the Discord server, their roster entries and officer posts are cleared, pending applications are closed, and each affected guild's officers are told. |
| **Multi-server** | Works in any server it is invited to; each server's games, guilds and settings are kept separate. Commands are global. |
| **Restarts** | Buttons on panels and applications keep working after the bot restarts or is updated. |

---

## Discord setup

### Create the application (once)

1. Go to <https://discord.com/developers/applications> and create an application.
2. **Bot** → reset and copy the token (this is `DISCORD_TOKEN`).
3. **Bot → Privileged Gateway Intents** → switch on **Server Members Intent** and **Message Content
   Intent**. The bot will not see members without the first; the [Weather Report](#weather-report) needs
   the second to count images and links. **If an intent the bot asks for is off, the bot can't connect
   at all** (`PrivilegedIntentsRequired` in the log).
4. To stop other people inviting the bot, switch off **Bot → Public Bot**.

### Invite it to a server

Use the invite link in `bot-invite-guide.txt`, or build one under **OAuth2 → URL Generator** with:

- Scopes: `bot`, `applications.commands`
- Permissions: Manage Roles, View Channels, Send Messages, Embed Links, Read Message History

### After inviting

1. **Server Settings → Roles**: drag the bot's role **above** every guild, officer, Officer+ and
   initiate role it will manage. Discord refuses role changes otherwise.
2. For any private channel the bot uses (applications, officer, welcome, audit log), add the
   bot's role with View Channel, Send Messages, Embed Links and Read Message History.
3. Type `/` in a channel; `/config`, `/game` and `/guild` should appear. If not, wait a few
   minutes and restart Discord (Ctrl+R).

`bot-invite-guide.txt` is a plain-language version of these steps for other server admins.

---

## Docker setup

The bot runs as one container. Files in this folder:

| File | Purpose |
| --- | --- |
| `Dockerfile` | Two stages. Stage 1 downloads swgoh-comlink (checksum verified). Stage 2 is `python:3.12-slim` with the bot, `discord.py` and `aiosqlite`. Runs `python -m bot`. |
| `docker-compose.yml` | One service, `arctic-role-bot`, built from this folder, `restart: unless-stopped`, reads `.env`, mounts `/mnt/user/appdata/arctic-role-bot` to `/data`. |
| `.env.example` | Template for `.env` (see [Environment variables](#environment-variables)). |
| `.dockerignore` | Keeps `.env`, `.git`, tests, caches and databases out of the image. |
| `requirements.txt` | `discord.py>=2.6,<3`, `aiosqlite>=0.20,<1`. |

Key facts:

- **Data:** one SQLite file, `/data/bot.db` inside the container =
  `/mnt/user/appdata/arctic-role-bot/bot.db` on Unraid. Back that file up.
- **Network:** outbound only, except the optional officer web page, published on port 8094
  (`docker-compose.yml`) for Nginx Proxy Manager. Nothing else needs opening.
- **Comlink (SWGOH):** built into the image and only started when `ENABLE_COMLINK=true`. It is
  reachable only from inside the container. x64 only (Unraid is x64).
- **Browserless (optional):** a separate container you already run on Unraid; the bot uses it
  only if `BROWSERLESS_URL` is set and stfc.pro blocks plain requests.

Common Docker commands (run in the bot's source folder on the server):

```bash
docker compose up -d --build     # build and start, or rebuild after a code change
docker logs -f arctic-role-bot   # follow the log
docker compose restart           # restart without rebuilding (e.g. after editing .env)
docker compose down              # stop and remove the container (data is kept in appdata)
```

`.env` changes need only `docker compose up -d` (or a restart). Code or `Dockerfile` changes need
`--build`.

---

## Server setup (Unraid)

1. Copy this folder to the server, for example:

   ```bash
   cd /mnt/user/appdata
   # copy the project here as arctic-role-bot-src
   cd arctic-role-bot-src
   ```

2. Create the settings file and fill in at least `DISCORD_TOKEN`:

   ```bash
   cp .env.example .env
   nano .env
   ```

3. Build and start:

   ```bash
   docker compose up -d --build
   docker logs -f arctic-role-bot
   ```

   A good start logs `Synced N commands for all servers` and `Logged in as ...`. With
   `ENABLE_COMLINK=true` it also logs `Built-in Comlink is listening`; Comlink's own lines are
   prefixed `rolebot.comlink`.

4. The database appears at `/mnt/user/appdata/arctic-role-bot/bot.db`. Include it in your
   appdata backup.

5. If you run Browserless or other services from your own compose file, merge the
   `arctic-role-bot` service block into it by hand rather than overwriting it.

### Updating the bot

```bash
cd /mnt/user/appdata/arctic-role-bot-src
# copy in the new code (or git pull)
docker compose up -d --build
```

Database upgrades run automatically on start. Old per-server slash commands from earlier
versions are removed automatically so commands are not listed twice.

### Testing checkers from the server

```bash
# STFC: server, alliance ID, player name
docker exec arctic-role-bot python -m bot.checkers.stfc 717 2549187814 "[SNOW]StarlordThunder"
# SWGOH: guild ID or member ally code, ally code to look up
docker exec arctic-role-bot python -m bot.checkers.swgoh 123456789 123456789
# WoW: Forever: region, guild name, "First Surname" (--raw prints Blizzard's fields)
docker exec arctic-role-bot python -m bot.checkers.wowforever eu "Frost Wardens" "Firstname Surname" --raw
# WoW: Forever statistics: lists every death, quest and battleground statistic Battle.net returns for a
# character, and what the level-60 announcement would show (the guild name is only used to build the link)
docker exec arctic-role-bot python -m bot.checkers.wowforever eu "Frost Wardens" "Firstname Surname" --stats
# WoW: Forever dungeons/raids: lists the statistic categories, every dungeon/raid/boss statistic, and
# whether the per-character /encounters endpoints exist (probe for a dungeon-run check)
docker exec arctic-role-bot python -m bot.checkers.wowforever eu "Frost Wardens" "Firstname Surname" --dungeons
# EVE: corp name, character name (--raw prints CCP's answer)
docker exec arctic-role-bot python -m bot.checkers.eve "Exact Corporation Name" "Character Name" --raw
```

---

## Environment variables

Set in `.env`. Only `DISCORD_TOKEN` is required.

| Variable | Default | Purpose |
| --- | --- | --- |
| `DISCORD_TOKEN` | (required) | Bot token from the developer portal. |
| `LOG_LEVEL` | `INFO` | Log detail (`DEBUG`, `INFO`, `WARNING`...). |
| `DB_PATH` | `/data/bot.db` | Database location (set by the Dockerfile; leave alone in Docker). |
| `ROSTER_CHECK_TIME` | `08:00` | Time of the daily roster check, `HH:MM` in Pacific time (`EVENT_TIMEZONE`). Keep it before `WEATHER_REPORT_TIME`: the report uses what the check found. Replaces `ROSTER_CHECK_HOUR_UTC`, which is ignored now. |
| `WEATHER_REPORT_TIME` | `08:30` | Time of the daily [Weather Report](#weather-report), `HH:MM` in Pacific time. |
| `GEMINI_API_KEY` | empty | Google Gemini API key (Google AI Studio) for the Weather Report's daily quips. Without it the built-in quips are used. |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Gemini model for the quips. Only change it if Google retires this one. |
| `BROWSERLESS_URL`, `BROWSERLESS_TOKEN` | empty | Fallback route to stfc.pro if plain requests are blocked. |
| `ENABLE_COMLINK` | `false` | `true` runs the built-in swgoh-comlink for SWGOH checks. |
| `COMLINK_APP_NAME` | `arctic-academy-role-bot` | Comlink's app name; keep it stable (it derives guest accounts from it). |
| `COMLINK_PORT` | `3000` | Internal port of the built-in Comlink. |
| `COMLINK_URL` | empty | Use a Comlink running elsewhere instead of the built-in one. |
| `BATTLENET_CLIENT_ID`, `BATTLENET_CLIENT_SECRET` | empty | WoW: Forever checks. Create a client at <https://develop.battle.net/access/clients>. |
| `DEATHS_STAT`, `DEATHS_BG_STATS`, `QUESTS_STAT`, `HONORABLE_KILLS_STAT` | `Total deaths`, empty (detect), `Quests completed`, `Total Honorable Kills` | Names of the Battle.net statistics the level-60 announcement reads. Only change them if the `--stats` test below shows Blizzard calls them something else. `DEATHS_BG_STATS` is a comma-separated list of battleground death statistics to subtract; empty means detect them. |
| `EVENT_TIMEZONE` | `America/Vancouver` | The bot's time zone: end times typed into `/event create` and `/event edit`, the daily roster check, the Weather Report and its "yesterday" (any IANA name, e.g. `America/Toronto`). The rules come from the `tzdata` package (2026.2 or newer has British Columbia on UTC−7 all year), updated on every rebuild. |
| `CREATURE_KILLS_STAT` | `Creatures killed` | Name of the Battle.net statistic `/event` reads for creatures killed. `/event` also reads `QUESTS_STAT` and `HONORABLE_KILLS_STAT`. Only change it if Blizzard calls it something else. |
| `EVE_CONTACT` | empty | Email or Discord name CCP asks apps to send. Optional. |
| `WEB_BASE_URL` | empty | Public address of the [officer web page](#officer-web-page), no trailing slash, e.g. `https://frostgate.stormburst.ca`. |
| `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET` | empty | The application's OAuth2 client ID and secret (developer portal → OAuth2), for the web page's Discord login. |
| `WEB_SESSION_SECRET` | empty | 32+ random characters that sign the web page's login cookies. |
| `WEB_PORT` | `8094` | Port the web page listens on inside the container; keep the `ports:` line in `docker-compose.yml` in step. |

---

## First-time configuration in Discord

Example for an STFC alliance called SNOW:

```
/config auditlog channel:#bot-log
/game add name:STFC checker:stfc
/guild add game:STFC name:SNOW member_role:@SNOW officer_role:@SNOW Officer officer_plus_role:@SNOW Lead initiate_role:@SNOW Initiate
/guild channels guild:SNOW applications:#snow-apps welcome:#snow-chat officer:#snow-officers
/guild link guild:SNOW ingame_id:https://stfc.pro/alliances/2549187814 server:717
/guild welcome guild:SNOW
/guild panel guild:SNOW channel:#join-snow
/officer level guild:SNOW member:@someone level:officer+
```

Order that works: audit log → game → guild → channels → link → welcome → panel → officers.

---

## Command reference

The full command reference lives in [`COMMANDS.md`](COMMANDS.md).

---

## Permissions

- **Admin:** anyone with Discord's **Manage Server** permission, plus holders of the role set by
  `/config adminrole`.
- **Officer:** anyone holding the guild's officer role in Discord, or added with `/officer add`.
- **Officer+:** anyone holding the guild's Officer+ role, or raised with `/officer level`. An
  Officer+ also holds the officer role. Only admins can add, remove or change an Officer+.
- Giving or removing the role in Discord takes effect at once. Because the role grants the power,
  control who can assign it (anyone with Manage Roles whose top role is above it).

---

## How joining works

1. A member clicks **Join** on the guild's panel and fills in the form (in-game name, plus ally
   code for SWGOH or surname for WoW: Forever).
2. The application appears in the guild's applications channel with a **Roster check** line
   (found with rank/level, not found, or check failed). The check never decides; an officer does.
3. **Approve** gives the member role, removes the initiate role (if set), records the player,
   posts the welcome message, and moves them out of any other guild of the same game (telling
   that guild's officers).
4. **Deny** takes an optional reason for officers and the audit log. The player is not messaged,
   keeps the initiate role and can apply again.
5. After 48 hours undecided, the officer role is pinged once.
6. When an application is decided, withdrawn or closed, its message and any reminder are deleted
   from the channel. The record stays in the audit log.

**Initiate role:** if Discord onboarding gives newcomers an initiate role so they can see the
applications channel, set it on the guild. The bot removes it on approval or `/addplayer`, keeps
it on denial, and never gives it out.

---

## Roster checks by game

| Game | Checker | Source | Link with | Players matched by | Lists unregistered members | Tracks joins/leaves |
| --- | --- | --- | --- | --- | --- | --- |
| Star Trek Fleet Command | `stfc` | stfc.pro (page read, cached 10 min) | Alliance ID or stfc.pro URL + `server` | Name, ignoring case and a leading `[TAG]` | Yes | Yes |
| Star Wars: Galaxy of Heroes | `swgoh` | swgoh-comlink (built in) | Guild ID, or any member's ally code | Ally code (name if none on record) | Yes | No |
| World of Warcraft: Forever | `wowforever` | Battle.net API | Exact guild name + `region` (us/eu/kr/tw) | First name + surname | Yes | Yes |
| EVE Online | `eve` | CCP ESI (no key) | Exact corp name, or `alliance:Alliance Name` | Character name | No (EVE hides member lists) | No |

Notes:

- **STFC:** the link is refused if stfc.pro shows the alliance on a different server, and every
  check repeats that test. Members listed under another home server still match and are flagged.
- **SWGOH:** requires `ENABLE_COMLINK=true`. Confirmed working against the built-in Comlink
  (Nov 2026). A failed guild lookup is retried once after 10 seconds before it is reported.
- **WoW: Forever:** Blizzard had not documented the API when this was built (Nov 2026); the
  layout is a best guess. Characters only appear from level 10 and after logging out.
- **EVE:** CCP data can lag up to about an hour. Confirms the character is in the corp, not that
  the Discord user owns it. Not yet tested live.

---

## Daily checks

Runs at `ROSTER_CHECK_TIME` (default 08:00 Pacific) for every guild that is linked, has an
officer channel and has `/guild dailycheck` on.

1. **Mismatch report** (only posted when something is wrong): role holders not registered,
   registered players missing the role, registered names not found in game, a count of in-game
   members not registered, and failed lookups.
2. **Guild changes** (STFC, SWGOH and WoW: Forever): who joined and who left the guild in game since the
   last snapshot, with their Discord names if registered. Warns if more than half the guild
   appears to have left. A failed or empty lookup never counts as everyone leaving; the first run
   or a relink just sets the baseline. How many joined and left is kept for the 8:30
   [Weather Report](#weather-report).
3. **Time in guild:** each snapshot records when a character was first seen. Characters already
   there at the first snapshot show "at least ..." in `/whois` and `/player stats`. The first
   snapshot is also taken when one of those commands is used.

### Level-60 announcements (every 15 minutes)

Separate from the daily check. For every WoW: Forever guild that is linked and has a **welcome
channel** (`/guild channels`), the bot reads the in-game roster every 15 minutes and remembers each
character's level.

- **Who is announced:** a character that an earlier scan saw below level 60 and who is now 60. Anyone
  already 60 at the first scan, or who joins the guild at 60, is not announced and not ranked (their
  death count would include deaths after 60). The first scan of a guild, and the first scan after
  `/guild link` changes the link, only records levels.
- **The post** (in the welcome channel): "LEVEL 60 REACHED", name, faction, race and class; deaths on
  the way up (not counting battlegrounds); quests completed (a count); "You're currently #N of M level
  60s" with how far they are from the next place; the top three and the player's own spot; and a
  flavor line that depends on the result (first place, podium, mid-pack, last place once 4 or more are
  ranked). The player is pinged if registered and still in the server; an alt pings its owner.
- **Quest ranking:** the post also shows where they stand on a most-quests board (top three plus their own spot), counted when the character reached 60; equal counts: first to 60 ranks higher. A character with no quest count is left off that board. `/questboard` shows the top three plus the person running it.
- **Honorable kills ranking:** the post also shows the character's honorable kills before 60 (the "Total Honorable Kills" statistic) with their place on a most-honorable-kills board, same rules as the quest board. Characters announced before this was added have no count and are left off. `/honorboard` shows the top three plus the person running it.
- **Champion roles:** each leaderboard's top spot can hold a Discord role (set with `/guild champions`):
  **WoW Champion of Death** (fewest deaths), **WoW Questing Champion** (most quests) and **WoW PVP Champion**
  (most honorable kills). The bot gives the role to the player who is top of the board and takes it from
  everyone else, right after each new level-60 record and again on every 15-minute scan. When the new level 60
  takes a top spot, the announcement adds a "👑 Champion" line ("You're now the current WoW Questing Champion")
  and tags the role (a tag in an embed never pings anyone). An alt's win goes to its owner. If the top
  character is not registered, or their owner has left the server, nobody holds the role. **Use roles made
  just for this:** the bot removes a champion role from everyone but the current champion, so `/guild champions`
  refuses member, officer, initiate and other guilds' champion roles, `@everyone` and integration roles. The
  bot needs Manage Roles and its own role must sit above the champion roles.
- **Ranking:** fewest deaths first, counted at the moment the character reached 60. Equal deaths: the
  one who got there first ranks higher. Alts are ranked as separate characters. Players who later
  leave the guild stay on the board. `/deathboard` shows the whole list.
- **Safety:** a failed roster or statistics lookup never loses anyone; the character is picked up on a
  later scan. If the post itself fails, it is retried on the next scan. Nothing is posted twice.
- **Deaths and battlegrounds:** Blizzard has not documented Forever's statistics. The bot reads
  "Total deaths" and subtracts battleground death statistics it can recognise. Battle.net only lists a
  statistic once it is earned, so a character with no battleground death statistic has had none and the
  total is used as is. Run the `--stats` test above and, if names
  differ, set `DEATHS_STAT` / `DEATHS_BG_STATS` / `QUESTS_STAT` in `.env`.

---

### Events (WoW: Forever)

Officer+ of a guild and admins can run events that rank who gains the most of a statistic over a
period they control. Commands: see [`COMMANDS.md`](COMMANDS.md#events-event-wow-forever).

- **Lifecycle:** `/event create` (name, what to track, end time, optional reward and sponsor; `start_now` starts it
  at once) → `/event start` → the bot ends it at the end time (checked every minute) and posts the results.
  `/event end` ends it early; `/event edit` changes the end time. An event whose end time passes before it
  was started can't be started until the end time is changed.
- **End times** are typed in Pacific time (`2026-12-10 20:00` or `2026-12-10 8:00 PM`; set `EVENT_TIMEZONE`
  to use another zone) and shown in posts as Discord timestamps, so each player sees their own local time.
  If the bot is offline at the end time, it ends the event as soon as it is back, counting up to then.
  Events created before end times existed have none and only end with `/event end`.
  `/event cancel` drops an event that hasn't ended. Several events can run at once, for the same guild
  or different ones. The guild needs an in-game link (`/guild link`) and a welcome channel.
- **Tracked statistics:** honorable kills, quests completed and creatures killed (one, or all three).
- **Sponsor:** optional in-game name, typed as text. Posts show "Sponsored by <name>"; it is never a
  Discord mention, so nobody is tagged.
- **Rules:** the start announcement and `/event status` end with a 📋 Rules section: only level 10+
  characters count, numbers update when you log out (relog to be counted), and you must be in the
  guild in game. The final results leave it out.
- **Who counts:** every character on the in-game roster, registered or not; alts are ranked as their
  own characters and shown as "alt of @owner". Characters below level 10 aren't visible to Battle.net.
- **How gains are counted:** `/event start` records each character's totals; the bot refreshes every
  running event every 15 minutes, and `/event end` takes a final reading. A character's gain is its
  latest total minus its total when the bot first saw it during the event, so someone who joins the
  guild (or couldn't be read at the start) counts from the first refresh that sees them. Characters
  who leave the guild keep their last numbers. Only characters that gained something are ranked;
  equal gains share a rank.
- **Posts:** the start announcement and the final results go to the guild's welcome channel. The
  start announcement tags the guild's member role (only pinged if the role is mentionable or the bot
  has the **Mention @everyone, @here and All Roles** permission). The results show the top five per
  statistic, and the message names the winner of each statistic (everyone tied for first), tagging
  them if registered and still in the server (an alt's win tags its owner). `/event status` shows the
  top five plus the caller's own characters further down, posted publicly.
- **Battle.net delay:** a character's statistics only update when they log out, so someone online at
  `/event start` has a starting total from their last logout, and activity after their last logout
  before `/event end` isn't counted. Ask players to log out shortly before the start and the end.
- **Relinking:** if `/guild link` changes the guild's link during an event, refreshes stop for that
  event and `/event end` uses the numbers from before.

### Rank ladder (WoW: Forever)

Per-character guild ranks earned from in-game progress, promoted once a week. The bot's database is the
official rank list. Commands: see [`COMMANDS.md`](COMMANDS.md#rank-ladder-ladder-rank-progress-wow-forever).

| # | Rank | Needs (each rank includes the ones below) |
| --- | --- | --- |
| 1 | Frostling | Joined (the guild's member role) |
| 2 | Pupil | Level 20 |
| 3 | Scholar | Level 40 + 14 days in the guild |
| 4 | Rimewalker | Level 50 + 30 days |
| 5 | Snowcaller | Level 60 |
| 6 | Glacial Adept | Level 60 + 50% raid attendance **or** 1 max-rank profession |
| 7 | Frostkeeper | 50% raid attendance + 2 max-rank professions |
| 8 | Frostsage | Frostkeeper + led 5 events (`/ladder lead`) |
| 9-10 | Icewarden, Headmaster | Appointed by an admin (`/ladder set`) |

- **Setup:** an admin creates a role for ranks 2-10 and links each with `/ladder roles` (the bot's role must
  be above them). The guild needs an in-game link, a welcome channel, an officer channel and the daily
  check on (it tracks time in the guild).
- **Saturday update:** an officer exports the **Roster** CSV from GuildOS and runs `/ladder update` with it (or
  uploads it on the web page). Before 12:00 PM Pacific on Saturday it is held and runs by itself at noon; later, if the
  week hasn't been applied yet, it runs at once. The preview lists promotions, silent inactive drops, rejoin resets and
  who qualifies but is held; with no CSV, or when the week already ran, **Apply** saves it and **Cancel** (or ignoring it
  for 15 minutes) changes nothing. No CSV by noon: start it with `/ladder run` or **Run promotions now** on the web page.
- **One rank per week:** the promotion week runs Saturday 12:00 PM to Saturday 11:59 AM Pacific
  (`EVENT_TIMEZONE`). A character moves up at most one rank per week, even if it qualifies for more, and
  everyone starts at Frostling. Running the update twice in a week won't promote anyone twice.
  `/ladder set ... skip_promotion:Yes` holds one character back for the current week.
- **Activity:** a promotion needs the character online in the last 7 days, from GuildOS's `LastSeen`. An
  empty `LastSeen` is "unknown" and doesn't block (the preview counts these). A `LastSeen` more than 30
  days old drops the character **one rank per Saturday update**, without a public post, until it reaches the
  highest of Pupil to Snowcaller it still meets: level and time in the guild don't go down, so in practice only
  Glacial Adept, Frostkeeper and Frostsage drop, down to Snowcaller. Appointed ranks are never dropped, and nobody is
  dropped while their level or time in the guild is unknown. Rejoining is the only way back to Frostling.
  Officers can also mark a character inactive on the [web page](#officer-web-page).
- **Where the numbers come from:** level and roster membership from Battle.net (live); professions from
  Battle.net for characters going for Glacial Adept and above (a max-rank profession is skill 300); time in
  the guild from the daily check's roster snapshots, counted from 2026-12-05 at the earliest; raid
  attendance (`Attendance%`) and last seen from the latest GuildOS import; events led from `/ladder lead`.
  Characters below level 10 aren't on the Battle.net roster and stay Frostling. Names in the CSV that
  aren't on the Battle.net roster are listed in the preview file and ignored.
- **Discord roles:** ranks are per character; a registered player gets the role of their highest-ranked
  character on the in-game roster and loses the other rank roles, so each player has exactly two: the
  member role (Frostling, never removed and added back if missing, so the whole guild can be tagged) and
  one rank role.
  Characters of unregistered players are promoted too and shown as "(unlinked)" in the post.
- **In game:** Battle.net can't change in-game ranks; the officer-channel summary lists every rank to set.
- **Leaving:** a character's history is kept. If it rejoins later (its time in the guild restarts), the
  next update puts it back at Frostling (appointed ranks are kept); the preview lists these.
- `/rank` and `/progress` work any time and use the live roster, professions and the last import.

### Weather Report

Every morning at 8:30 Pacific (`WEATHER_REPORT_TIME`) the bot posts yesterday (midnight to midnight
Pacific) as a snowy weather report, in an icy-blue embed titled **Arctic Academy Weather Station**. It is set
up on the [web page](#officer-web-page) under **Settings → Weather Report**, and is off until turned on there.

| Line | Counts |
| --- | --- |
| 🌡️ Activity reading | Messages from people in every text channel, thread and forum post the bot can read, except staff channels (see below). The busier the day, the warmer: 🥶 Deep freeze (−35 to −25°C), ❄️ Frigid (−25 to −15°C), 🌨️ Crisp (−15 to −5°C), ☁️ Mild (−5 to +2°C), ☀️ Thaw (+2 to +5°C). The temperature slides within each step as the count climbs; Thaw tops out at +5°C at twice the last count. The four message counts where it moves up a step are set on the Settings page (default 25, 100, 300, 750). |
| 🎙️ Voice | How many people spent how long in voice, e.g. "🎙️ **12** people spent **9h 40m** in voice", with the busiest voice channel under it. Only public voice channels that aren't left out; never stage channels, the AFK channel or bots. Only totals are shown, never who was in voice. |
| 👋 New members | People (not bots) who joined the Discord server and are still in it. |
| 🎓 Joined a guild | Players approved through an application or added with `/players add`, per guild. `/linkname` isn't counted (those players already had the role). |
| 🔴 Live streams | Only shown when a **Live stream channel** is set (Settings → Weather Report): the number of new messages posted there yesterday, bots and webhooks included, one per stream. |
| 🏅 Promotions | Only shown when a **Rank-up channel** and **Rank-up bot user ID** are set (Settings → Weather Report): who the other rank-up bot (Icecrest) promoted yesterday, e.g. `🏅 Promotions: @Joshuamaximus > Tundra Thief, @Frost Forever > 23`. The player is the first @mention in the bot's embed; after the `>` comes the rank's title (the first bold text on the line that mentions the player), or the rank number ("is now Rank 23") for ranks without a title. Only that bot's messages in that channel count. Someone promoted twice shows their latest rank; members who have left are left out; after 6 names the rest become "and N more". |
| 📸 🎬 💬 Watched channels | A channel, a thread, a forum or a whole category, counting **images** (image files), **videos and links** (any link, plus video files), **messages**, **voice** (time in voice and how many people), or **all** of them. A channel gets one line, e.g. "🎬 **2** videos shared in #music-and-videos". A category gets a small block: its name (decorative bars like ═══ are left out), one indented row for each count, and its most active channel if one clearly leads, e.g. "📂 **Glacial Garden**" / "└ 📸 **7** images" / "└ 💬 **40** messages" / "└ most active: #snowscapes". Several watches on one category share its block. A channel or forum includes its threads and posts, and a category every channel, thread and forum post in it (ones added later too). A watched channel whose busiest spot was one of its threads adds "(most active: Raids)"; a category's "most active" can be a thread. Parts with nothing are left out. Watches are counted even in private or left-out channels. |
| 🔥 Busiest channel | The public channel with the most messages. |
| 🎭 Top Emotes | The three emoji used most yesterday, most to least, with no counts: `🎭 Top Emotes: ❄️😂👌`. Counts emoji typed in people's messages and emoji reactions on them, one per use, in the channels the overall count covers (bot messages are ignored, so the bot's own ❄️ doesn't count). Standard emoji and **this server's** custom emoji count; a typed ✔ or ™ without the emoji marker doesn't. A tie goes to the emoji seen first. Gemini is never told the emoji. |
| 🏆 Most reacted | The public message with the most reactions, with a jump link (the earliest wins a tie). |

- A line with nothing to report is left out; on a day with nothing at all, nothing is posted.
- **Left out of the overall count:** each guild's officer and applications channels, the audit log channel,
  and anything added to the exclude list on the Settings page (a channel, thread, forum, or a category for all its
  channels). Leaving out a channel, forum or category leaves out its threads too.
- **Public** means @everyone or any guild's member role can see the channel (a thread or forum post when its channel
  is, unless it is a private thread). Staff channels are never named: the busiest channel and most reacted message
  only come from public channels. Bot posts and system messages aren't counted.
- **Voice:** voice channels' text chat counts like a channel, but only when the voice channel is public. Time in
  voice is logged as people join, move and leave (Discord keeps no history of it), and warms the activity reading:
  every 5 minutes in voice counts as one message. A **Voice** watch on a voice channel or category shows
  "🎙️ **4h 10m** in voice (5 people)" (a category also names its voice channel with the most time); an **All**
  watch adds the same row to its images, links and messages. A Messages watch counts messages only. After a restart the bot catches up with who is in voice; time while it was down is
  counted for people who stayed, not for people who left. The log only keeps 30 days.
- **Threads and forum posts** count as channels of their own: one can be the busiest channel, hold the most reacted
  message, or be named as a category's most active. Open threads and ones that archived since yesterday are both
  read. Public threads need the same View Channel and Read Message History as their channel; private threads also
  need **Manage Threads** on the bot's role (or the bot added to the thread), otherwise they're skipped.
- The post never pings anyone.
- **Quips:** the lines are plain facts. The only flavour text is an opener, one quip about the day as a whole
  (matching the temperature: still and cold when quiet, warm and lively when busy) and a sign-off. With
  **AI quips** on and `GEMINI_API_KEY` set, Gemini writes them fresh every day. It is only sent the counts,
  channel names, the date and any holiday (no usernames, no message text); the bot strips mentions, links and
  markdown from what comes back, and throws out any part with a number in it, since the bot states every number
  itself. If Gemini fails or there is no key, the built-in text is used.
- **Send a test report now** on the Settings page posts yesterday's report in the audit log channel.
- Channels the bot can't see (Discord shows them to it as `___hidden___`) are skipped; the Weather Report tab says
  how many there are. They are left out of the Settings dropdowns unless **Show channels the bot can't see** (top of
  the Settings page, remembered until unticked) is ticked; then they are listed as "🔒 hidden channel …1234" (the end
  of the channel id, since Discord gives them all the same name). A watch or exclusion can be set on one in advance and
  starts counting once the bot can see it; a channel the bot has to post in can't be one. See troubleshooting.
- Needs the **Message Content Intent** (see [Discord setup](#create-the-application-once)), and View Channel
  and Read Message History in the channels it counts.

### Officer web page

An optional web page at `WEB_BASE_URL` (e.g. `https://frostgate.stormburst.ca`), served by the bot itself on
port 8094. It only starts when `WEB_BASE_URL`, `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET` and
`WEB_SESSION_SECRET` are all set.

- **Login:** "Log in with Discord" (Discord only tells the bot who you are; scope `identify`). Bot admins
  (Manage Server or the `/config adminrole` role) and members with the **Administrator** permission get in;
  everyone else sees "No access". It is checked on every page load, so losing the role locks you out at
  once. Logins last 7 days; "Log out" ends one.
- **Settings** (link next to each server's name), in tabs:
  - **Server:** audit log channel, stats channel and admin role (as `/config`; only members with Manage
    Server can change the admin role).
  - **Weather Report:** on/off, report channel, **Live stream channel**, the **Rank-up channel** and **Rank-up bot user ID** (for the Promotions line), AI quips on/off, the activity thresholds, **Send a test
    report now**, the **watched channels** (add a channel or category and what to count: Images, Videos and links, Messages, Voice or All; change what a watch counts with its dropdown and **Change**; or remove one), and
    the **exclude list** (shows what is always left out; add or remove other channels or categories).
  - **Welcome:** pick a guild to see a preview of its welcome message, edit it, reset it to the standard wording or
    send a test copy to the audit log channel (same message and limit as `/guild welcome`).
  - **Guilds:** pick a guild, then its member, officer, Officer+ and initiate roles and its applications,
    welcome, officer and Join/Leave panel channels. Saving follows the same rules as `/guild roles` and
    `/guild channels`: a new role is moved onto everyone holding the old one, officer roles can't be the
    member role, and a channel that is set can be changed but not cleared. Picking another panel channel
    posts a new Join/Leave panel there and deletes the old one. Pending applications stay where they were
    posted; new ones go to the new applications channel.
  - **Audit log:** every action the bot records for the server, newest first: when (Pacific), action, who, target
    and details, the same entries the audit channel in Discord shows. They are kept in the database whether or
    not an audit channel is set. 50 per page (**Newer** / **Older**), a filter by action, and the usual search and
    column sorting for the page shown. Also linked from each server's heading on the Guilds page. Read only.
  - Every change goes to the audit log, marked "(via the web page)".
- **Guilds:** every guild of each server you can manage, with each registered player's Discord name,
  in-game name and alts. Every table has a search box and sorts by any column when its header is clicked.
- **WoW: Forever guilds** also show:
  - **Saturday update:** **Upload GuildOS Roster CSV** (held until Saturday noon Pacific, or run at once when the
    week hasn't been applied; same rules as `/ladder update`), **Preview without a new CSV** (reuses the last import,
    with **Apply**), a status line for a held CSV with **Cancel held CSV**, and **Run promotions now** (held CSV, else
    the last import). Applying does exactly what the command does (promotion post, officer summary, roles). A preview
    expires after 15 minutes.
  - **Roster:** one table merging the Battle.net roster with the bot's registrations: character, main or
    "alt of <main>" (or "unlinked"), Discord name, level, rank, status, a rank dropdown with **Set rank** and a **Mark inactive / Mark active**
    button. Registered characters Battle.net doesn't list (under level 10, not logged out yet, or gone from
    the in-game guild) are shown greyed out as "Not on the in-game roster". A marked character counts as last seen 7 days before the mark
    (it overrides GuildOS's `LastSeen`): it can't be promoted, and once that reaches 30+ days it drops one
    rank per Saturday update, shown in the preview first (never below what its level and time in the
    guild earn). It stays marked until Mark active is pressed. Every toggle goes to the audit log.

  - **Set rank:** pick a rank in a character's dropdown and press **Set rank** (same as `/ladder set rank`:
    the rank is saved at once and Discord roles follow, it is not counted as that week's promotion, and the next
    Saturday update works from the new rank). Any rank can be set, Icewarden and Headmaster included.
  - **Skip all promotions this week:** a button in the Saturday update box (and **Allow promotions again**). While
    on, the Saturday update makes no promotions and no inactivity drops for the guild until the promotion week ends
    (Saturday 12:00 PM Pacific); the preview says so. A preview made before the skip applies without its
    promotions and drops (rejoin resets still apply). Website only; `/ladder update` respects it. Logged in the audit log.
  - **Applied Saturday updates:** the latest updates with when, who applied them and what they changed.
    **Void this update** (website only, on the latest one that isn't voided) puts every character it changed
    back on the rank it had, clears their promotion and drop marks so the update can be **run again** (upload
    or "preview without a new CSV", then Apply), fixes their Discord roles and deletes the promotion post in the
    welcome channel (the officer-channel summary stays). A character whose rank changed since (set by hand or
    by a later update) is left alone and named in the result. Voided updates stay in the list, and the
    promotion post can only be deleted for updates applied after this was added. Both actions go to the audit log.

**Setup**
1. Discord developer portal → your application → **OAuth2**: copy the **Client ID** and **Client Secret**
   into `DISCORD_CLIENT_ID` / `DISCORD_CLIENT_SECRET`, and add the redirect `<WEB_BASE_URL>/callback`
   (e.g. `https://frostgate.stormburst.ca/callback`). If the address changes, update both `WEB_BASE_URL`
   and the redirect.
2. `WEB_SESSION_SECRET`: at least 32 random characters, e.g.
   `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Changing it logs everyone out.
3. Nginx Proxy Manager: proxy host `frostgate.stormburst.ca` → `http://192.168.10.35:8094`, with an SSL
   certificate and **Force SSL** on.
4. Rebuild the container (`docker compose up -d --build`). The log says "Officer web page listening on
   port 8094" when it is running, or which value is missing.

---

## Welcome message placeholders

| Placeholder | Becomes |
| --- | --- |
| `{member}` | Mention of the new player |
| `{ingame_name}` | Their in-game name |
| `{guild}` | The guild's name |
| `{game}` | The game's name |
| `{level}` | Their in-game level from the roster check at approval (STFC, WoW: Forever, SWGOH; "unknown" if not found) |

Channel mentions such as `<#123456789>` can be pasted in as they are.

---

## Maintenance and troubleshooting

| Problem | Fix |
| --- | --- |
| Bot won't start: `DISCORD_TOKEN is not set.` | Fill in `.env`, then `docker compose up -d`. |
| Bot doesn't give or remove roles | Its role is below the role it manages; move it up in Server Settings → Roles. |
| Bot doesn't post in a channel | Add the bot's role to that channel with View/Send/Embed/Read History. The log names the guild and game, e.g. `Could not post roster check for Name (Game): 403 Forbidden (error code: 50001): Missing Access`; 50001 means the bot can't see the channel at all. |
| Commands missing | Wait a few minutes and restart Discord. Check the log for `Synced N commands`. |
| Commands listed twice | Restart the bot; it removes old per-server commands on start. |
| STFC check "blocked" or "failed" | Set `BROWSERLESS_URL` (and token) in `.env`, restart. |
| SWGOH check fails | Check `ENABLE_COMLINK=true` and the log for `Built-in Comlink is listening`. Then look for `rolebot.swgoh: Comlink answered HTTP 400`: it carries Comlink's own reason. An occasional failure is the game's servers not answering and clears on the next check. |
| WoW: Forever "not found" for a new character | Must be level 10+ and have logged out once. Use the `--raw` test to see Blizzard's fields. |
| No level-60 announcement | The guild needs an in-game link and a welcome channel, and the character must have been seen below 60 by an earlier scan. Check the log for `Level 60 record ... not available yet`. |
| Level-60 deaths look too high | Battleground deaths weren't recognised: run the `--stats` test and set `DEATHS_BG_STATS`. |
| Bot won't connect after an update: `PrivilegedIntentsRequired` | Switch on **Message Content Intent** (and Server Members Intent) under Bot → Privileged Gateway Intents in the developer portal, then restart. |
| No Weather Report | Check it is on with a channel (Settings → Weather Report), then the log for `Weather Report:` lines. Nothing is posted on a day with nothing to report; **Send a test report now** shows what it would post. |
| Channels show as `___hidden___`, or the Settings page says the bot can't see some channels | Since November 16, 2026 Discord hides channels from a bot that can't view them (name `___hidden___`). A server-level "View Channel" on the bot's role is **not** enough where the channel or category denies @everyone: that channel override wins. Add the bot's role to the category's (or channel's) permissions with ✅ View Channel and ✅ Read Message History. Seeing them through another role (a guild's member role) doesn't help unless the bot holds that role. |
| Weather Report quips never change | `GEMINI_API_KEY` isn't set or Gemini is failing: the log says `Weather Report: Gemini ...` with the reason. |
| Any command error | The user sees "Something went wrong ... It has been logged"; read `docker logs arctic-role-bot`. |

**Backups:** copy `/mnt/user/appdata/arctic-role-bot/bot.db` (stop the container first for a
guaranteed clean copy).

**Updating Comlink:** change `COMLINK_VERSION` and `COMLINK_SHA256` at the top of the
`Dockerfile` (both on the swgoh-comlink releases page), then rebuild.

---

## Development

```bash
pip install -r requirements.txt pytest
python -m pytest -q                          # no token or network needed
DISCORD_TOKEN=... DB_PATH=./bot.db python -m bot
```

Layout:

| Path | Contents |
| --- | --- |
| `bot/main.py` | Startup, config, global command sync, error handling |
| `bot/db.py` | All tables and schema migrations |
| `bot/common.py` | Permissions, role changes, audit log |
| `bot/tenure.py` | Roster snapshots and time-in-guild |
| `bot/level60.py` | Level-60 rules: who counts, ranking, flavor lines, announcement layout |
| `bot/champions.py` | Champion roles: who holds each leaderboard's role and keeping the roles in sync |
| `bot/comlink_proc.py` | Runs the built-in swgoh-comlink |
| `bot/cogs/` | One file per command group: `settings`, `games`, `guilds`, `officers`, `applications` (join flow), `players` (roster tools, `/whois`, `/linkname`), `alts`, `player` (`/player stats`), `rostercheck` (daily and on-demand checks), `level60` (15-minute scan and `/deathboard`) |
| `bot/checkers/` | One file per game API: `stfc`, `swgoh`, `wowforever`, `eve` |
| `docker/fetch_comlink.py` | Downloads and verifies Comlink during the image build |
| `tests/` | pytest suite |

---

## Changelog

Newest first. **Add an entry here for every change to the bot**: the date, what changed, any new
or changed commands, and any setup steps (new `.env` values, rebuild needed, Discord permissions).

### 2026-12-18 (weather report: rank-ups in the newer message layout)
- Promotions were never found because Icecrest posts its rank-ups in Discord's newer message layout (a container with a
  coloured bar and thumbnail). It looks like an embed but isn't one, so the bot saw no text. The bot now reads rank-up text
  from embeds, from the newer layout's text blocks and from plain message text.
- The rank-up line in the log and in the test-report result now also names any other bot or webhook posting in the rank-up
  channel, with its ID, so a wrong Rank-up bot ID is easy to spot.
- Rebuild to get it; no setup changes.

### 2026-12-17 (web page: bot avatar as the logo)
- The web page uses the bot's own Discord profile picture as the browser-tab icon and as a round logo left of "Frostgate" in
  the header. It is fetched from Discord (`/logo.png`, no login needed) and kept until the avatar changes, so changing the
  bot's picture in the developer portal updates the site by itself (a browser may cache it for up to an hour). If the picture
  can't be fetched, the logo is simply left out. No setup; rebuild to get it.

### 2026-12-17 (weather report: Promotions, Top Emotes, change from the day before)
- The Weather Report gets two new lines. **🏅 Promotions** lists who the rank-up bot promoted yesterday (`Name > Title`, or
  `Name > 23` for ranks without a title). **🎭 Top Emotes** shows the three most used emoji, most to least, with no counts
  (typed in messages plus reactions; standard emoji and this server's custom emoji).
- New settings under **Settings → Weather Report → Promotions**: the **Rank-up channel** and the **Rank-up bot user ID**
  (right-click the bot, Copy User ID). The Promotions line needs both. The bot reads that channel's history at post time;
  nothing new is stored about messages.
- Setup: `git pull` + `docker compose -p frostgate up -d --build` (adds two columns to the `weather` table by itself).
  No `.env` changes and no new Discord intents (Message Content is already on). Then fill in the two settings.
- The temperature now shows the change from the previous report, e.g. `-8°C, Crisp (+3° from the day before)`. The bot saves each
  real report's temperature; the comparison is left out when there is none for the day before (the first report, a skipped day)
  and test reports never save one. Rebuild adds the two columns by itself.
- The **Rank-up bot user ID** field also accepts the bot's application ID: a message counts when either its author's ID or its
  application ID matches (they are usually the same number, but not always).
- **Send a test report now** also says what the rank-up read found (messages on that day, how many were from the bot, promotions
  read), and the same line goes to the bot's log. Remember the report covers **yesterday**, so a test run shows the day before today.
- No slash commands changed.

### 2026-12-17 (web page: Welcome tab)
- New **Welcome** tab under Settings, with a subtab for each guild. It shows a Discord-style preview of the guild's
  saved welcome message (sample values: you for `{member}`, "ExamplePlayer", level 42) and lets you edit it: the
  placeholder list, a character counter (limit 1500, as in the pop-up), **Save**, **Reset to standard wording** (shown
  once a guild has its own message) and **Send a test welcome**, which posts the saved message in the audit log channel,
  never the welcome channel. The preview shows the saved message and refreshes on Save. Saving an empty box or the standard
  wording resets it. Changes are audit-logged "(via the web page)", the same as `/guild welcome`. A note appears when the
  guild has no welcome channel.
- The editor and the preview sit side by side (stacked on narrow screens), with the buttons underneath. **Reset to standard 
  wording** is a red button that asks for confirmation first, since it permanently deletes the guild's custom message.
- The whole web page now uses the width of wide screens (16:9 monitors, from 1280px up, to 1840px) and falls back to the
  narrower layout on smaller ones.
- No new commands, no `.env` values; rebuild only (`git pull` + `docker compose -p frostgate up -d --build`).

### 2026-12-16 (weather report: tick what a watch counts)
- A watched channel or category's **Counts** is now a dropdown of checkboxes (Images, Videos and links, Messages, Voice)
  instead of a single choice, so a watch can count any mix, e.g. Messages + Voice without Images. The same dropdown is on
  the Add form and on each row (with **Change**). The report looks the same as before: a watch with one thing ticked shows
  as it always did; with several ticked it is one line (or one block) listing only the ticked counts, like the old
  "All" line. "All" is gone from the page: existing "All" watches keep working and show all four boxes ticked.
- The report has a blank line between the general facts (activity, members, voice, guild joins, live streams) and the
  first watched channel or category.
- The checkbox list opens against the window, so it isn't cut off in the last row of a table (it opens upward when
  there's no room below).
- No commands changed (this is web page only). Setup: rebuild only (schema v27 migrates on start; it drops the kind
  CHECK on `weather_watches` and keeps every watch).

### 2026-12-12 (weather report: live streams, no roster line)
- The Weather Report no longer has the "In-game roster changes" line (the daily check still reports roster changes to the
  officer channel). New Discord members and "players officially joined a guild" stay.
- New **Live stream channel** setting (Settings → Weather Report). When set, the report gets a "🔴 N live streams" line:
  the number of new messages in that channel yesterday (bots and webhooks count, since stream posts usually come from
  one). With no channel set, or no streams, there is no line. Setup: rebuild only (schema v26 migrates on start).

### 2026-12-12 (automatic Saturday promotions)
- The Saturday update now runs by itself. A GuildOS CSV uploaded (website or `/ladder update roster:`) on **Saturday before
  12:00 PM Pacific** is held and the update runs at noon (the plan is rebuilt then); **after noon**, if this promotion week
  hasn't been applied yet, the update runs as soon as the file is read (no Apply step). If the week was already applied (and not
  voided), or there is no CSV, you still get the preview with **Apply**.
  Note: this applies Sunday to Friday too whenever the week hasn't run, so a missed Saturday isn't a dead end.
- No CSV by noon: nothing happens until a CSV is uploaded or someone starts it by hand: **Run promotions now** on the guild
  page, or the new `/ladder run [guild]` (uses the held CSV, else the last import). **Cancel held CSV** on the page or the new
  `/ladder cancel [guild]` removes a held file. The guild page shows whether a CSV is waiting. The skip-week button still wins.
- If the automatic run fails, the officer channel is told at once; it retries once 15 minutes later and reports again if that
  fails too (then use `/ladder run`).
- Held CSVs are stored in the database (table `ladder_pending`, schema v25, migrates on start) so they survive a restart.
- Web page tidy-up: the Saturday update panel is laid out in rows, with a **?** tooltip beside Run promotions now, Skip all
  promotions and the CSV upload instead of paragraphs of text; in the roster, **Set rank** sits right of the rank dropdown.
- New commands: `/ladder run`, `/ladder cancel` (re-sync commands happens on start). Setup: rebuild only
  (`docker compose -p frostgate up -d --build`), no new `.env` values.

### 2026-12-12 (skip all promotions and drops for a week, web page)
- WoW: Forever guild pages: **Skip all promotions this week** / **Allow promotions again** (website only, no command).
  Lasts for the current promotion week; inactivity drops are skipped too. Database schema v24 (`guilds.promotions_skipped_at`);
  rebuild the container, no new `.env` values.

### 2026-12-12 (set ranks and void a Saturday update on the web page)
- WoW: Forever guild pages on the [officer web page](#officer-web-page): a **Set rank** dropdown on every
  roster row, and an **Applied Saturday updates** list with **Void this update** for the latest update. Voiding
  restores the old ranks, clears the promotion marks so the update can be rerun, fixes Discord roles and deletes
  the promotion post. Website only: no new command.
- Database: schema v23 adds `ladder_runs` (one row per applied update, with the promotion post's message ids);
  earlier updates are filled in from the rank history. Rebuild the container; no new `.env` values.

### 2026-12-11 (web page redesign and Audit log)
- The header has **Guilds** and **Settings** links (Settings goes straight to your server's settings, or lists the servers you manage).
- The [officer web page](#officer-web-page) has a new look ("Polar Night": deep navy, faint aurora, mint for
  actions and positive states, violet for inactive, rose for removing). Guilds are cards, roster status is a
  coloured tag. Headings and text use the Sora and Hanken Grotesk fonts from Google Fonts (the page falls back
  to the system font if they can't load). No new commands, `.env` values or dependencies.
- New **Audit log** tab under Settings (read only): the bot's audit entries as a table, newest first, with an
  action filter and paging. Linked from each server's heading on the Guilds page.
- Setup: rebuild the container (`docker compose up -d --build`) so the page picks up the change.

### 2026-12-10 (Weather Report and Settings page)
- New daily [Weather Report](#weather-report) at 8:30 Pacific: an activity temperature (busier is warmer, a very
  busy day thaws above 0°C; time in voice warms it too), time spent in voice and by how many people, yesterday's new members, guild joins, in-game
  roster changes, watched channels or categories (images, videos and links, or messages; a category names its
  busiest channel), busiest channel and most reacted message, as a snowy
  forecast with quips (written fresh by Gemini when `GEMINI_API_KEY` is set). Off until turned on in Settings.
  The overall count covers every readable channel, thread and forum post (each thread or post as a channel of its
  own) except officer and applications channels, the audit log and an exclude list. Watches and the exclude list can
  name a channel, thread, forum or category. For private threads give the bot's role Manage Threads.
- New **Settings** on the [officer web page](#officer-web-page), in tabs: server settings (audit log, stats
  channel, admin role), the Weather Report options and a test button, and each guild's roles and channels,
  including moving its Join/Leave panel. Same rules as the slash commands; every change is audit-logged.
- The daily roster check now runs at **8:00 Pacific** (was 16:00 UTC, 9:00 Pacific), set with
  `ROSTER_CHECK_TIME`; `ROSTER_CHECK_HOUR_UTC` is no longer used. It also keeps each guild's join and leave
  counts for the report.
- No command changes. `/guild roles`, `/guild channels` and `/guild panel` work as before (their logic is
  now shared with the web page).
- Setup: **switch on Message Content Intent** in the developer portal (Bot → Privileged Gateway Intents)
  **before** deploying, or the bot can't connect. Add `GEMINI_API_KEY=` (and optionally `GEMINI_MODEL`,
  `ROSTER_CHECK_TIME`, `WEATHER_REPORT_TIME`) to `.env`; remove `ROSTER_CHECK_HOUR_UTC`. `tzdata` must be
  2026.2 or newer (British Columbia on UTC−7 all year). Database upgrade to versions 18 to 22 (runs
  automatically; a Garden or videos channel saved before watches existed becomes a watch, and version 20 lets
  watches count All, version 21 adds the voice log, version 22 lets watches count Voice). Rebuild the container.

### 2026-12-08 (dungeon probe)
- New self-test flag `--dungeons` on the WoW: Forever checker: shows the dungeon/raid statistics and
  encounter endpoints Battle.net returns for a character, to plan a dungeon-run check.

### 2026-12-10 (web page roster and update without a CSV)
- Web page: WoW: Forever guilds show one merged roster (Battle.net characters and registered mains and alts);
  every table has a search box and click-to-sort columns.
- Saturday update without a new GuildOS file: the web page's **Preview without a new CSV** button, and
  `/ladder update` with no `roster` attached, reuse the last import's attendance and last seen (kept with
  their original import date). Rebuild the container.

### 2026-12-09 (inactive drops one rank per week)
- An inactive character (GuildOS `LastSeen` or a web-page mark 30+ days old) now drops one rank per Saturday
  update until it reaches its floor (Snowcaller for a level 60), instead of straight to the floor. Running the
  update twice in a week won't drop anyone twice. Database upgrade to version 17 (runs automatically).
  Rebuild the container.

### 2026-12-09 (officer web page)
- New [officer web page](#officer-web-page) with Discord login for bot admins and server administrators:
  every guild's registered players (Discord name, in-game name, alts); for WoW: Forever guilds the GuildOS
  Roster upload (preview and Apply, same as `/ladder update`) and a Mark inactive / Mark active button per
  character. A marked character counts as last seen 7 days before the mark, can't be promoted, and drops
  back at the Saturday update once that reaches 30+ days.
- Setup: new `.env` values `WEB_BASE_URL`, `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `WEB_SESSION_SECRET`
  (and optional `WEB_PORT`, default 8094); add the OAuth2 redirect `<WEB_BASE_URL>/callback` in the developer
  portal; `docker-compose.yml` now publishes port 8094; point Nginx Proxy Manager at it. Database upgrade to
  version 16 (runs automatically). Rebuild the container.

### 2026-12-09 (`/rank` class)
- `/rank` reads the character's class live from Battle.net (as `/player stats` does) instead of only from the
  last GuildOS import, so it no longer shows "unknown" before the first import. Rebuild the container.

### 2026-12-08 (rank ladder)
- New WoW: Forever rank ladder with ten per-character ranks (Frostling to Headmaster) and weekly promotions,
  one rank per week (Saturday 12:00 PM to 11:59 AM Pacific). See [Rank ladder](#rank-ladder-wow-forever).
- New commands: `/ladder roles`, `/ladder update` (Saturday update from the GuildOS Roster CSV, with a
  preview and Apply), `/ladder set` (manual rank, `skip_promotion`), `/ladder lead`, `/rank`, `/progress`.
  `/config statschannel` now also limits `/rank` and `/progress`.
- Promotions are posted together in the welcome channel; inactive drops (30+ days, never below
  Snowcaller for a level 60 or the highest of Pupil-Snowcaller met) are silent and only listed in the officer channel with the in-game ranks to set.
- Setup: create the rank roles (2-10), put the bot's role above them and link them with `/ladder roles`.
  Database upgrade to version 15 (runs automatically). Rebuild the container. No new `.env` values.

### 2026-12-03 (event end times)
- `/event create` now requires `ends`, the end date and time in Pacific time (e.g. `2026-12-10 20:00`),
  which must be in the future. The bot ends the event automatically at that time (checked every minute)
  and posts the results; `/event end` still ends one early.
- `/event create` has a `start_now` option to start the event straight away.
- New `/event edit name ends` changes an event's end time. `/event start` refuses an event whose end
  time has passed.
- Posts and `/event status` show the end time with a countdown.
- New optional `.env` value `EVENT_TIMEZONE` (default `America/Vancouver`). New Python dependency
  `tzdata` (in `requirements.txt`). Database upgrade to version 14 (runs automatically). Rebuild the
  container.

### 2026-12-03 (events)
- New `/event` commands for WoW: Forever guilds: `/event create name track [reward] [guild] [sponsor]`,
  `/event start name`, `/event end name`, `/event status name`, `/event cancel name`. Officer+ and
  admins run them; anyone can use `/event status`. See [Events](#events-wow-forever).
- Tracks honorable kills, quests completed and creatures killed gained between start and end. Every
  running event is refreshed every 15 minutes; the results (top five per statistic, reward) are posted
  in the guild's welcome channel.
- Optional event sponsor (an in-game name typed as text, never a tag); the start post and `/event status` end
  with a 📋 Rules section (level 10+, relog to update, must be in the guild in game).
- `/event start` tags the guild's member role; `/event end` tags each statistic's winner. For the role
  ping, make the member role mentionable or give the bot **Mention @everyone, @here and All Roles**.
- `/config statschannel` now also limits `/event status`.
- New optional `.env` value `CREATURE_KILLS_STAT` (default `Creatures killed`).
- Database upgrade to version 13 (runs automatically). Rebuild the container to get the new commands.

### 2026-11-28 (command reference moved to `COMMANDS.md`)
- The command reference now lives in its own file, [`COMMANDS.md`](COMMANDS.md). No code changes.
- Corrected two option lists: `/game add` `checker` is optional (defaults to none), and `/guild link`
  `ingame_id` is optional (leave every option empty to unlink).

### 2026-11-26 (game named in log lines)
- Log lines that name a guild now include its game, the same way `/player whois` and the audit log do,
  e.g. `Could not post roster check for The Arctic Academy (STFC): 403 Forbidden ...`. This covers the
  daily roster check, guild change reports, level-60 scans and champion roles. Before this, guilds with the
  same name in different games could not be told apart in the log.
- No new commands or `.env` values. Rebuild the container to apply.

### 2026-11-26 (SWGOH: retry a failed guild lookup)
- Fix: when Comlink fails to load a SWGOH guild, the check waits 10 seconds and tries once more before
  reporting "Comlink couldn't load that guild". A single moment where the game's servers don't answer no
  longer skips the whole daily roster check. Applies to the daily check, `/rostercheck` and join checks.
- The bot log now records Comlink's own error text when it refuses a lookup, as
  `WARNING rolebot.swgoh: Comlink answered HTTP 400 to /guild: ...`.
- No new commands or `.env` values. Rebuild the container to apply.

### 2026-11-26 (announcement footer)
- Changed: the level-60 announcement footer now reads "Rankings are locked in at level 60 · <guild>" (it said "Ranked by fewest deaths", but the post now covers deaths, quests and honorable kills). Pull and rebuild.

### 2026-11-26 (champion roles)
- New: champion roles for the level-60 leaderboards. New admin command `/guild champions guild [death_role]
  [questing_role] [pvp_role] [clear]` sets the role for each board in one command. The top spot on the Hall of
  Fewest Deaths, the quest board and the honorable kills board holds its role (**WoW Champion of Death**,
  **WoW Questing Champion**, **WoW PVP Champion**); the role moves automatically when someone takes the top
  spot. When a new level 60 takes a top spot, the announcement adds a "👑 Champion" line and tags the role.
  `/guild info` shows the roles.
- Setup: create three roles, put the bot's role above them, give it Manage Roles, then run `/guild champions`.
  Pull and rebuild; the v12 migration adds three columns to `guilds`.

### 2026-11-25 (battleground deaths fix)
- Fixed: "(includes battleground deaths)" was shown for characters with no battleground deaths. Battle.net
  only lists a statistic once it is earned, so a missing battleground death statistic means zero, and the
  total is already outside battlegrounds. Affects `/player stats`, the level-60 announcement and
  `/deathboard`. The v11 migration corrects the flag on records already saved. Pull and rebuild.

### 2026-11-25 (`/player stats`: deaths, quests and honorable kills before 60)
- Changed: `/player stats` now shows **Deaths before 60**, **Quests Completed before 60** and **Honorable Kills
  before 60**, each with the
  character's place on its leaderboard (for example "#2 of 7 on the Hall of Fewest Deaths" and "#1 of 7 for
  most quests" and "#2 of 7 for most honorable kills"). These are the values frozen when the character reached 60, so they are the same numbers the
  level-60 announcement, `/deathboard` and `/questboard` use. Characters still levelling show "Not level 60
  yet. Currently at: 13 deaths" (and the same for quests and honorable kills) so they can compare with the boards;
  characters who were already 60 when tracking began show "Not recorded: ..." plus their current values;
  characters recorded before honorable kills were tracked show "unknown" for that one. No setup steps beyond pull
  and rebuild.

### 2026-11-25 (honorable kills)
- New: honorable kills before 60. The level-60 announcement gets an "Honorable kills before 60" section
  with the character's count and place on a most-honorable-kills board (top three plus their own spot).
  New command `/honorboard [guild]`: top three plus the person running it, posted publicly, with the same
  `/config statschannel` limit as the other boards. The count is stored when the character reaches 60.
  Characters announced before this update have no count (shown as unknown, left off the board).
- New optional `.env` value `HONORABLE_KILLS_STAT` (default `Total Honorable Kills`, the same statistic
  `/player stats` reads).
- Setup: pull and rebuild. The v10 migration adds one column to `level60`.

### 2026-11-25
- New: quests leaderboard. The level-60 announcement's "Quests completed" section now shows the player's
  place on a most-quests board (top three plus their own spot). New command `/questboard [guild]` shows
  only the top three plus the person running it if they are lower down (their main and any alts), posted
  publicly with the same `/config statschannel` limit as `/deathboard`.
  Deaths and quests were already stored when each character reached 60, so characters announced before
  this update are already on the quest board. No setup steps beyond pull and rebuild.

### 2026-11-24 (level-60 announcements)
- New: level-60 announcements. Every 15 minutes the bot scans each linked WoW: Forever guild that has a
  welcome channel and announces members who just reached 60 there: deaths on the way up (not counting
  battlegrounds), quests completed, their place in the Hall of Fewest Deaths (top three plus their own
  spot), and a flavor line that changes with the result. Pings the player if registered (an alt pings its
  owner). Only characters seen below 60 by an earlier scan count, so existing 60s and players joining at 60
  are not announced or ranked.
- New command `/deathboard [guild]`: the full ranking, 20 per page, posted publicly, limited to the same
  channel as `/player stats` when `/config statschannel` is set.
- New self-test: `python -m bot.checkers.wowforever <region> "<guild>" "<First Surname>" --stats` lists the
  death, quest and battleground statistics Battle.net returns.
- New optional `.env` values `DEATHS_STAT`, `DEATHS_BG_STATS`, `QUESTS_STAT`.
- Setup: pull and rebuild (`docker compose -p frostgate up -d --build`). The v9 migration adds the
  `level_scans` and `level60` tables. The first scan after the update only records levels. **Run the
  `--stats` self-test once on a real character** to confirm the death and quest statistic names; the
  names are not documented by Blizzard and have not been checked against the live API.

### 2026-11-24
- Added this guide (`BOT_GUIDE.md`).

### 2026-11-20
- `/whois` name search also lists the player's other characters in the same game.
- Time in the in-game guild shown in `/whois` and `/player stats`; the first roster snapshot is
  taken when either command is used.

### 2026-11-19
- `/rostercheck` lists unregistered in-game members in a paged embed.

### 2026-11-18
- Daily guild changes: reports who joined and left the guild in game (WoW: Forever, STFC).
- `/whois` and `/rostercheck` now post publicly.

### 2026-11-14 – 2026-11-15
- New `/player stats` WoW: Forever character card (class, professions, kills, Armory link).
- New `/config statschannel` to limit `/player stats` to one channel.
- New `/rewelcome` to re-send a welcome message; `/addplayer` gained `send_welcome`.
- Fix for removing players who hold the role but were never registered.

### 2026-11-13
- Alts: new `/alt add`, `/alt remove`, `/alt list`.
- New `/linkname` for members who already had a guild role before the bot.
- Officers and Officer+ now also come from holding the guild's role in Discord.
- Decided applications are deleted from the channel (kept in the audit log).
- New `/guild dailycheck` to turn a guild's daily check on or off.
- Commands are global (work in any server); old per-server commands removed automatically.
  `GUILD_ID` removed from `.env`.
- Game name added to departure messages; `/whois` and `/roster` fixes.

### 2026-11-12
- EVE Online checker (ESI); optional `EVE_CONTACT` in `.env`.
- SWGOH checker with Comlink built into the container (`ENABLE_COMLINK`).
- WoW: Forever checker via Battle.net (`BATTLENET_CLIENT_ID`, `BATTLENET_CLIENT_SECRET`).
- `/game edit`; guild names unique per game instead of per server.
- Initiate role on guilds (removed on approval / `/addplayer`).
- `{game}` and `{level}` welcome placeholders.

### 2026-11-11
- First version: games, guilds, officers, audit log, join flow with applications, manual roster
  tools, STFC roster check and daily check.
