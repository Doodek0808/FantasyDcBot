# FantasyDcBot

Python Discord bot using discord.py and Python's built-in SQLite database. No MongoDB or external database is required.

## Features
- Slash commands: /ping and /server
- Moderation: /clear, /kick, /ban, /timeout, /warn, /warnings
- Custom commands: /custom add, /custom remove, /custom list; invoke with !name
- AutoMod: Discord invite blocking and configurable blocked words
- Moderation logs: /setmodlog
- Persistent storage in a local SQLite file (fantasy_bot.db)

## Wispbyte setup
1. Use a Python server with Python 3.11 or newer.
2. Set the startup file to main.py.
3. Install dependencies with: pip install -r requirements.txt
4. Add DISCORD_TOKEN as an environment variable.
5. Optionally add GUILD_ID with your Discord server ID for faster slash-command syncing.
6. Enable Message Content Intent and Server Members Intent in the Discord Developer Portal.
7. Invite the bot using the bot and applications.commands scopes.

The database file is created automatically as fantasy_bot.db. Keep it on persistent server storage so data survives restarts. Never commit your Discord token.
