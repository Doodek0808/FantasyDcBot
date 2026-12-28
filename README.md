# FantasyDcBot

Python Discord bot using discord.py and MongoDB Atlas.

## Features
- Slash commands: /ping and /server
- Moderation: /clear, /kick, /ban, /timeout, /warn, /warnings
- Custom commands: /custom add, /custom remove, /custom list; invoke with !name
- AutoMod: Discord invite blocking and configurable blocked words
- Moderation logs: /setmodlog
- MongoDB persistence for server settings, custom commands and warnings

## Setup
1. Use Python 3.11 or newer.
2. Install dependencies: pip install -r requirements.txt
3. Add these environment variables in your host:
   - DISCORD_TOKEN: Discord bot token
   - MONGO_URI: MongoDB Atlas connection string
   - GUILD_ID: optional test server ID for instant slash-command sync
4. In Discord Developer Portal, enable Message Content Intent and Server Members Intent.
5. Invite the bot with bot and applications.commands scopes and the required moderation permissions.
6. Start the bot with: python main.py

Never commit your Discord token or MongoDB connection string.
