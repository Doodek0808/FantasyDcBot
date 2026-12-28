import os
import re
import asyncio
from datetime import datetime, timezone, timedelta

import discord
from discord import app_commands
from discord.ext import commands
from pymongo import AsyncMongoClient

TOKEN = os.getenv("DISCORD_TOKEN")
MONGO_URI = os.getenv("MONGO_URI")
GUILD_ID = os.getenv("GUILD_ID")

if not TOKEN or not MONGO_URI:
    raise RuntimeError("Set DISCORD_TOKEN and MONGO_URI in your hosting environment.")

mongo = AsyncMongoClient(MONGO_URI)
db = mongo["fantasy_bot"]
settings_db = db["guild_settings"]
warnings_db = db["warnings"]
custom_db = db["custom_commands"]

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

class FantasyBot(commands.Bot):
    async def setup_hook(self):
        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

bot = FantasyBot(command_prefix="!", intents=intents)

async def settings_for(guild_id):
    defaults = {
        "_id": guild_id,
        "automod_enabled": True,
        "block_invites": True,
        "blocked_words": [],
        "log_channel_id": None,
    }
    await settings_db.update_one({"_id": guild_id}, {"$setOnInsert": defaults}, upsert=True)
    return await settings_db.find_one({"_id": guild_id})

async def log_action(guild, text):
    cfg = await settings_for(guild.id)
    channel_id = cfg.get("log_channel_id")
    channel = guild.get_channel(channel_id) if channel_id else None
    if channel:
        try:
            await channel.send(text)
        except discord.HTTPException:
            pass

@bot.event
async def on_ready():
    print(f"Fantasy Bot online as {bot.user} ({bot.user.id})")

@bot.tree.command(name="ping", description="Check bot latency.")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(f"Pong! {round(bot.latency * 1000)}ms", ephemeral=True)

@bot.tree.command(name="server", description="Show server information.")
async def server(interaction: discord.Interaction):
    g = interaction.guild
    if not g:
        return await interaction.response.send_message("Use this in a server.", ephemeral=True)
    e = discord.Embed(title=g.name, color=discord.Color.blurple())
    e.add_field(name="Members", value=str(g.member_count or "Unknown"))
    e.add_field(name="Created", value=discord.utils.format_dt(g.created_at, "D"))
    if g.icon:
        e.set_thumbnail(url=g.icon.url)
    await interaction.response.send_message(embed=e)

