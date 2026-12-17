# Community Role Manager

Discord bot that manages guild and alliance roles for a Discord server.

**Built so far (all six phases):** admin commands with an audit log; the full join flow; manual
roster tools; and roster checks for Star Trek Fleet Command (stfc.pro), Star Wars: Galaxy of
Heroes (swgoh-comlink) and World of Warcraft: Forever (Battle.net), shown on every application
and run daily.

## Setup

### 1. Create the bot in Discord

1. Go to <https://discord.com/developers/applications> and create an application.
2. Under **Bot**, reset and copy the token.
3. Under **Bot → Privileged Gateway Intents**, switch on **Server Members Intent** and **Message Content
   Intent** (the Weather Report counts images and links). The bot can't connect if either is off.
4. Under **OAuth2 → URL Generator**, tick the scopes `bot` and `applications.commands`, and the
   permissions Manage Roles, View Channels, Send Messages, Embed Links, Read Message History.
   Open the generated URL and add the bot to Arctic Academy.
   The bot works in any server it is invited to and keeps each server's games, guilds and
   settings separate. To stop other people inviting it, switch off **Bot → Public Bot**.
5. In **Server Settings → Roles**, drag the bot's role above every guild, officer and Officer+
   role it will hand out. Discord refuses role changes otherwise.

### 2. Run it on Unraid

```bash
cd /mnt/user/appdata
# copy this folder here as arctic-role-bot-src, then:
cd arctic-role-bot-src
cp .env.example .env      # fill in DISCORD_TOKEN
docker compose up -d --build
docker logs -f arctic-role-bot
```

The database is one file at `/mnt/user/appdata/arctic-role-bot/bot.db`. Back that file up.
The bot only makes outbound connections; no ports need opening.

### 3. First commands

```
/config auditlog channel:#bot-log
/game add name:STFC checker:stfc
/guild add game:STFC name:SNOW member_role:@SNOW officer_role:@SNOW Officer officer_plus_role:@SNOW Lead initiate_role:@SNOW Initiate
/guild channels guild:SNOW applications:#snow-apps welcome:#snow-chat officer:#snow-officers
/officer level guild:SNOW member:@someone level:officer+
/officer add guild:SNOW member:@someone-else
/guild link guild:SNOW ingame_id:https://stfc.pro/alliances/2549187814 server:717
/guild panel guild:SNOW channel:#join-snow
```

## Guild names

A guild's name must be unique within its game, so two games can each have a guild called
"The Arctic Academy". In commands, the guild pick list shows the game next to the name, for
example `The Arctic Academy (WoW Forever)`. Typing a bare name works when only one guild has it;
if two do, the bot asks you to pick from the list rather than guessing.

## Initiate role

If Discord's onboarding gives newcomers an "initiate" role so they can see a guild's application
channel, set it on the guild with `initiate_role` in `/guild add`, or later with
`/guild roles guild:SNOW initiate_role:@SNOW Initiate`. The bot then removes that role when the
player is approved or added with `/addplayer`. A denied player keeps it, so they can apply again.
The bot never gives the initiate role; onboarding does that.

## How joining works

1. A member clicks **Join** on the guild's panel and fills in the form for that game.
2. The application appears in the guild's applications channel with **Approve** and **Deny**.
   Only that guild's officers, Officer+ and admins can press them.
3. **Approve** gives the member role, removes the guild's initiate role if one is set, records the
   player and posts the welcome message. If the
   player was in another guild of the same game, they are moved and that guild's officers are told.
4. **Deny** offers an optional reason, kept for officers and the audit log. The player is never
   messaged and can apply again.
5. If nobody decides within 48 hours, the bot pings the officer role once as a reminder.
6. **Leave** removes the role and roster entry, or withdraws a pending application.

Once an application is approved, denied, withdrawn or closed, its message is deleted from the
channel, along with any reminder posted for it, so the channel only shows applications still
waiting. The decision, who made it and any denial reason are kept in the audit log, so set one
with `/config auditlog`.

Approve and Deny only work for that guild's officers, Officer+ and admins. Anyone else who clicks
them gets a private "not permitted" note that only they can see, so it is safe for applications
to appear in a channel other members can read.

Buttons keep working after the bot restarts or updates.

## STFC roster check (stfc.pro)

