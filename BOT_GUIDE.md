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
| **Daily checks** | Once a day, posts mismatches to each guild's officer channel, and (STFC, WoW: Forever) who joined or left the guild in game since yesterday. Also tracks how long each character has been in the guild. |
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
3. **Bot → Privileged Gateway Intents** → switch on **Server Members Intent**. The bot will not
   see members without it.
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
- **Network:** outbound only. No ports need opening or publishing.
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
| `ROSTER_CHECK_HOUR_UTC` | `16` | Hour of the daily check, UTC (16 = 8 am PST / 9 am PDT). |
| `BROWSERLESS_URL`, `BROWSERLESS_TOKEN` | empty | Fallback route to stfc.pro if plain requests are blocked. |
| `ENABLE_COMLINK` | `false` | `true` runs the built-in swgoh-comlink for SWGOH checks. |
| `COMLINK_APP_NAME` | `arctic-academy-role-bot` | Comlink's app name; keep it stable (it derives guest accounts from it). |
| `COMLINK_PORT` | `3000` | Internal port of the built-in Comlink. |
| `COMLINK_URL` | empty | Use a Comlink running elsewhere instead of the built-in one. |
| `BATTLENET_CLIENT_ID`, `BATTLENET_CLIENT_SECRET` | empty | WoW: Forever checks. Create a client at <https://develop.battle.net/access/clients>. |
| `DEATHS_STAT`, `DEATHS_BG_STATS`, `QUESTS_STAT`, `HONORABLE_KILLS_STAT` | `Total deaths`, empty (detect), `Quests completed`, `Total Honorable Kills` | Names of the Battle.net statistics the level-60 announcement reads. Only change them if the `--stats` test below shows Blizzard calls them something else. `DEATHS_BG_STATS` is a comma-separated list of battleground death statistics to subtract; empty means detect them. |
| `EVE_CONTACT` | empty | Email or Discord name CCP asks apps to send. Optional. |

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

`guild` options autocomplete; the pick list shows the game next to each guild, e.g.
`The Arctic Academy (WoW Forever)`. A bare name works when only one guild has it.

`extra` is the game's second detail: the **SWGOH ally code** or the **WoW: Forever surname**.
Leave it empty for STFC and EVE.

### Server settings: `/config` (Admin)

| Command | What it does |
| --- | --- |
| `/config auditlog channel` | Channel where every bot action is logged. |
| `/config adminrole [role]` | Extra role that counts as bot admin; empty clears it. Only Manage Server holders can change it. |
| `/config statschannel [channel]` | Limit `/player stats`, `/deathboard`, `/questboard` and `/honorboard` to one channel; empty allows any channel. |
| `/config show` | Show the current settings. |

### Games: `/game` (Admin)

| Command | What it does |
| --- | --- |
| `/game add name checker` | Add a game and choose its checker (`stfc`, `swgoh`, `wowforever`, `eve`, or none). |
| `/game edit game [new_name] [checker]` | Rename a game or change its checker; guilds and players are kept. |
| `/game remove game` | Remove a game that has no guilds. |
| `/game list` | Games and how many guilds each has. |

### Guilds: `/guild`

| Command | Who | What it does |
| --- | --- | --- |
| `/guild add game name member_role officer_role [officer_plus_role] [initiate_role]` | Admin | Create a guild. Officer roles must differ from the member role. |
| `/guild roles guild [member_role] [officer_role] [officer_plus_role] [initiate_role] [clear_...]` | Admin | Change roles; current holders of the member, officer and Officer+ roles are moved to the new role. |
| `/guild channels guild [applications] [welcome] [officer]` | Admin | Set the application, welcome and officer channels. |
| `/guild link guild ingame_id [server] [region]` | Admin | Link to the in-game guild/alliance, verified before saving. STFC needs `server`; WoW: Forever needs `region`. |
| `/guild panel guild channel` | Admin | Post the Join/Leave panel; replaces the guild's previous panel. |
| `/guild welcome guild` | Officer+, Admin | Edit the welcome message (opens an editor with a preview and placeholder list). |
| `/guild dailycheck guild enabled` | Officer+, Admin | Turn the daily roster check on or off. `/rostercheck` still works when off. |
| `/guild champions guild [death_role] [questing_role] [pvp_role] [clear]` | Admin | Set the champion roles for a WoW: Forever guild's level-60 leaderboards, all in one command: `death_role` = top of the Hall of Fewest Deaths (**WoW Champion of Death**), `questing_role` = most quests at 60 (**WoW Questing Champion**), `pvp_role` = most honorable kills at 60 (**WoW PVP Champion**). Set one, two or all three; `clear` stops using them. Reports who holds each role now. Use roles made just for this (see below) |
| `/guild info guild` | Officer+, Admin | Show settings, link, roles, channels, officers and welcome message. |
| `/guild list` | Admin | List all guilds. |
| `/guild remove guild` | Admin | Delete a guild and its records after confirmation; Discord roles are left in place. |

