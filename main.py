import os
import re
import sqlite3
from datetime import datetime, timezone, timedelta

from dotenv import load_dotenv

load_dotenv()

import discord
from discord import app_commands
from discord.ext import commands
from panel_bridge import PanelBridge

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("GUILD_ID")
DB_PATH = os.getenv("DATABASE_PATH", "fantasy_bot.db")

if not TOKEN:
    raise RuntimeError("Set DISCORD_TOKEN in your hosting environment.")

db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.execute("""
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id INTEGER PRIMARY KEY,
    automod_enabled INTEGER NOT NULL DEFAULT 1,
    block_invites INTEGER NOT NULL DEFAULT 1,
    blocked_words TEXT NOT NULL DEFAULT '',
    log_channel_id INTEGER
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    moderator_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS custom_commands (
    guild_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    response TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    PRIMARY KEY (guild_id, name)
)
""")
db.commit()

db.execute("""
CREATE TABLE IF NOT EXISTS custom_automations (
    guild_id INTEGER NOT NULL,
    trigger_text TEXT NOT NULL,
    action TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    created_by INTEGER NOT NULL,
    PRIMARY KEY (guild_id, trigger_text)
)
""")
db.commit()


def get_settings(guild_id: int):
    db.execute("INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (guild_id,))
    db.commit()
    return db.execute("SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,)).fetchone()


async def log_action(guild: discord.Guild, text: str):
    cfg = get_settings(guild.id)
    channel_id = cfg["log_channel_id"]
    channel = guild.get_channel(channel_id) if channel_id else None
    if channel:
        try:
            await channel.send(text)
        except discord.HTTPException:
            pass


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
panel_bridge = PanelBridge(bot, db, get_settings)


@bot.event
async def on_ready():
    print(f"Fantasy Bot online as {bot.user} ({bot.user.id})")
    await panel_bridge.start()


@bot.tree.command(name="ping", description="Check bot latency.")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(f"Pong! {round(bot.latency * 1000)}ms", ephemeral=True)


@bot.tree.command(name="server", description="Show server information.")
async def server(interaction: discord.Interaction):
    guild = interaction.guild
    if not guild:
        return await interaction.response.send_message("Use this in a server.", ephemeral=True)
    embed = discord.Embed(title=guild.name, color=discord.Color.blurple())
    embed.add_field(name="Members", value=str(guild.member_count or "Unknown"))
    embed.add_field(name="Created", value=discord.utils.format_dt(guild.created_at, "D"))
    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    await interaction.response.send_message(embed=embed)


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
    db.execute(
        "INSERT INTO warnings (guild_id, user_id, moderator_id, reason, created_at) VALUES (?, ?, ?, ?, ?)",
        (interaction.guild.id, member.id, interaction.user.id, reason, datetime.now(timezone.utc).isoformat()),
    )
    db.commit()
    await interaction.response.send_message(f"Warned {member.mention}.", ephemeral=True)
    await log_action(interaction.guild, f"{member.mention} warned by {interaction.user.mention}. Reason: {reason}")


@bot.tree.command(name="warnings", description="View a member's warnings.")
@app_commands.checks.has_permissions(moderate_members=True)
async def warnings(interaction: discord.Interaction, member: discord.Member):
    rows = db.execute(
        "SELECT reason, created_at FROM warnings WHERE guild_id = ? AND user_id = ? ORDER BY id DESC LIMIT 10",
        (interaction.guild.id, member.id),
    ).fetchall()
    if not rows:
        return await interaction.response.send_message("No warnings found.", ephemeral=True)
    lines = []
    for index, row in enumerate(rows, 1):
        stamp = int(datetime.fromisoformat(row["created_at"]).timestamp())
        lines.append(f"{index}. {row['reason']} (<t:{stamp}:R>)")
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


custom = app_commands.Group(name="custom", description="Manage custom text commands.")


@custom.command(name="add", description="Create a custom !command.")
@app_commands.checks.has_permissions(manage_guild=True)
async def custom_add(interaction: discord.Interaction, name: str, response: str):
    name = re.sub(r"[^a-z0-9_-]", "", name.lower())[:32]
    if not name:
        return await interaction.response.send_message("Use letters, numbers, underscore or hyphen.", ephemeral=True)
    db.execute(
        "INSERT INTO custom_commands (guild_id, name, response, created_by) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(guild_id, name) DO UPDATE SET response = excluded.response, created_by = excluded.created_by",
        (interaction.guild.id, name, response, interaction.user.id),
    )
    db.commit()
    await interaction.response.send_message(f"Saved !{name}.", ephemeral=True)


@custom.command(name="remove", description="Remove a custom command.")
@app_commands.checks.has_permissions(manage_guild=True)
async def custom_remove(interaction: discord.Interaction, name: str):
    cursor = db.execute(
        "DELETE FROM custom_commands WHERE guild_id = ? AND name = ?",
        (interaction.guild.id, name.lower()),
    )
    db.commit()
    await interaction.response.send_message("Removed." if cursor.rowcount else "Not found.", ephemeral=True)


@custom.command(name="list", description="List this server's custom commands.")
async def custom_list(interaction: discord.Interaction):
    rows = db.execute(
        "SELECT name FROM custom_commands WHERE guild_id = ? ORDER BY name",
        (interaction.guild.id,),
    ).fetchall()
    names = [f"!{row['name']}" for row in rows]
    await interaction.response.send_message(", ".join(names) if names else "No custom commands.", ephemeral=True)


bot.tree.add_command(custom)

automation = app_commands.Group(name="automation", description="Exact phrase actions.")
AUTOMATION_ACTIONS = [
    app_commands.Choice(name="Send a message", value="send"),
    app_commands.Choice(name="Reply to the message", value="reply"),
    app_commands.Choice(name="Delete trigger message", value="delete"),
    app_commands.Choice(name="Pin trigger message", value="pin"),
    app_commands.Choice(name="React to trigger message", value="react"),
    app_commands.Choice(name="Set channel slowmode", value="slowmode"),
    app_commands.Choice(name="Lock channel", value="lock"),
    app_commands.Choice(name="Unlock channel", value="unlock"),
    app_commands.Choice(name="Timeout the sender", value="timeout"),
    app_commands.Choice(name="Warn the sender", value="warn"),
]

@automation.command(name="create", description="Create an exact message trigger and action.")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.choices(action=AUTOMATION_ACTIONS)
async def automation_create(interaction: discord.Interaction, trigger: str, action: app_commands.Choice[str], value: str = ""):
    trigger = trigger.strip()
    if not trigger or len(trigger) > 180:
        return await interaction.response.send_message("Trigger must be 1 to 180 characters.", ephemeral=True)
    needs_value = {"send", "reply", "react", "slowmode", "timeout", "warn"}
    if action.value in needs_value and not value.strip():
        return await interaction.response.send_message("This action needs a value.", ephemeral=True)
    if action.value == "slowmode":
        try:
            n = int(value)
            if not 0 <= n <= 21600: raise ValueError
        except ValueError:
            return await interaction.response.send_message("Slowmode value must be 0 to 21600 seconds.", ephemeral=True)
    if action.value == "timeout":
        try:
            n = int(value)
            if not 1 <= n <= 40320: raise ValueError
        except ValueError:
            return await interaction.response.send_message("Timeout value must be 1 to 40320 minutes.", ephemeral=True)
    db.execute(
        "INSERT INTO custom_automations (guild_id,trigger_text,action,value,created_by) VALUES (?,?,?,?,?) "
        "ON CONFLICT(guild_id,trigger_text) DO UPDATE SET action=excluded.action,value=excluded.value,created_by=excluded.created_by",
        (interaction.guild.id, trigger, action.value, value.strip(), interaction.user.id)
    )
    db.commit()
    await interaction.response.send_message("Saved exact trigger: " + trigger + " -> " + action.name, ephemeral=True)

@automation.command(name="remove", description="Remove an exact phrase automation.")
@app_commands.checks.has_permissions(manage_guild=True)
async def automation_remove(interaction: discord.Interaction, trigger: str):
    cur = db.execute("DELETE FROM custom_automations WHERE guild_id=? AND lower(trigger_text)=lower(?)", (interaction.guild.id, trigger.strip()))
    db.commit()
    await interaction.response.send_message("Removed." if cur.rowcount else "Trigger not found.", ephemeral=True)

@automation.command(name="list", description="List exact phrase automations.")
async def automation_list(interaction: discord.Interaction):
    rows = db.execute("SELECT trigger_text,action,value FROM custom_automations WHERE guild_id=? ORDER BY trigger_text", (interaction.guild.id,)).fetchall()
    if not rows:
        return await interaction.response.send_message("No automations yet. Use /automation create.", ephemeral=True)
    lines = [row["trigger_text"] + " -> " + row["action"] + (": " + row["value"] if row["value"] else "") for row in rows]
    await interaction.response.send_message("\n".join(lines)[:1900], ephemeral=True)

bot.tree.add_command(automation)

async def run_exact_automation(message: discord.Message, action: str, value: str):
    guild, member, channel = message.guild, message.author, message.channel
    me = guild.me
    if action in {"send", "reply"}:
        text = value.replace("{user}", member.name).replace("{mention}", member.mention).replace("{channel}", channel.mention).replace("{server}", guild.name)
        if action == "send":
            await channel.send(text[:2000], allowed_mentions=discord.AllowedMentions.none())
        else:
            await message.reply(text[:2000], mention_author=False, allowed_mentions=discord.AllowedMentions.none())
    elif action == "react":
        await message.add_reaction(value)
    elif action in {"delete", "pin"}:
        if not member.guild_permissions.manage_messages:
            return
        if not me.guild_permissions.manage_messages:
            raise RuntimeError("Bot needs Manage Messages permission.")
        if action == "delete":
            await message.delete()
        else:
            await message.pin(reason="Custom exact phrase automation")
    elif action in {"slowmode", "lock", "unlock"}:
        if not member.guild_permissions.manage_channels:
            return
        if not me.guild_permissions.manage_channels:
            raise RuntimeError("Bot needs Manage Channels permission.")
        if not isinstance(channel, discord.TextChannel):
            raise RuntimeError("This action requires a text channel.")
        if action == "slowmode":
            await channel.edit(slowmode_delay=int(value), reason="Custom exact phrase automation")
        else:
            overwrite = channel.overwrites_for(guild.default_role)
            overwrite.send_messages = False if action == "lock" else None
            await channel.set_permissions(guild.default_role, overwrite=overwrite, reason="Custom exact phrase automation")
    elif action in {"timeout", "warn"}:
        if not member.guild_permissions.moderate_members:
            return
        if action == "timeout":
            if not me.guild_permissions.moderate_members:
                raise RuntimeError("Bot needs Moderate Members permission.")
            await member.timeout(timedelta(minutes=int(value)), reason="Custom exact phrase automation")
        else:
            db.execute("INSERT INTO warnings (guild_id,user_id,moderator_id,reason,created_at) VALUES (?,?,?,?,?)",
                       (guild.id, member.id, 0, value, datetime.now(timezone.utc).isoformat()))
            db.commit()
            await channel.send(member.mention + " received an automated warning.", allowed_mentions=discord.AllowedMentions.none())



@bot.tree.command(name="automod", description="Enable or disable AutoMod and invite blocking.")
@app_commands.checks.has_permissions(manage_guild=True)
async def automod(interaction: discord.Interaction, enabled: bool, block_invites: bool = True):
    db.execute(
        "INSERT INTO guild_settings (guild_id, automod_enabled, block_invites) VALUES (?, ?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET automod_enabled = excluded.automod_enabled, block_invites = excluded.block_invites",
        (interaction.guild.id, int(enabled), int(block_invites)),
    )
    db.commit()
    await interaction.response.send_message(
        f"AutoMod {'enabled' if enabled else 'disabled'}; invite blocking {'on' if block_invites else 'off'}.",
        ephemeral=True,
    )


@bot.tree.command(name="automodword", description="Add a blocked word or phrase.")
@app_commands.checks.has_permissions(manage_guild=True)
async def automod_word(interaction: discord.Interaction, word: str):
    cfg = get_settings(interaction.guild.id)
    words = [item for item in cfg["blocked_words"].split("\n") if item]
    if word.lower() not in words:
        words.append(word.lower())
    db.execute("UPDATE guild_settings SET blocked_words = ? WHERE guild_id = ?", ("\n".join(words), interaction.guild.id))
    db.commit()
    await interaction.response.send_message(f"Added blocked phrase: {word}", ephemeral=True)


@bot.tree.command(name="setmodlog", description="Choose the moderation log channel.")
@app_commands.checks.has_permissions(manage_guild=True)
async def set_mod_log(interaction: discord.Interaction, channel: discord.TextChannel):
    db.execute(
        "INSERT INTO guild_settings (guild_id, log_channel_id) VALUES (?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET log_channel_id = excluded.log_channel_id",
        (interaction.guild.id, channel.id),
    )
    db.commit()
    await interaction.response.send_message(f"Logs will be sent to {channel.mention}.", ephemeral=True)


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return
    cfg = get_settings(message.guild.id)
    if cfg["automod_enabled"]:
        content = message.content.lower()
        reason = None
        if cfg["block_invites"] and re.search(r"(discord\\.gg/|discord(app)?\\.com/invite/)", content):
            reason = "Discord invite links are not allowed."
        blocked_words = [word for word in cfg["blocked_words"].split("\\n") if word]
        if not reason and any(word in content for word in blocked_words):
            reason = "Your message contains a blocked word or phrase."
        if reason:
            try:
                await message.delete()
                await message.channel.send(f"{message.author.mention} {reason}", delete_after=5)
                await log_action(message.guild, f"AutoMod removed a message from {message.author} in {message.channel.mention}.")
            except discord.Forbidden:
                pass
            return

    row = db.execute(
        "SELECT action,value FROM custom_automations WHERE guild_id=? AND lower(trigger_text)=lower(?)",
        (message.guild.id, message.content.strip())
    ).fetchone()
    if row:
        try:
            await run_exact_automation(message, row["action"], row["value"])
        except Exception as exc:
            print(f"Exact phrase automation failed: {exc!r}")

    if message.content.startswith("!"):
        parts = message.content[1:].split(maxsplit=1)
        if parts:
            command_name = parts[0].lower()
            old = db.execute(
                "SELECT response FROM custom_commands WHERE guild_id=? AND name=?",
                (message.guild.id, command_name)
            ).fetchone()
            if old:
                await message.channel.send(old["response"][:2000], allowed_mentions=discord.AllowedMentions.none())
    await bot.process_commands(message)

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


try:
    bot.run(TOKEN)
finally:
    db.close()