Link a guild to its alliance with `/guild link`, giving the alliance's stfc.pro ID or page address
**and its server number**. The bot loads the alliance from stfc.pro before saving and refuses the
link if stfc.pro shows that alliance on a different server. Every later check repeats that test,
so a wrong ID can never match players from another server.

Once linked:

- **Applications** show a "Roster check" line: found (with rank and level), not found, or check
  failed. It never approves anyone; an officer still decides.
- **Daily check** (16:00 UTC by default) compares the guild's role holders, the bot's roster and
  the stfc.pro member list, and posts only mismatches to the guild's officer channel.
- **Daily guild changes** (WoW: Forever, STFC and SWGOH): the daily check also saves the in-game roster
  and, the next day, posts a second message listing who is new in the guild and who is no longer in it
  (with how long they were in it), whether or not they are in Discord. Silent when nothing changed.
- **`/rostercheck guild`** runs the same comparison on demand, posted publicly in the channel, and also lists alliance
  members who haven't registered.

Names are matched ignoring letter case and a leading tag, so `[SNOW]StarlordThunder` matches
`StarlordThunder`. Some alliance members are listed on stfc.pro under a different home server;
they still match, and the result says so.

stfc.pro has no official API. The bot reads the alliance page, one request per alliance, cached
for 10 minutes. Test it from the server with:

```bash
docker exec arctic-role-bot python -m bot.checkers.stfc 717 2549187814 "[SNOW]StarlordThunder"
```

If that reports a blocked or failed request, set `BROWSERLESS_URL` in `.env` and the bot will
fetch the same page through your Browserless container instead.

## SWGOH roster check (swgoh-comlink)