### Officers: `/officer`

| Command | Who | What it does |
| --- | --- | --- |
| `/officer add guild member` | Officer+, Admin | Assign an ordinary officer. |
| `/officer remove guild member` | Officer+, Admin | Unassign an officer. |
| `/officer level guild member level` | Admin | Raise to Officer+ or lower back to officer. |
| `/officer list guild` | Officer, Officer+, Admin | Show the guild's officers. |

### Players and rosters

| Command | Who | What it does |
| --- | --- | --- |
| `/addplayer playername guild member [extra] [send_welcome]` | Officer, Officer+, Admin | Add an existing player without an application. Moves them from another guild of the same game. `send_welcome` Yes/No (default No). Removes the initiate role. |
| `/editplayer guild member new_name [extra]` | Officer, Officer+, Admin | Correct a registered in-game name. |
| `/removeplayer guild member` | Officer of that guild, Officer+, Admin | Remove a player and their role. If they had the role but weren't registered, only the role is removed. |
| `/rewelcome guild member` | Officer, Officer+, Admin | Post a registered player's welcome message again. |
| `/roster guild` | Officer, Officer+, Admin | In-game name, Discord name and date added, 20 per page. Public; only the person who ran it can page. |
| `/rostercheck guild` | Officer, Officer+, Admin | Compare role holders, roster and in-game roster now. Public. Unregistered in-game members are listed in a paged embed. |
| `/linkname guild playername [extra]` | Members who already hold the guild's role | Register your own in-game name without applying. Once per guild; officers fix mistakes with `/editplayer`. |
| `/mynames` | Everyone | Your own registrations and pending applications (private). |

### Alts: `/alt`

| Command | Who | What it does |
| --- | --- | --- |
| `/alt add guild playername [extra] [member]` | Player (own), Officer, Officer+, Admin | Register an extra character. The main must already be on the roster. Shows the in-game check but never blocks on it. `member` (officers/admins) adds for someone else. |
| `/alt remove guild playername [member]` | Player (own), Officer, Officer+, Admin | Remove an alt. |
| `/alt list guild [member]` | Player (own), Officer, Officer+, Admin | Show a player's main and alts. |

### Lookups

| Command | Who | What it does |
| --- | --- | --- |
| `/whois member` or `/whois ingame_name` | Anyone in the guild; Admin sees all | Look up a member, or search by part of an in-game name (mains and alts; alts marked). A name search also lists that player's other characters in the same game. Shows time in the in-game guild when tracked. Public; limited to guilds you belong to. |
| `/player stats [member] [ingame_name]` | Anyone registered in a WoW: Forever guild | Character card: level, race, class, primary professions, kills, time in the guild, Armory link. Neither option = yourself. Only current in-game members level 10+. Public card, private errors. Limited to the stats channel if set. |
| `/deathboard [guild]` | Anyone registered in a WoW: Forever guild (admins can name any guild) | The Hall of Fewest Deaths: everyone who reached level 60 while the bot was watching, fewest deaths first (deaths outside battlegrounds, frozen at level 60; equal deaths: whoever got there first ranks higher). 20 per page with Previous/Next. Posted publicly. `guild` only needed if you are in more than one WoW: Forever guild. Limited to the same channel as `/player stats` if `/config statschannel` is set |
| `/questboard [guild]` | Anyone registered in a WoW: Forever guild (admins can name any guild) | Who completed the most quests by level 60, most first (quest count frozen at level 60; equal counts: whoever got there first ranks higher). Shows only the top three, plus your own character(s) if you are further down (no paging). Posted publicly, same channel limit as `/deathboard` |
| `/honorboard [guild]` | Anyone registered in a WoW: Forever guild (admins can name any guild) | Who had the most honorable kills when they reached level 60 (count frozen at level 60; equal counts: first to 60 ranks higher). Top three plus your own character(s) if lower down, like `/questboard`. Characters announced before this existed have no count and are left off |

### Buttons (not slash commands)

| Button | Where | What it does |
| --- | --- | --- |
| **Join** | Guild panel | Opens the application form for that game. |
| **Leave** | Guild panel | Removes your role and roster entry, or withdraws a pending application (with confirmation). |
| **Approve** / **Deny** | Application message | Officers of that guild, Officer+ and admins only; anyone else gets a private "not permitted" note. Deny offers an optional reason (officers only see it). |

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

Runs at `ROSTER_CHECK_HOUR_UTC` (default 16:00 UTC) for every guild that is linked, has an
officer channel and has `/guild dailycheck` on.

1. **Mismatch report** (only posted when something is wrong): role holders not registered,
   registered players missing the role, registered names not found in game, a count of in-game
   members not registered, and failed lookups.
2. **Guild changes** (STFC and WoW: Forever): who joined and who left the guild in game since the
   last snapshot, with their Discord names if registered. Warns if more than half the guild
   appears to have left. A failed or empty lookup never counts as everyone leaving; the first run
   or a relink just sets the baseline.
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
