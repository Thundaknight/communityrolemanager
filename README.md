# Arctic Academy Role Manager

Discord bot that manages guild and alliance roles for the Arctic Academy server.

**Phase 1 (this build):** project skeleton, database, Docker setup, and the admin commands
`/game`, `/guild`, `/officer`, `/config`, with an audit log. The Join button, applications,
`/addplayer`, `/roster` and the API checks come in phases 2 to 6.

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
```

## Commands in this phase

| Command | Who | What it does |
| --- | --- | --- |
| `/game add`, `/game remove`, `/game list` | Admin | Manage games and their API checker choice |
| `/guild add` | Admin | Create a guild with its member, officer and optional Officer+ roles |
| `/guild roles` | Admin | Change any of the three roles; existing holders are moved across |
| `/guild channels` | Admin | Set the application, welcome and officer channels |
| `/guild link` | Admin | Store the in-game identifier used by API checks |
| `/guild list`, `/guild remove` | Admin | List guilds; delete one after confirmation |
| `/guild welcome`, `/guild info` | Officer+, Admin | Edit the welcome message; view settings |
| `/officer add`, `/officer remove` | Officer+, Admin | Assign or unassign ordinary officers |
| `/officer level` | Admin | Raise to Officer+ or lower back to officer |
| `/officer list` | Officer, Officer+, Admin | Show a guild's officers |
| `/config auditlog`, `/config adminrole`, `/config show` | Admin | Server-wide settings |

Admin means anyone with Discord's Manage Server permission, plus the role set by
`/config adminrole`. Only Manage Server holders can change that role.

An Officer+ always holds the ordinary officer role too. Only admins can add, remove or change
an Officer+.

Welcome message placeholders: `{member}`, `{ingame_name}`, `{guild}`.

## Development

```bash
pip install -r requirements.txt pytest
python -m pytest -q          # no token or network needed
DISCORD_TOKEN=... GUILD_ID=... DB_PATH=./bot.db python -m bot
```

Layout: `bot/main.py` (startup), `bot/db.py` (all tables), `bot/common.py` (permissions, role
changes, audit), `bot/cogs/` (one file per command group), `tests/`.