SWGOH has no public API of its own, so the bot uses
[swgoh-comlink](https://github.com/swgoh-utils/swgoh-comlink), which needs no game login.
Comlink is **built into the bot's container**: the image downloads the official release during
the build (checksum verified) and the bot runs it in the background, restarts it if it stops, and
keeps it reachable only from inside the container. Switch it on with one line in `.env`:

```
ENABLE_COMLINK=true
```

then `docker compose up -d --build`. The log should show `Built-in Comlink is listening`.
Comlink's own lines appear in the same log, prefixed `rolebot.comlink`. The built-in program is
for x64 servers (Unraid is). To update Comlink, change `COMLINK_VERSION` and `COMLINK_SHA256`
at the top of the `Dockerfile` and rebuild.

Link a guild with its guild ID (the code in its swgoh.gg address) or, more simply, the ally code
of anyone in the guild:

```
/game add name:SWGOH checker:swgoh
/guild link guild:Rogue ingame_id:123-456-789
```

Players are matched on **ally code**, because SWGOH names are not unique. The Join form for an
SWGOH guild asks for it, and `/addplayer` takes it in `extra`. A player registered without an
ally code is matched by name instead. Applications, the daily check and `/rostercheck` then work
the same way as for STFC.

If Comlink fails to load the guild, the bot waits 10 seconds and tries once more before reporting
"Comlink couldn't load that guild". Comlink's own reason is logged as `rolebot.swgoh: Comlink answered HTTP ...`.

Test it from the server (first value: guild ID or a member's ally code; second: the ally code to
look up):

```bash
docker exec arctic-role-bot python -m bot.checkers.swgoh 123456789 123456789
```

## WoW: Forever roster check (Battle.net)

**Blizzard had not documented the Forever API when this was written (November 2026).** The
check is built from a community write-up of what works, and the layout of Blizzard's answer is
an informed assumption. Expect to adjust it after the first real test; the bot reports which
fields it received when it can't read an answer.

Setup:

1. Sign in at <https://develop.battle.net/access/clients> with your Battle.net account and create
   a client (any name; no redirect URL is needed).
2. Put its ID and secret in `.env` as `BATTLENET_CLIENT_ID` and `BATTLENET_CLIENT_SECRET`, then
   `docker compose up -d`.
3. In Discord:

```
/game add name:WoW Forever checker:wowforever
/guild link guild:Wardens ingame_id:Frost Wardens region:eu
```

Forever has no realms, so a guild is identified by its exact name and region (us, eu, kr, tw).
The Join form asks for the character's first name and surname, and both must match. A character
only appears in Blizzard's data from level 10 and after logging out, so a new character shows as
not found for a while; the result says so.

Test it from the server. `--raw` also prints the field names Blizzard sent, which is what to
send back if the result looks wrong:

```bash
docker exec arctic-role-bot python -m bot.checkers.wowforever eu "Frost Wardens" "Firstname Surname" --raw
```

## EVE Online check (ESI)

EVE's public API needs no account, key or extra container. Optionally set `EVE_CONTACT` in `.env`
to an email address or Discord name; CCP asks every app to identify who runs it.

```
/game add name:EVE Online checker:eve
/guild link guild:YourCorp ingame_id:Exact Corporation Name
```

- Link by the corporation's or alliance's **exact name** (a ticker won't work). Start with
  `alliance:` to link an alliance, so any of its corps counts: `ingame_id:alliance:Alliance Name`.
- The Join form asks for the character's name. Applications show whether that character is in
  the corp, and if not, which corp they are in.
- **EVE does not publish a corp's member list**, so unlike the other games the daily check can
  flag registered players who have left, but cannot list corp members who haven't registered.
- CCP's data can lag by up to about an hour after someone joins or leaves a corp.
- The check confirms a character is in the corp. It does not prove the Discord user owns that
  character; that would need EVE's login and is not built.

This was written from ESI's long-standing public routes without a live test. Confirm it once
from the server; `--raw` prints what CCP sent:

```bash
docker exec arctic-role-bot python -m bot.checkers.eve "Exact Corporation Name" "Character Name" --raw
```

## Officer web page (optional)

Bot admins and server administrators can log in with Discord at `WEB_BASE_URL` to see every guild's players
(Discord name, in-game name, alts) and, for WoW: Forever, upload the GuildOS Roster for the Saturday update
and mark characters inactive. Set `WEB_BASE_URL`, `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET` and
`WEB_SESSION_SECRET` in `.env`, add `<WEB_BASE_URL>/callback` as an OAuth2 redirect, and proxy port 8094.
Its **Settings** tabs change server settings, each guild's roles and channels (including moving its Join/Leave
panel), each guild's welcome message (with a preview) and the Weather Report, and its **Audit log** tab shows the same entries as the audit channel. See [Officer web page](BOT_GUIDE.md#officer-web-page) in the guide.

## Weather Report

Every morning at 8:30 Pacific the bot posts yesterday as a snowy weather report: new members, guild joins,
live streams (new messages in the live stream channel, if you set one), images, videos or messages in the channels and
categories you watch (e.g. the Glacial Garden), the busiest channel, the top three emoji and the most reacted message (and, if you set the rank-up bot and channel, who got promoted). Turn it on under the web page's Settings → Weather Report. Set
`GEMINI_API_KEY` in `.env` for fresh quips each day. See [Weather Report](BOT_GUIDE.md#weather-report).

## Commands

| Command | Who | What it does |
| --- | --- | --- |
| `/game add`, `/game edit`, `/game remove`, `/game list` | Admin | Manage games and their API checker. `/game edit` renames a game or changes its checker without touching its guilds or players |
| `/guild add` | Admin | Create a guild with its member and officer roles, plus optional Officer+ and initiate roles |
| `/guild roles` | Admin | Change the member, officer, Officer+ or initiate role; existing holders of the first three are moved across |
| `/guild channels` | Admin | Set the application, welcome and officer channels |
| `/guild link guild ingame_id [server] [region]` | Admin | Link to the in-game guild or alliance, verified against the game's data. STFC needs `server`; WoW: Forever needs `region` |
| `/guild panel` | Admin | Post the Join/Leave panel; replaces the guild's previous panel |
| `/guild list`, `/guild remove` | Admin | List guilds; delete one after confirmation |
| `/guild welcome`, `/guild info` | Officer+, Admin | Edit the welcome message; view settings |
| `/guild dailycheck guild enabled` | Officer+, Admin | Turn that guild's daily roster check on or off. `/rostercheck` still works when it is off |
| `/guild champions guild [death_role] [questing_role] [pvp_role] [clear]` | Admin | Set the champion roles for a WoW: Forever guild's level-60 leaderboards, all in one command: `death_role` = top of the Hall of Fewest Deaths (**WoW Champion of Death**), `questing_role` = most quests at 60 (**WoW Questing Champion**), `pvp_role` = most honorable kills at 60 (**WoW PVP Champion**). Set one, two or all three; `clear` stops using them. Reports who holds each role now. Use roles made just for this (see below) |
| `/officer add`, `/officer remove` | Officer+, Admin | Assign or unassign ordinary officers |
| `/officer level` | Admin | Raise to Officer+ or lower back to officer |
| `/officer list` | Officer, Officer+, Admin | Show a guild's officers |
| `/config auditlog`, `/config adminrole`, `/config statschannel [channel]`, `/config show` | Admin | Server-wide settings. `statschannel` limits `/player stats`, `/deathboard`, `/questboard`, `/honorboard`, `/event status`, `/rank` and `/progress` to one channel (empty = any channel) |
| `/addplayer playername guild member [extra] [send_welcome]` | Officer, Officer+, Admin | Add an existing player with no application. Moves them if they are in another guild of the same game. `send_welcome` (Yes/No, default No) also posts the guild's welcome message |
| `/rewelcome guild member` | Officer, Officer+, Admin | Post a registered player's welcome message again in the guild's welcome channel |
| `/removeplayer guild member` | Officer of that guild, Officer+, Admin | Remove a player and their role. If they hold the guild role but were never registered, just the role is removed |
| `/editplayer guild member new_name [extra]` | Officer, Officer+, Admin | Correct a registered in-game name |
| `/roster guild` | Officer, Officer+, Admin | In-game name, Discord name and date added, 20 per page. Posted publicly; only the person who ran it can change pages |
| `/rostercheck guild` | Officer, Officer+, Admin | Compare role holders, roster and in-game roster now (posted publicly) |
| `/alt add guild playername [extra] [member]` | Player (own alts), Officer, Officer+, Admin | Register an extra character. Only possible once the main is on the guild roster. Officers/admins can use `member` for someone else. Shows the in-game check but never blocks on it |
| `/alt remove guild playername [member]` | Player (own alts), Officer, Officer+, Admin | Remove an alt |
| `/alt list guild [member]` | Player (own), Officer, Officer+, Admin | Show a player's main and alts. Alts also appear in `/roster`, `/whois`, `/mynames`, and are removed when the main is |
| `/whois member` or `/whois ingame_name` | Anyone in the guild; Admin sees all | Look up a member (posted publicly in the channel), or search by part of an in-game name; a name search also lists that player's other characters in the same game. Mains and alts are both listed, alts marked (alt). Results are limited to guilds you belong to (admins see every guild). Each entry also shows how long it has been in the in-game guild, when the daily check has tracked it |
| `/player stats [member] [ingame_name]` | Anyone registered in a WoW: Forever guild | Character card (level, race, faction, primary professions, honorable, total and creature kills, time in the guild, and deaths, quests and honorable kills before 60 with their place on each leaderboard) from Battle.net and the daily check's saved roster. The guild comes from your own registration. `member` shows their main; `ingame_name` finds a main, an alt, or an unregistered member of the in-game guild; neither shows you. Only current in-game members of your guild at level 10 or higher. The card is posted publicly; errors are private. Limited to one channel if `/config statschannel` is set |
| `/deathboard [guild]` | Anyone registered in a WoW: Forever guild (admins can name any guild) | The Hall of Fewest Deaths: everyone who reached level 60 while the bot was watching, fewest deaths first (deaths outside battlegrounds, frozen at level 60; equal deaths: whoever got there first ranks higher). 20 per page with Previous/Next. Posted publicly. `guild` only needed if you are in more than one WoW: Forever guild. Limited to the same channel as `/player stats` if `/config statschannel` is set |
| `/questboard [guild]` | Anyone registered in a WoW: Forever guild (admins can name any guild) | Who completed the most quests by level 60, most first (quest count frozen at level 60; equal counts: whoever got there first ranks higher). Shows only the top three, plus your own character(s) if you are further down (no paging). Posted publicly, same channel limit as `/deathboard` |
| `/honorboard [guild]` | Anyone registered in a WoW: Forever guild (admins can name any guild) | Who had the most honorable kills when they reached level 60 (count frozen at level 60; equal counts: first to 60 ranks higher). Top three plus your own character(s) if lower down, like `/questboard`. Characters announced before this existed have no count and are left off |
| `/event create name track ends [start_now] [reward] [guild] [sponsor]` | Admin, Officer+ of that guild | Set up a WoW: Forever event tracking honorable kills, quests completed, creatures killed or all three, ending at `ends` (Pacific time, e.g. `2026-12-10 20:00`, must be in the future; the bot ends it then). `start_now` starts it at once. Optional reward and sponsor (in-game name typed as text, nobody tagged). Needs a linked guild with a welcome channel |
| `/event start name` / `/event end name` | Admin, Officer+ of that guild | Start: record everyone's totals and announce it in the welcome channel. End (early; otherwise automatic at the end time): final reading, results (top five per statistic) posted in the welcome channel with each statistic's winner tagged. Start tags the guild's member role |
| `/event status name` | Anyone | Current standings of a running event (refreshed every 15 minutes): top five plus your own characters. Public; same channel limit as `/deathboard` |
| `/event edit name ends` | Admin, Officer+ of that guild | Change when an event ends |
| `/event cancel name` | Admin, Officer+ of that guild | Delete an event that hasn't ended, without posting |
| `/ladder roles [rank] [role] [guild]` | Admin | Set (or list) the Discord role for each rank of the WoW: Forever rank ladder. Frostling is the guild's member role |
| `/ladder update [roster] [guild]` | Admin, Officer+ of that guild | Saturday update from the GuildOS Roster CSV: held until Saturday noon Pacific and run automatically if uploaded before noon, applied at once if uploaded later in an unapplied week; no CSV gives a preview with **Apply** |
| `/ladder run [guild]` | Admin, Officer+ of that guild | Start this week's promotions now (held CSV, else the last import) |
| `/ladder cancel [guild]` | Admin, Officer+ of that guild | Cancel the CSV held for Saturday noon |
| `/ladder set character [rank] [skip_promotion] [guild]` | Admin, Officer+ of that guild | Set a character's rank by hand and/or skip its promotion this week. Icewarden and Headmaster: admins only |
| `/ladder lead character [remove] [guild]` | Admin, Officer+ of that guild | Count an event a character led (for Frostsage) |
| `/rank [member] [ingame_name]` / `/progress [member] [ingame_name]` | Anyone registered in a WoW: Forever guild | A character's rank card with next-promotion eligibility / the checklist for the next rank. Public; same channel limit as `/deathboard` |
| `/linkname guild playername [extra]` | Members who already hold that guild's role | Register your own in-game name with no application. For members who had the role before the bot was set up. One use per guild; officers correct mistakes with `/editplayer` |
| `/mynames` | Everyone | Your own registrations and pending applications |

Admin means anyone with Discord's Manage Server permission, plus the role set by
`/config adminrole`. Only Manage Server holders can change that role.

**Who counts as an officer:** anyone who holds the guild's officer role in Discord, or who was
added with `/officer add`. Likewise, holding the guild's Officer+ role (or being set with
`/officer level`) makes someone Officer+. Giving or removing the role in Discord takes effect
straight away, so existing officers don't need to be re-added. Because the role is what grants
the power, be careful who can assign it: in Discord that is anyone with Manage Roles whose own
top role is above it. The officer roles must be different from the guild's member role.

An Officer+ always holds the ordinary officer role too. Only admins can add, remove or change
an Officer+.

`extra` is the second detail for games that have one: the SWGOH ally code or the WoW: Forever
surname. Leave it empty for STFC.

When someone leaves the server, their roster entries and officer posts are cleared, their pending
applications are closed, and each affected guild's officer channel is told.

Welcome message placeholders (also listed inside the `/guild welcome` editor):

| Placeholder | Becomes |
| --- | --- |
| `{member}` | A mention of the new player |
| `{ingame_name}` | Their in-game name |
| `{guild}` | The guild's name |
| `{game}` | The game's name |
| `{level}` | Their in-game level, read from the roster check when they are approved. Works for STFC, WoW: Forever and SWGOH guilds that are linked; shows "unknown" if the player isn't found |

Channel mentions such as `<#123456789>` can be pasted into the message as they are.

## Development

```bash
pip install -r requirements.txt pytest
python -m pytest -q          # no token or network needed
DISCORD_TOKEN=... DB_PATH=./bot.db python -m bot
```

Layout: `bot/main.py` (startup), `bot/db.py` (all tables), `bot/common.py` (permissions, role
changes, audit), `bot/cogs/` (one file per command group; `applications.py` holds the join flow, `players.py` the roster tools, `rostercheck.py` the daily check), `bot/checkers/` (one file per game API), `tests/`.