@bot.tree.command(name="clear", description="Delete up to 100 recent messages.")
@app_commands.checks.has_permissions(manage_messages=True)
async def clear(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    if not isinstance(interaction.channel, discord.TextChannel):
        return await interaction.response.send_message("Use this in a text channel.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"Deleted {len(deleted)} messages.", ephemeral=True)
    await log_action(interaction.guild, f"Cleared {len(deleted)} messages in {interaction.channel.mention} by {interaction.user}.")

@bot.tree.command(name="kick", description="Kick a member.")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if member.top_role >= interaction.user.top_role and interaction.user.id != interaction.guild.owner_id:
        return await interaction.response.send_message("That member has an equal or higher role.", ephemeral=True)
    await member.kick(reason=reason)
    await interaction.response.send_message(f"Kicked {member}.")
    await log_action(interaction.guild, f"{member} was kicked by {interaction.user}. Reason: {reason}")

@bot.tree.command(name="ban", description="Ban a member.")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if member.top_role >= interaction.user.top_role and interaction.user.id != interaction.guild.owner_id:
        return await interaction.response.send_message("That member has an equal or higher role.", ephemeral=True)
    await member.ban(reason=reason)
    await interaction.response.send_message(f"Banned {member}.")
    await log_action(interaction.guild, f"{member} was banned by {interaction.user}. Reason: {reason}")

@bot.tree.command(name="timeout", description="Timeout a member.")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(interaction: discord.Interaction, member: discord.Member, minutes: app_commands.Range[int, 1, 40320], reason: str = "No reason provided"):
    if member.top_role >= interaction.user.top_role and interaction.user.id != interaction.guild.owner_id:
        return await interaction.response.send_message("That member has an equal or higher role.", ephemeral=True)
    await member.timeout(timedelta(minutes=minutes), reason=reason)
    await interaction.response.send_message(f"Timed out {member.mention} for {minutes} minutes.")
    await log_action(interaction.guild, f"{member} timed out by {interaction.user} for {minutes} minutes. Reason: {reason}")

@bot.tree.command(name="warn", description="Save a warning for a member.")
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str):
    await warnings_db.insert_one({
        "guild_id": interaction.guild.id,
        "user_id": member.id,
        "moderator_id": interaction.user.id,
        "reason": reason,
        "created_at": datetime.now(timezone.utc),
    })
    await interaction.response.send_message(f"Warned {member.mention}.", ephemeral=True)
    await log_action(interaction.guild, f"{member.mention} warned by {interaction.user.mention}. Reason: {reason}")

@bot.tree.command(name="warnings", description="View a member's warnings.")
@app_commands.checks.has_permissions(moderate_members=True)
async def warnings(interaction: discord.Interaction, member: discord.Member):
    rows = await warnings_db.find({"guild_id": interaction.guild.id, "user_id": member.id}).sort("created_at", -1).to_list(length=10)
    if not rows:
        return await interaction.response.send_message("No warnings found.", ephemeral=True)
    lines = [f"{i}. {r['reason']} (<t:{int(r['created_at'].timestamp())}:R>)" for i, r in enumerate(rows, 1)]
    await interaction.response.send_message("\n".join(lines), ephemeral=True)

custom = app_commands.Group(name="custom", description="Manage custom text commands.")

@custom.command(name="add", description="Create a custom !command.")
@app_commands.checks.has_permissions(manage_guild=True)
async def custom_add(interaction: discord.Interaction, name: str, response: str):
    name = re.sub(r"[^a-z0-9_-]", "", name.lower())[:32]
    if not name:
        return await interaction.response.send_message("Use letters, numbers, underscore or hyphen.", ephemeral=True)
    await custom_db.update_one(
        {"guild_id": interaction.guild.id, "name": name},
        {"$set": {"response": response, "created_by": interaction.user.id}},
        upsert=True,
    )
    await interaction.response.send_message(f"Saved !{name}.", ephemeral=True)

@custom.command(name="remove", description="Remove a custom command.")
@app_commands.checks.has_permissions(manage_guild=True)
async def custom_remove(interaction: discord.Interaction, name: str):
    result = await custom_db.delete_one({"guild_id": interaction.guild.id, "name": name.lower()})
    await interaction.response.send_message("Removed." if result.deleted_count else "Not found.", ephemeral=True)

@custom.command(name="list", description="List this server's custom commands.")
async def custom_list(interaction: discord.Interaction):
    rows = await custom_db.find({"guild_id": interaction.guild.id}).to_list(length=50)
    names = [f"!{row['name']}" for row in rows]
    await interaction.response.send_message(", ".join(names) if names else "No custom commands.", ephemeral=True)

bot.tree.add_command(custom)

@bot.tree.command(name="automod", description="Enable or disable AutoMod and invite blocking.")
@app_commands.checks.has_permissions(manage_guild=True)
async def automod(interaction: discord.Interaction, enabled: bool, block_invites: bool = True):
    await settings_db.update_one(
        {"_id": interaction.guild.id},
        {"$set": {"automod_enabled": enabled, "block_invites": block_invites}},
        upsert=True,
    )
    await interaction.response.send_message(
        f"AutoMod {'enabled' if enabled else 'disabled'}; invite blocking {'on' if block_invites else 'off'}.",
        ephemeral=True,
    )

@bot.tree.command(name="automodword", description="Add a blocked word or phrase.")
@app_commands.checks.has_permissions(manage_guild=True)
async def automod_word(interaction: discord.Interaction, word: str):
    await settings_db.update_one(
        {"_id": interaction.guild.id},
        {"$addToSet": {"blocked_words": word.lower()}},
        upsert=True,
    )
    await interaction.response.send_message(f"Added blocked phrase: {word}", ephemeral=True)

@bot.tree.command(name="setmodlog", description="Choose the moderation log channel.")
@app_commands.checks.has_permissions(manage_guild=True)
async def set_mod_log(interaction: discord.Interaction, channel: discord.TextChannel):
    await settings_db.update_one(
        {"_id": interaction.guild.id},
        {"$set": {"log_channel_id": channel.id}},
        upsert=True,
    )
    await interaction.response.send_message(f"Logs will be sent to {channel.mention}.", ephemeral=True)

@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return
    cfg = await settings_for(message.guild.id)
    if cfg.get("automod_enabled", True):
        content = message.content.lower()
        reason = None
        if cfg.get("block_invites", True) and re.search(r"(discord\.gg/|discord(app)?\.com/invite/)", content):
            reason = "Discord invite links are not allowed."
        if not reason and any(w and w in content for w in cfg.get("blocked_words", [])):
            reason = "Your message contains a blocked word or phrase."
        if reason:
            try:
                await message.delete()
                await message.channel.send(f"{message.author.mention} {reason}", delete_after=5)
                await log_action(message.guild, f"AutoMod removed a message from {message.author} in {message.channel.mention}.")
            except discord.Forbidden:
                pass
            return

    if message.content.startswith("!"):
        command_name = message.content[1:].split(maxsplit=1)[0].lower()
        row = await custom_db.find_one({"guild_id": message.guild.id, "name": command_name})
        if row:
            await message.channel.send(row["response"][:2000])

@bot.tree.error
async def on_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        message = "You do not have permission to use that command."
    else:
        print(f"Command error: {error!r}")
        message = "An error occurred while running that command."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)

async def main():
    try:
        await bot.start(TOKEN)
    finally:
        await mongo.close()

if __name__ == "__main__":
    asyncio.run(main())
