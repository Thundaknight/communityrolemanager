# Notes for Claude working on this bot

- `BOT_GUIDE.md` is the user-facing guide: features, Docker/Unraid setup and environment variables.
- `COMMANDS.md` is the single command reference (every slash command and button).
- **Whenever a command is added, removed, renamed, or its options, permissions or behaviour change,
  update `COMMANDS.md` in the same piece of work** (and its _Last updated_ date), then commit and
  push it to GitHub with the code change.
- **After any change to the bot, update `BOT_GUIDE.md` in the same piece of work:**
  1. Add a dated entry at the top of its `## Changelog` section (newest first) saying what
     changed, any new or changed commands, and any setup steps (new `.env` values, rebuild
     needed, Discord permissions).
  2. Update every other section the change affects (environment variables,
     roster checks, daily checks, troubleshooting).
- Keep `README.md` consistent with the guide when commands or setup change.
