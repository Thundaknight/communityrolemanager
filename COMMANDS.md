# Arctic Academy Role Manager: Commands

Every slash command and button the bot has. This file is the single command reference: update it
whenever a command is added, removed, renamed, or its options, permissions or behaviour change.

_Last updated: 2026-12-17_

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
| `/config statschannel [channel]` | Limit `/player stats`, `/deathboard`, `/questboard`, `/honorboard`, `/event status`, `/rank` and `/progress` to one channel; empty allows any channel. |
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

### Events: `/event` (WoW: Forever)

Track a guild's statistics between a start and an end, and rank who gained the most. `name` options
autocomplete with the events that command can act on. See [Events](BOT_GUIDE.md#events-wow-forever) in the guide.

| Command | Who | What it does |
| --- | --- | --- |
| `/event create name track ends [start_now] [reward] [guild] [sponsor]` | Admin, Officer+ of that guild | Sets up an event. `track` is a dropdown: Honorable kills, Quests completed, Creatures killed or All three. `ends` is required: the end date and time in Pacific time, e.g. `2026-12-10 20:00` or `2026-12-10 8:00 PM`, and must be in the future; the bot ends the event then and posts the results. `start_now` (default off) starts it straight away, like `/event start`; otherwise nothing is tracked until `/event start`. `reward` is free text (up to 200 characters) shown on every event post. `sponsor` is the sponsoring player's in-game name, typed as text (up to 50 characters); the posts show "Sponsored by <name>" and nobody is tagged. `guild` only needed if you can run events for more than one WoW: Forever guild; the guild needs an in-game link and a welcome channel. Names (up to 50 characters) are unique per server among events that haven't ended. Private reply. |
| `/event start name` | Admin, Officer+ of that guild | Reads every in-game character's current totals from Battle.net and posts a "has started" announcement (with the sponsor, reward and a 📋 Rules section) in the guild's welcome channel, tagging the guild's member role. The role is only pinged if it is mentionable or the bot has the **Mention @everyone, @here and All Roles** permission. If the guild roster can't be read, the event does not start. Refused once the event's end time has passed (change it with `/event edit`). |
| `/event status name` | Anyone | Current standings of a running event: top five per tracked statistic, plus your own characters below that with their rank. Numbers come from the 15-minute refresh ("as of" time shown). Ends with the 📋 Rules section. Posted publicly; limited to the stats channel if `/config statschannel` is set. |
| `/event end name` | Admin, Officer+ of that guild | Ends a running event before its end time (the bot does the same by itself when the end time passes, within a minute). Takes a final reading and posts the results (top five per statistic, reward) in the guild's welcome channel. The message names the winner of each statistic (everyone tied for first) and tags them if registered and still in the server; an alt's win tags its owner, and an unregistered winner is named in bold. If Battle.net can't be read, the last refresh is used. The name can then be reused. |
| `/event edit name ends` | Admin, Officer+ of that guild | Changes when an event ends, before or after it starts. Same format as `/event create`; must be in the future. |
| `/event cancel name` | Admin, Officer+ of that guild | Deletes an event that hasn't ended, without posting anything. |

### Rank ladder: `/ladder`, `/rank`, `/progress` (WoW: Forever)

Per-character guild ranks, promoted one rank per week from Battle.net and the GuildOS addon's Roster
export. See [Rank ladder](BOT_GUIDE.md#rank-ladder-wow-forever) in the guide for the ranks and rules.

| Command | Who | What it does |
| --- | --- | --- |
| `/ladder roles [rank] [role] [guild]` | Admin | Sets the Discord role for a rank (2 Pupil to 10 Headmaster); no `role` clears it; no `rank` lists them all. Frostling (rank 1) is always the guild's member role. The role can't be the guild's member, initiate or officer role, or another rank's role. Players' roles are brought up to date straight away. Private reply. |
| `/ladder update [roster] [guild]` | Admin, Officer+ of that guild | The Saturday update. `roster` is the **Roster** CSV exported by GuildOS. **With a CSV**: uploaded on Saturday before 12:00 PM Pacific it is **held** and the update runs by itself at noon (private preview now; cancel with `/ladder cancel`); uploaded any other time, if this promotion week hasn't been applied yet, it **applies at once** (no Apply button); if the week already ran (and wasn't voided) you get the preview with **Apply**. **Without a CSV** it shows the preview of the last import's values with **Apply**. Applying saves ranks, updates Discord roles, posts one promotion message in the welcome channel and a summary with the in-game ranks in the officer channel. Inactive characters (30+ days) drop one rank per week, silently. If the automatic noon run fails, officers are told straight away and it retries once 15 minutes later; after a second failure use `/ladder run`. An applied update can be **voided**, and all promotions **skipped**, only on the officer web page. The guild needs a welcome and an officer channel. |
| `/ladder run [guild]` | Admin, Officer+ of that guild | Starts this week's promotions now, from the held CSV if there is one, else from the last import. Same as the web page's **Run promotions now**. |
| `/ladder cancel [guild]` | Admin, Officer+ of that guild | Cancels the CSV held for Saturday noon. |
| `/ladder set character [rank] [skip_promotion] [guild]` | Admin, Officer+ of that guild | Sets a character's rank by hand (not counted as that week's promotion), and/or `skip_promotion` Yes/No: Yes blocks this character's Saturday promotion for the current week, No lifts it. Icewarden and Headmaster can only be given, or changed, by admins. `character` is the in-game name (part of it works if only one matches). Private reply. |
| `/ladder lead character [remove] [guild]` | Admin, Officer+ of that guild | Records one event the character led (Frostsage needs 5). `remove` Yes takes one away. Private reply. |
| `/rank [member] [ingame_name]` | Anyone registered in a WoW: Forever guild | Rank card: current rank and since when, whether they're eligible for the next promotion (and what's missing if not), level, class, time in the guild, Discord link, raid attendance, max-rank professions, events led, Hall of Fewest Deaths place, last 3 rank changes and the player's other characters. `member` shows their main; `ingame_name` any character on the in-game roster; neither shows you. Public card, private errors; same channel limit as `/player stats`. |
| `/progress [member] [ingame_name]` | Anyone registered in a WoW: Forever guild | Checklist for the next rank with numbers (✅ met, ☐ not yet, ❔ unknown), e.g. `Level 37/40`, `9/14 days in the guild`, plus the "online in the last 7 days" check. Same options and channel limit as `/rank`. |

### Officer web page (not a command)

Bot admins and server administrators can also run the Saturday update (GuildOS upload, preview, Apply) and
mark WoW: Forever characters inactive on the [officer web page](BOT_GUIDE.md#officer-web-page), which also
shows every guild's roster with search and sorting. Its **Settings** tabs do the same as `/config auditlog`,
`/config statschannel`, `/config adminrole`, `/guild roles`, `/guild channels`, `/guild panel` (moving a
panel deletes the old one) and `/guild welcome` (its **Welcome** tab adds a preview, reset and test send), and hold the [Weather Report](BOT_GUIDE.md#weather-report) options, which have no
slash command.

### Buttons (not slash commands)

| Button | Where | What it does |
| --- | --- | --- |
| **Join** | Guild panel | Opens the application form for that game. |
| **Leave** | Guild panel | Removes your role and roster entry, or withdraws a pending application (with confirmation). |
| **Approve** / **Deny** | Application message | Officers of that guild, Officer+ and admins only; anyone else gets a private "not permitted" note. Deny offers an optional reason (officers only see it). |
