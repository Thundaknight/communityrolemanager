# Arctic Academy Role Manager: Commands

Every slash command and button the bot has. This file is the single command reference: update it
whenever a command is added, removed, renamed, or its options, permissions or behaviour change.

_Last updated: 2026-11-28_

**Who** column: see [Permissions](BOT_GUIDE.md#permissions) in the bot guide for what Admin,
Officer and Officer+ mean.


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
| `/game add name [checker]` | Add a game and choose its checker (`stfc`, `swgoh`, `wowforever`, `eve`, or `none`; default `none`). |
| `/game edit game [new_name] [checker]` | Rename a game or change its checker; guilds and players are kept. |
| `/game remove game` | Remove a game that has no guilds. |
| `/game list` | Games and how many guilds each has. |

### Guilds: `/guild`

| Command | Who | What it does |
| --- | --- | --- |
| `/guild add game name member_role officer_role [officer_plus_role] [initiate_role]` | Admin | Create a guild. Officer roles must differ from the member role. |
| `/guild roles guild [member_role] [officer_role] [officer_plus_role] [initiate_role] [clear_...]` | Admin | Change roles; current holders of the member, officer and Officer+ roles are moved to the new role. |
| `/guild channels guild [applications] [welcome] [officer]` | Admin | Set the application, welcome and officer channels. |
| `/guild link guild [ingame_id] [server] [region]` | Admin | Link to the in-game guild/alliance, verified before saving. STFC needs `server`; WoW: Forever needs `region`. Leave every option empty to unlink. |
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
