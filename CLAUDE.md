# Notes for Claude working on this bot

- `BOT_GUIDE.md` is the user-facing guide: features, Docker/Unraid setup, environment variables
  and every command.
- **After any change to the bot, update `BOT_GUIDE.md` in the same piece of work:**
  1. Add a dated entry at the top of its `## Changelog` section (newest first) saying what
     changed, any new or changed commands, and any setup steps (new `.env` values, rebuild
     needed, Discord permissions).
  2. Update every other section the change affects (command tables, environment variables,
     roster checks, daily checks, troubleshooting).
- Keep `README.md` consistent with the guide when commands or setup change.
