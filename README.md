# Arctic Academy Role Manager

Discord bot that manages guild and alliance roles for the Arctic Academy server.

**Built so far (phases 1 to 4):** admin commands with an audit log; the full join flow; manual
roster tools; and the Star Trek Fleet Command roster check through stfc.pro, shown on every
application and run daily. SWGOH and WoW: Forever checks come in phases 5 and 6.

## Setup

### 1. Create the bot in Discord

1. Go to <https://discord.com/developers/applications> and create an application.
2. Under **Bot**, reset and copy the token.
3. Under **Bot → Privileged Gateway Intents**, switch on **Server Members Intent**.
4. Under **OAuth2 → URL Generator**, tick the scopes `bot` and `applications.commands`, and the
   permissions Manage Roles, View Channels, Send Messages, Embed Links, Read Message History.
   Open the generated URL and add the bot to Arctic Academy.
5. In **Server Settings → Roles**, drag the bot's role above every guild, officer and Officer+
   role it will hand out. Discord refuses role changes otherwise.

### 2. Run it on Unraid

```bash
cd /mnt/user/appdata
# copy this folder here as arctic-role-bot-src, then:
cd arctic-role-bot-src
cp .env.example .env      # fill in DISCORD_TOKEN and GUILD_ID
docker compose up -d --build
docker logs -f arctic-role-bot
```

The database is one file at `/mnt/user/appdata/arctic-role-bot/bot.db`. Back that file up.
The bot only makes outbound connections; no ports need opening.

### 3. First commands

```
/config auditlog channel:#bot-log
/game add name:STFC checker:stfc
/guild add game:STFC name:SNOW member_role:@SNOW officer_role:@SNOW Officer officer_plus_role:@SNOW Lead
/guild channels guild:SNOW applications:#snow-apps welcome:#snow-chat officer:#snow-officers
/officer level guild:SNOW member:@someone level:officer+
/officer add guild:SNOW member:@someone-else
/guild link guild:SNOW ingame_id:https://stfc.pro/alliances/2549187814 server:717
/guild panel guild:SNOW channel:#join-snow
```

## How joining works

1. A member clicks **Join** on the guild's panel and fills in the form for that game.
2. The application appears in the guild's applications channel with **Approve** and **Deny**.
   Only that guild's officers, Officer+ and admins can press them.
3. **Approve** gives the member role, records the player and posts the welcome message. If the
   player was in another guild of the same game, they are moved and that guild's officers are told.
4. **Deny** offers an optional reason, kept for officers and the audit log. The player is never
   messaged and can apply again.
5. If nobody decides within 48 hours, the bot pings the officer role once as a reminder.
6. **Leave** removes the role and roster entry, or withdraws a pending application.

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
- **`/rostercheck guild`** runs the same comparison on demand, privately, and also names alliance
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

## Commands

| Command | Who | What it does |
| --- | --- | --- |
| `/game add`, `/game remove`, `/game list` | Admin | Manage games and their API checker choice |
| `/guild add` | Admin | Create a guild with its member, officer and optional Officer+ roles |
| `/guild roles` | Admin | Change any of the three roles; existing holders are moved across |
| `/guild channels` | Admin | Set the application, welcome and officer channels |
| `/guild link guild ingame_id server` | Admin | Link to the in-game alliance; verified against stfc.pro, server included |
| `/guild panel` | Admin | Post the Join/Leave panel; replaces the guild's previous panel |
| `/guild list`, `/guild remove` | Admin | List guilds; delete one after confirmation |
| `/guild welcome`, `/guild info` | Officer+, Admin | Edit the welcome message; view settings |
| `/officer add`, `/officer remove` | Officer+, Admin | Assign or unassign ordinary officers |
| `/officer level` | Admin | Raise to Officer+ or lower back to officer |
| `/officer list` | Officer, Officer+, Admin | Show a guild's officers |
| `/config auditlog`, `/config adminrole`, `/config show` | Admin | Server-wide settings |
| `/addplayer playername guild member [extra]` | Officer, Officer+, Admin | Add an existing player with no application. Moves them if they are in another guild of the same game |
| `/removeplayer guild member` | Officer, Officer+, Admin | Remove a player and their role |
| `/editplayer guild member new_name [extra]` | Officer, Officer+, Admin | Correct a registered in-game name |
| `/roster guild` | Officer, Officer+, Admin | In-game name, Discord name and date added, 20 per page |
| `/rostercheck guild` | Officer, Officer+, Admin | Compare role holders, roster and in-game roster now |
| `/whois member` | Officer, Officer+, Admin | A member's registrations; officers see only their own guilds |
| `/mynames` | Everyone | Your own registrations and pending applications |

Admin means anyone with Discord's Manage Server permission, plus the role set by
`/config adminrole`. Only Manage Server holders can change that role.

An Officer+ always holds the ordinary officer role too. Only admins can add, remove or change
an Officer+.

`extra` is the second detail for games that have one: the SWGOH ally code or the WoW: Forever
surname. Leave it empty for STFC.

When someone leaves the server, their roster entries and officer posts are cleared, their pending
applications are closed, and each affected guild's officer channel is told.

Welcome message placeholders: `{member}`, `{ingame_name}`, `{guild}`.

## Development

```bash
pip install -r requirements.txt pytest
python -m pytest -q          # no token or network needed
DISCORD_TOKEN=... GUILD_ID=... DB_PATH=./bot.db python -m bot
```

Layout: `bot/main.py` (startup), `bot/db.py` (all tables), `bot/common.py` (permissions, role
changes, audit), `bot/cogs/` (one file per command group; `applications.py` holds the join flow, `players.py` the roster tools, `rostercheck.py` the daily check), `bot/checkers/` (one file per game API), `tests/`.
