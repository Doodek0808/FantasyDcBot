import os
import re
import sqlite3
import sys
import logging
import faulthandler
import asyncio
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta
from discord.ext import tasks

# Force startup diagnostics into the hosting console, even when the host buffers output.
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s', stream=sys.stdout, force=True)
faulthandler.enable(file=sys.stderr, all_threads=True)
print('Fantasy Bot process starting...', flush=True)

from dotenv import load_dotenv

load_dotenv()

import discord
from discord import app_commands
from discord.ext import commands

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("GUILD_ID")
DB_PATH = os.getenv("DATABASE_PATH", "fantasy_bot.db")
FANTASY_COSMETIC_API_URL = os.getenv("FANTASY_COSMETIC_API_URL", "https://fantasy-cosmetic-sync.leonardopetrovic2127.workers.dev/moderation/api")
DISCORD_BOT_API_KEY = os.getenv("DISCORD_BOT_API_KEY", "")

_license_api_checked = False


def _check_fantasy_license_api():
    if not re.fullmatch(r"[a-f0-9]{64}", DISCORD_BOT_API_KEY):
        print("[LICENSE API] Startup check failed: DISCORD_BOT_API_KEY is missing or malformed.", flush=True)
        return
    request = urllib.request.Request(
        FANTASY_COSMETIC_API_URL,
        headers={
            "Authorization": f"Bearer {DISCORD_BOT_API_KEY}",
            "User-Agent": "FantasyDiscordBot/1.0",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            print(f"[LICENSE API] Unexpected startup-check response: HTTP {response.status}.", flush=True)
    except urllib.error.HTTPError as exc:
        if exc.code == 405:
            print("[LICENSE API] Startup check passed: Worker route and Discord API key authentication are valid.", flush=True)
        elif exc.code == 401:
            print("[LICENSE API] Startup check failed: Cloudflare rejected DISCORD_BOT_API_KEY (HTTP 401).", flush=True)
        else:
            body = " ".join(exc.read().decode("utf-8", errors="replace").split())[:500]
            print(f"[LICENSE API] Startup check returned HTTP {exc.code}: {body or '<empty>'}", flush=True)
    except Exception as exc:
        print(f"[LICENSE API] Startup check could not reach Worker: {type(exc).__name__}: {exc}", flush=True)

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


# Cache frequently-read settings so every Discord message does not trigger SQLite writes.
_settings_cache = {}

def get_settings(guild_id: int):
    cached = _settings_cache.get(guild_id)
    if cached is not None:
        return cached
    row = db.execute("SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,)).fetchone()
    if row is None:
        db.execute("INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (guild_id,))
        db.commit()
        row = db.execute("SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,)).fetchone()
    _settings_cache[guild_id] = row
    return row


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
        self.add_view(TicketPanelView())
        self.add_view(TicketCloseView())
        self.add_view(PurchaseTicketView())
        if not temp_ban_expiry.is_running():
            temp_ban_expiry.start()


# Avoid downloading and caching every server member during startup. This can overwhelm
# small shared hosting CPU limits on larger Discord servers.
bot = FantasyBot(
    command_prefix="!",
    intents=intents,
    chunk_guilds_at_startup=False,
    member_cache_flags=discord.MemberCacheFlags.from_intents(intents),
)

# Persistent ticket system.
# Use separate execute calls rather than executescript so a stray comment or
# formatting character can never be interpreted as part of a SQL script.
db.execute("""
CREATE TABLE IF NOT EXISTS ticket_settings (
    guild_id INTEGER PRIMARY KEY,
    panel_channel_id INTEGER NOT NULL,
    support_role_id INTEGER
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS tickets (
    channel_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    opener_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    ticket_type TEXT NOT NULL DEFAULT 'support'
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS ticket_roles (
    guild_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    access TEXT NOT NULL CHECK(access IN ('manager','support')),
    PRIMARY KEY (guild_id, role_id, access)
)
""")
db.commit()

db.execute("""
CREATE TABLE IF NOT EXISTS ticket_purchase_cooldowns (
    guild_id INTEGER PRIMARY KEY,
    duration_seconds INTEGER NOT NULL,
    repeat_enabled INTEGER NOT NULL DEFAULT 0
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS ticket_purchase_cooldown_state (
    guild_id INTEGER PRIMARY KEY,
    cooldown_until REAL NOT NULL
)
""")
db.commit()

# Upgrade existing databases without losing ticket records.
ticket_columns = {row["name"] for row in db.execute("PRAGMA table_info(tickets)").fetchall()}
if "ticket_type" not in ticket_columns:
    db.execute("ALTER TABLE tickets ADD COLUMN ticket_type TEXT NOT NULL DEFAULT 'support'")
    db.commit()

for column, definition in {
    "payment_method": "TEXT",
    "purchase_duration": "TEXT",
    "minecraft_username": "TEXT",
    "license_key": "TEXT",
    "issue_status": "TEXT NOT NULL DEFAULT 'pending'",
}.items():
    if column not in ticket_columns:
        db.execute(f"ALTER TABLE tickets ADD COLUMN {column} {definition}")
db.commit()

# Migrate the old single support role into the new stackable role system.
for old_setting in db.execute("SELECT guild_id,support_role_id FROM ticket_settings WHERE support_role_id IS NOT NULL").fetchall():
    db.execute(
        "INSERT OR IGNORE INTO ticket_roles (guild_id,role_id,access) VALUES (?,?,'support')",
        (old_setting["guild_id"], old_setting["support_role_id"]),
    )
db.commit()


def ticket_role_ids(guild_id: int, access: str):
    rows = db.execute(
        "SELECT role_id FROM ticket_roles WHERE guild_id=? AND access=?",
        (guild_id, access),
    ).fetchall()
    return [row["role_id"] for row in rows]


def is_ticket_manager(member: discord.Member):
    if member.guild_permissions.manage_channels or member.guild_permissions.manage_guild or member.guild_permissions.administrator:
        return True
    configured = set(ticket_role_ids(member.guild.id, "manager"))
    return any(role.id in configured for role in member.roles)


class LicenseAPIError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _issue_fantasy_license(player: str, duration: str):
    if not re.fullmatch(r"[a-f0-9]{64}", DISCORD_BOT_API_KEY):
        raise LicenseAPIError("The Discord license API key is missing or invalid.", 401)

    # Resolve the entered Java username through Mojang first. The license
    # backend receives the UUID, not the username.
    username = player.strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{3,16}", username):
        raise LicenseAPIError("Enter a valid Minecraft Java username.", 400)
    lookup = urllib.request.Request(
        f"https://api.mojang.com/users/profiles/minecraft/{username}",
        headers={"User-Agent": "FantasyDiscordBot/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(lookup, timeout=15) as response:
            profile = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise LicenseAPIError("That Minecraft username was not found. Check the spelling and try again.", 400) from exc
        raise LicenseAPIError("Mojang's username lookup is temporarily unavailable. Try again shortly.", 503) from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise LicenseAPIError("Could not contact Mojang to look up that username. Try again shortly.", 503) from exc

    raw_uuid = profile.get("id") if isinstance(profile, dict) else None
    if not isinstance(raw_uuid, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", raw_uuid):
        raise LicenseAPIError("Mojang did not return a valid UUID for that username.", 400)
    player_uuid = (
        f"{raw_uuid[0:8]}-{raw_uuid[8:12]}-{raw_uuid[12:16]}-"
        f"{raw_uuid[16:20]}-{raw_uuid[20:32]}"
    )

    payload = json.dumps({"type": "license_issue", "player": player_uuid, "duration": duration}).encode("utf-8")
    request = urllib.request.Request(
        FANTASY_COSMETIC_API_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {DISCORD_BOT_API_KEY}",
            "Content-Type": "application/json",
            "User-Agent": "FantasyDiscordBot/1.0",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw_body = ""
        request_id = None
        try:
            raw_body = exc.read().decode("utf-8", errors="replace")
            details = json.loads(raw_body) if raw_body else {}
            if isinstance(details, dict):
                message = details.get("error")
                request_id = details.get("requestId")
                if not isinstance(message, str) or not message.strip():
                    errors = details.get("errors")
                    if isinstance(errors, list) and errors:
                        first_error = errors[0]
                        message = first_error.get("message") if isinstance(first_error, dict) else str(first_error)
            else:
                message = None
        except Exception:
            message = None
        if not isinstance(message, str) or not message.strip():
            message = f"The license service returned an unreadable HTTP {exc.code} response."
        safe_body = " ".join(raw_body.split())[:1200]
        print(
            f"[LICENSE API] HTTP {exc.code}; request_id={request_id or 'none'}; "
            f"response={safe_body or '<empty>'}",
            flush=True,
        )
        if request_id:
            message = f"{message} (reference {request_id})"
        raise LicenseAPIError(message, exc.code) from exc
    if not isinstance(result, dict):
        raise RuntimeError("The license service returned an invalid response.")
    issued = result.get("issued")
    if not isinstance(issued, dict) or not re.fullmatch(r"[a-f0-9]{64}", str(issued.get("token", ""))):
        raise RuntimeError("The license service did not return a valid license key.")
    return issued


async def issue_fantasy_license(player: str, duration: str):
    return await asyncio.to_thread(_issue_fantasy_license, player, duration)


async def apply_ticket_role_permissions(channel: discord.TextChannel, closed: bool):
    guild = channel.guild
    manager_ids = set(ticket_role_ids(guild.id, "manager"))
    # Only ticket managers have automatic access to every ticket.
    # Support roles are no longer granted blanket visibility.
    for role_id in manager_ids:
        role = guild.get_role(role_id)
        if role is None:
            continue
        is_manager = role_id in manager_ids
        await channel.set_permissions(
            role,
            view_channel=True,
            send_messages=(is_manager or not closed),
            read_message_history=True,
            manage_messages=is_manager,
        )


async def close_ticket_channel(channel: discord.TextChannel, actor: discord.abc.User):
    row = db.execute(
        "SELECT opener_id,status FROM tickets WHERE channel_id=? AND guild_id=?",
        (channel.id, channel.guild.id),
    ).fetchone()
    if not row or row["status"] != "open":
        return False
    opener = channel.guild.get_member(row["opener_id"])
    if opener:
        await channel.set_permissions(
            opener, view_channel=True, send_messages=False, read_message_history=True,
            reason=f"Ticket closed by {actor}",
        )
    await apply_ticket_role_permissions(channel, closed=True)
    db.execute("UPDATE tickets SET status='closed' WHERE channel_id=?", (channel.id,))
    db.commit()
    try:
        if not channel.name.startswith("closed-"):
            await channel.edit(name=("closed-" + channel.name)[:100], reason=f"Ticket closed by {actor}")
    except discord.HTTPException:
        pass
    await channel.send(embed=discord.Embed(
        title="Ticket closed",
        description=f"Closed by {actor.mention}. Ticket managers can still reply. Support roles are now read-only.",
        color=discord.Color.orange(),
        timestamp=datetime.now(timezone.utc),
    ))
    return True


class TicketCloseView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Close ticket", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="fantasy_ticket_close_v1")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
            return await interaction.response.send_message("This is not a ticket channel.", ephemeral=True)
        row = db.execute(
            "SELECT opener_id,status FROM tickets WHERE channel_id=? AND guild_id=?",
            (interaction.channel.id, interaction.guild.id),
        ).fetchone()
        if not row or row["status"] != "open":
            return await interaction.response.send_message("This ticket is already closed or is not registered.", ephemeral=True)
        if interaction.user.id != row["opener_id"] and not is_ticket_manager(interaction.user):
            return await interaction.response.send_message("Only the ticket creator or a configured ticket manager can close this ticket.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        await close_ticket_channel(interaction.channel, interaction.user)
        await interaction.followup.send("Ticket closed.", ephemeral=True)


class PurchasePaymentView(discord.ui.View):
    def __init__(self, panel: "TicketPanelView"):
        super().__init__(timeout=180)
        self.panel = panel

    @discord.ui.button(label="PayPal", style=discord.ButtonStyle.primary, emoji="💳")
    async def paypal(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.panel.create_ticket(interaction, "purchase", "PayPal")

    @discord.ui.button(label="Crypto", style=discord.ButtonStyle.success)
    async def crypto(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.panel.create_ticket(interaction, "purchase", "Crypto")


class PurchaseDetailsModal(discord.ui.Modal, title="Minecraft account details"):
    minecraft_username = discord.ui.TextInput(
        label="Minecraft Java username",
        placeholder="Your exact Minecraft username",
        min_length=3,
        max_length=16,
        required=True,
    )

    def __init__(self, channel_id: int, opener_id: int):
        super().__init__(timeout=300)
        self.channel_id = channel_id
        self.opener_id = opener_id

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.opener_id or not isinstance(interaction.channel, discord.TextChannel) or interaction.channel.id != self.channel_id:
            return await interaction.response.send_message("Only the ticket creator can set the Minecraft account.", ephemeral=True)
        username = str(self.minecraft_username.value).strip()
        if not re.fullmatch(r"[A-Za-z0-9_]{3,16}", username):
            return await interaction.response.send_message("Enter a valid Minecraft Java username.", ephemeral=True)
        db.execute(
            "UPDATE tickets SET minecraft_username=? WHERE channel_id=? AND opener_id=? AND ticket_type='purchase'",
            (username, self.channel_id, self.opener_id),
        )
        db.commit()
        await interaction.response.send_message(f"Minecraft account saved as **{username}**.", ephemeral=True)


class PurchaseTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.select(
        placeholder="Choose your license duration",
        custom_id="fantasy_purchase_duration_v1",
        min_values=1,
        max_values=1,
        options=[
            discord.SelectOption(label="1 Month", value="month", description="License valid for one month"),
            discord.SelectOption(label="Lifetime", value="permanent", description="Permanent license"),
        ],
    )
    async def choose_duration(self, interaction: discord.Interaction, select: discord.ui.Select):
        row = db.execute(
            "SELECT opener_id,ticket_type FROM tickets WHERE channel_id=?",
            (interaction.channel_id,),
        ).fetchone()
        if not row or row["ticket_type"] != "purchase" or row["opener_id"] != interaction.user.id:
            return await interaction.response.send_message("Only the ticket creator can choose the duration.", ephemeral=True)
        duration = select.values[0]
        db.execute("UPDATE tickets SET purchase_duration=? WHERE channel_id=?", (duration, interaction.channel_id))
        db.commit()
        label = "1 Month" if duration == "month" else "Lifetime"
        await interaction.response.send_message(f"License duration set to **{label}**.", ephemeral=True)

    @discord.ui.button(
        label="Set Minecraft username",
        style=discord.ButtonStyle.secondary,
        emoji="🎮",
        custom_id="fantasy_purchase_username_v1",
    )
    async def set_username(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = db.execute(
            "SELECT opener_id,ticket_type FROM tickets WHERE channel_id=?",
            (interaction.channel_id,),
        ).fetchone()
        if not row or row["ticket_type"] != "purchase" or row["opener_id"] != interaction.user.id:
            return await interaction.response.send_message("Only the ticket creator can set the Minecraft account.", ephemeral=True)
        await interaction.response.send_modal(PurchaseDetailsModal(interaction.channel_id, interaction.user.id))

    @discord.ui.button(
        label="Payment received",
        style=discord.ButtonStyle.success,
        emoji="✅",
        custom_id="fantasy_purchase_paid_v1",
    )
    async def payment_received(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.guild or not isinstance(interaction.user, discord.Member) or not is_ticket_manager(interaction.user):
            return await interaction.response.send_message("Only configured ticket managers can confirm payment.", ephemeral=True)
        row = db.execute(
            "SELECT * FROM tickets WHERE channel_id=? AND guild_id=? AND ticket_type='purchase'",
            (interaction.channel_id, interaction.guild.id),
        ).fetchone()
        if not row:
            return await interaction.response.send_message("This is not a registered purchase ticket.", ephemeral=True)
        if row["issue_status"] == "issued" and row["license_key"]:
            return await interaction.response.send_message("A license has already been issued for this ticket.", ephemeral=True)
        if row["issue_status"] == "processing":
            return await interaction.response.send_message("A license request is already processing. Do not press again.", ephemeral=True)
        if not row["purchase_duration"] or not row["minecraft_username"]:
            return await interaction.response.send_message("The buyer must choose a duration and submit their Minecraft username first.", ephemeral=True)

        changed = db.execute(
            "UPDATE tickets SET issue_status='processing' WHERE channel_id=? AND issue_status='pending'",
            (interaction.channel_id,),
        ).rowcount
        if changed != 1:
            return await interaction.response.send_message("This purchase is already being processed or needs staff review.", ephemeral=True)
        db.commit()
        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            issued = await issue_fantasy_license(row["minecraft_username"], row["purchase_duration"])
        except LicenseAPIError as exc:
            if exc.status in (400, 401, 403, 405):
                db.execute("UPDATE tickets SET issue_status='pending' WHERE channel_id=? AND issue_status='processing'", (interaction.channel_id,))
                db.commit()
                await interaction.followup.send(f"License service rejected the request: {exc}", ephemeral=True)
            else:
                print(f"License API response uncertain for ticket {interaction.channel_id}: {exc!r}")
                await interaction.followup.send("The license service response was uncertain. This ticket is locked against duplicate issuance and needs staff review.", ephemeral=True)
            return
        except Exception as exc:
            print(f"License issuance failed for ticket {interaction.channel_id}: {exc!r}")
            await interaction.followup.send("The license service did not return a confirmed result. This ticket is locked against duplicate issuance and needs staff review.", ephemeral=True)
            return

        license_key = issued["token"]
        db.execute(
            "UPDATE tickets SET issue_status='issued',license_key=? WHERE channel_id=? AND issue_status='processing'",
            (license_key, interaction.channel_id),
        )
        db.commit()

        duration_label = "1 Month" if row["purchase_duration"] == "month" else "Lifetime"
        buyer = interaction.guild.get_member(row["opener_id"])
        if buyer is None:
            try:
                buyer = await interaction.guild.fetch_member(row["opener_id"])
            except discord.HTTPException:
                buyer = None
        delivery = discord.Embed(
            title="Fantasy Client license",
            description=(
                f"**Minecraft account:** {row['minecraft_username']}\n"
                f"**Duration:** {duration_label}\n\n"
                f"**Your license key:**\n{license_key}\n\n"
                "Keep this key private. Do not share it with anyone."
            ),
            color=discord.Color.green(),
            timestamp=datetime.now(timezone.utc),
        )
        delivered_by_dm = False
        if buyer:
            try:
                await buyer.send(embed=delivery)
                delivered_by_dm = True
            except discord.HTTPException:
                pass
        if not delivered_by_dm:
            await interaction.channel.send(
                content=f"<@{row['opener_id']}>",
                embed=delivery,
                allowed_mentions=discord.AllowedMentions(users=True, roles=False),
            )
        await interaction.followup.send(
            "Payment confirmed and the license was issued. " + ("The key was sent by DM." if delivered_by_dm else "The buyer's private ticket contains the key because DMs were unavailable."),
            ephemeral=True,
        )


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def create_ticket(self, interaction: discord.Interaction, ticket_type: str, payment_method: str | None = None):
        guild = interaction.guild
        if not guild:
            return await interaction.response.send_message("Tickets can only be opened inside a server.", ephemeral=True)

        # Purchase cooldowns only affect purchase tickets, never support tickets.
        if ticket_type == "purchase":
            cooldown = db.execute(
                "SELECT cooldown_until FROM ticket_purchase_cooldown_state WHERE guild_id=?",
                (guild.id,),
            ).fetchone()
            now = datetime.now(timezone.utc).timestamp()
            if cooldown and cooldown["cooldown_until"] > now:
                remaining = max(1, int(cooldown["cooldown_until"] - now + 0.999))
                if remaining >= 3600:
                    wait_text = f"{remaining // 3600}h {(remaining % 3600) // 60}m"
                elif remaining >= 60:
                    wait_text = f"{remaining // 60}m {remaining % 60}s"
                else:
                    wait_text = f"{remaining}s"
                return await interaction.response.send_message(
                    f"New purchase tickets are on cooldown. Please wait **{wait_text}** before buying.",
                    ephemeral=True,
                )
        existing = db.execute(
            "SELECT channel_id FROM tickets WHERE guild_id=? AND opener_id=? AND status='open'",
            (guild.id, interaction.user.id),
        ).fetchone()
        if existing:
            channel = guild.get_channel(existing["channel_id"])
            if channel:
                return await interaction.response.send_message(f"You already have an open ticket: {channel.mention}", ephemeral=True)
            db.execute("UPDATE tickets SET status='closed' WHERE channel_id=?", (existing["channel_id"],))
            db.commit()
        settings = db.execute("SELECT panel_channel_id FROM ticket_settings WHERE guild_id=?", (guild.id,)).fetchone()
        if not settings:
            return await interaction.response.send_message("Tickets are not configured yet. Ask an administrator to run /ticket setup.", ephemeral=True)
        panel_channel = guild.get_channel(settings["panel_channel_id"])
        category = panel_channel.category if isinstance(panel_channel, discord.TextChannel) else None
        bot_member = guild.me
        if not bot_member or not bot_member.guild_permissions.manage_channels:
            return await interaction.response.send_message("The bot needs Manage Channels permission to create tickets.", ephemeral=True)
        safe_name = re.sub(r"[^a-z0-9-]", "", interaction.user.name.lower().replace(" ", "-"))[:18] or "member"
        label = "purchase" if ticket_type == "purchase" else "support"
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True, embed_links=True),
            bot_member: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_channels=True, manage_messages=True),
        }
        # Managers retain staff access. Ordinary support roles do not automatically see every ticket.
        for role_id in ticket_role_ids(guild.id, "manager"):
            role = guild.get_role(role_id)
            if role:
                overwrites[role] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, read_message_history=True, manage_messages=True
                )
        await interaction.response.defer(ephemeral=True, thinking=True)
        ticket_channel = None
        try:
            ticket_channel = await guild.create_text_channel(
                name=f"{label}-{safe_name}", category=category, overwrites=overwrites,
                topic=f"{label.title()} ticket opened by {interaction.user} ({interaction.user.id})",
                reason=f"{label.title()} ticket opened by {interaction.user}",
            )
            db.execute(
                "INSERT INTO tickets (channel_id,guild_id,opener_id,status,created_at,ticket_type,payment_method) VALUES (?,?,?,'open',?,?,?)",
                (ticket_channel.id, guild.id, interaction.user.id, datetime.now(timezone.utc).isoformat(), ticket_type, payment_method),
            )
            db.commit()

            # Start the configured cooldown after a purchase ticket is successfully created.
            if ticket_type == "purchase":
                cooldown_cfg = db.execute(
                    "SELECT duration_seconds,repeat_enabled FROM ticket_purchase_cooldowns WHERE guild_id=?",
                    (guild.id,),
                ).fetchone()
                if cooldown_cfg:
                    until = datetime.now(timezone.utc).timestamp() + cooldown_cfg["duration_seconds"]
                    db.execute(
                        "INSERT INTO ticket_purchase_cooldown_state (guild_id,cooldown_until) VALUES (?,?) "
                        "ON CONFLICT(guild_id) DO UPDATE SET cooldown_until=excluded.cooldown_until",
                        (guild.id, until),
                    )
                    if not cooldown_cfg["repeat_enabled"]:
                        db.execute("DELETE FROM ticket_purchase_cooldowns WHERE guild_id=?", (guild.id,))
                    db.commit()

            title = "Client purchase ticket" if ticket_type == "purchase" else "Support ticket"
            description = (
                f"**Selected payment method:** {payment_method}\n\nChoose a duration and submit your Minecraft Java username below. "
                "A ticket manager will provide payment instructions. Your license is only generated after staff confirms payment."
                if ticket_type == "purchase" else
                "Describe the issue you need help with and our team will assist."
            )
            embed = discord.Embed(
                title=f"🎫 {title}",
                description=f"Welcome {interaction.user.mention}. This channel is private to you, ticket managers and the bot.\n\n{description}\n\nPress **Close ticket** when it is resolved.",
                color=discord.Color.blurple(), timestamp=datetime.now(timezone.utc),
            )
            embed.set_footer(text=f"Ticket ID: {ticket_channel.id}")
            if ticket_type == "purchase":
                await ticket_channel.send(content=interaction.user.mention, embed=embed, view=PurchaseTicketView(),
                    allowed_mentions=discord.AllowedMentions(users=True, roles=False))
                await ticket_channel.send("Ticket controls", view=TicketCloseView())
            else:
                await ticket_channel.send(content=interaction.user.mention, embed=embed, view=TicketCloseView(),
                    allowed_mentions=discord.AllowedMentions(users=True, roles=False))
            await interaction.followup.send(f"Your {label} ticket has been created: {ticket_channel.mention}", ephemeral=True)
        except Exception as exc:
            print(f"Ticket creation failed: {exc!r}")
            if ticket_channel:
                try:
                    await ticket_channel.delete(reason="Ticket setup failed")
                except discord.HTTPException:
                    pass
            await interaction.followup.send("I could not create your ticket. Check the bot's Manage Channels permission.", ephemeral=True)

    @discord.ui.button(label="Client purchase", style=discord.ButtonStyle.success, emoji="🛒", custom_id="fantasy_ticket_purchase_v1")
    async def purchase_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title="Choose a payment method",
            description="Select how you intend to pay for your purchase.",
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(
            embed=embed,
            view=PurchasePaymentView(self),
            ephemeral=True,
        )

    @discord.ui.button(label="Support", style=discord.ButtonStyle.primary, emoji="🛠️", custom_id="fantasy_ticket_support_v1")
    async def support_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.create_ticket(interaction, "support")

ticket = app_commands.Group(name="ticket", description="Open, close and configure support tickets.")
ticket_roles = app_commands.Group(name="role", description="Configure stackable ticket access roles.")
ticket.add_command(ticket_roles)


@ticket.command(name="cooldown", description="Set or disable the purchase ticket cooldown.")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.choices(unit=[
    app_commands.Choice(name="Seconds", value="seconds"),
    app_commands.Choice(name="Minutes", value="minutes"),
    app_commands.Choice(name="Hours", value="hours"),
])
async def ticket_cooldown(
    interaction: discord.Interaction,
    duration: str,
    unit: app_commands.Choice[str] = None,
    repeat: bool = False,
):
    if not interaction.guild:
        return await interaction.response.send_message("Use this command inside a server.", ephemeral=True)

    if duration.strip().casefold() == "disable":
        db.execute("DELETE FROM ticket_purchase_cooldowns WHERE guild_id=?", (interaction.guild.id,))
        db.execute("DELETE FROM ticket_purchase_cooldown_state WHERE guild_id=?", (interaction.guild.id,))
        db.commit()
        return await interaction.response.send_message("Purchase ticket cooldown disabled.", ephemeral=True)

    if not re.fullmatch(r"\d{1,6}", duration.strip()) or unit is None:
        return await interaction.response.send_message(
            "Enter a number and choose seconds, minutes or hours. To disable it, use /ticket cooldown disable.",
            ephemeral=True,
        )

    amount = int(duration)
    if amount < 1 or amount > 720:
        return await interaction.response.send_message("Duration must be between 1 and 720 units.", ephemeral=True)

    multiplier = {"seconds": 1, "minutes": 60, "hours": 3600}[unit.value]
    duration_seconds = amount * multiplier
    db.execute(
        "INSERT INTO ticket_purchase_cooldowns (guild_id,duration_seconds,repeat_enabled) VALUES (?,?,?) "
        "ON CONFLICT(guild_id) DO UPDATE SET duration_seconds=excluded.duration_seconds,repeat_enabled=excluded.repeat_enabled",
        (interaction.guild.id, duration_seconds, int(repeat)),
    )
    db.commit()

    if duration_seconds >= 3600:
        duration_text = f"{duration_seconds // 3600} hour(s)"
    elif duration_seconds >= 60:
        duration_text = f"{duration_seconds // 60} minute(s)"
    else:
        duration_text = f"{duration_seconds} second(s)"
    mode_text = "after every purchase ticket" if repeat else "once after the next purchase ticket"
    await interaction.response.send_message(
        f"Purchase cooldown set to **{duration_text}**. It will apply {mode_text}.",
        ephemeral=True,
    )


@ticket.command(name="setup", description="Create or update the ticket panel.")
@app_commands.checks.has_permissions(manage_guild=True)
async def ticket_setup(interaction: discord.Interaction, channel: discord.TextChannel):
    if not interaction.guild:
        return await interaction.response.send_message("Use this command in a server.", ephemeral=True)
    if not interaction.guild.me.guild_permissions.manage_channels:
        return await interaction.response.send_message("I need Manage Channels permission to create private ticket channels.", ephemeral=True)
    db.execute(
        "INSERT INTO ticket_settings (guild_id,panel_channel_id,support_role_id) VALUES (?,?,NULL) "
        "ON CONFLICT(guild_id) DO UPDATE SET panel_channel_id=excluded.panel_channel_id",
        (interaction.guild.id, channel.id),
    )
    db.commit()
    embed = discord.Embed(
        title="🎫 Need help? Open a ticket",
        description="Choose the type of ticket you need.\n\n🛒 **Client purchase** for purchase enquiries\n🛠️ **Support** for help and technical issues\n\nEach ticket is private to its creator, ticket managers and the bot. Other members and support roles cannot see it.",
        color=discord.Color.blurple(),
    )
    embed.set_footer(text=f"{interaction.guild.name} • Support centre")
    await channel.send(embed=embed, view=TicketPanelView())
    await interaction.response.send_message(f"Ticket panel posted in {channel.mention}.", ephemeral=True)


@ticket_roles.command(name="add", description="Add a role to ticket managers or support staff.")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.choices(access=[
    app_commands.Choice(name="Ticket manager", value="manager"),
    app_commands.Choice(name="Support staff", value="support"),
])
async def ticket_role_add(interaction: discord.Interaction, role: discord.Role, access: app_commands.Choice[str]):
    if not interaction.guild:
        return await interaction.response.send_message("Use this command in a server.", ephemeral=True)
    db.execute("INSERT OR IGNORE INTO ticket_roles (guild_id,role_id,access) VALUES (?,?,?)",
        (interaction.guild.id, role.id, access.value))
    db.commit()
    # Only manager roles receive automatic access to every ticket.
    # Support roles must be explicitly added to an individual ticket by its creator/manager.
    if access.value == "manager":
        rows = db.execute("SELECT channel_id,status FROM tickets WHERE guild_id=?", (interaction.guild.id,)).fetchall()
        for row in rows:
            channel = interaction.guild.get_channel(row["channel_id"])
            if isinstance(channel, discord.TextChannel):
                await channel.set_permissions(role, view_channel=True, send_messages=True,
                    read_message_history=True, manage_messages=True)
    await interaction.response.send_message(f"Added {role.mention} as {'a ticket manager' if access.value == 'manager' else 'support staff'}.", ephemeral=True)


@ticket_roles.command(name="remove", description="Remove a role from ticket access.")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.choices(access=[
    app_commands.Choice(name="Ticket manager", value="manager"),
    app_commands.Choice(name="Support staff", value="support"),
])
async def ticket_role_remove(interaction: discord.Interaction, role: discord.Role, access: app_commands.Choice[str]):
    if not interaction.guild:
        return await interaction.response.send_message("Use this command in a server.", ephemeral=True)
    db.execute("DELETE FROM ticket_roles WHERE guild_id=? AND role_id=? AND access=?",
        (interaction.guild.id, role.id, access.value))
    db.commit()
    rows = db.execute("SELECT channel_id,status FROM tickets WHERE guild_id=?", (interaction.guild.id,)).fetchall()
    still_manager = role.id in ticket_role_ids(interaction.guild.id, "manager")
    still_support = role.id in ticket_role_ids(interaction.guild.id, "support")
    for row in rows:
        channel = interaction.guild.get_channel(row["channel_id"])
        if isinstance(channel, discord.TextChannel):
            if still_manager or still_support:
                await channel.set_permissions(
                    role, view_channel=True,
                    send_messages=(still_manager or row["status"] == "open"),
                    read_message_history=True, manage_messages=still_manager
                )
            else:
                await channel.set_permissions(role, overwrite=None)
    await interaction.response.send_message(f"Removed {role.mention} from ticket access. Members may still have access through other Discord roles.", ephemeral=True)


@ticket.command(name="settings", description="Show configured ticket roles and panel.")
@app_commands.checks.has_permissions(manage_guild=True)
async def ticket_settings_command(interaction: discord.Interaction):
    if not interaction.guild:
        return await interaction.response.send_message("Use this command in a server.", ephemeral=True)
    cfg = db.execute("SELECT panel_channel_id FROM ticket_settings WHERE guild_id=?", (interaction.guild.id,)).fetchone()
    panel = interaction.guild.get_channel(cfg["panel_channel_id"]) if cfg else None
    managers = [interaction.guild.get_role(rid) for rid in ticket_role_ids(interaction.guild.id, "manager")]
    support = [interaction.guild.get_role(rid) for rid in ticket_role_ids(interaction.guild.id, "support")]
    fmt = lambda roles: ", ".join(role.mention for role in roles if role) or "None configured"
    embed = discord.Embed(title="Ticket settings", color=discord.Color.blurple())
    embed.add_field(name="Panel channel", value=panel.mention if panel else "Not configured", inline=False)
    embed.add_field(name="Ticket managers", value=fmt(managers), inline=False)
    embed.add_field(name="Support staff", value=fmt(support) + " (not automatically added to private tickets)", inline=False)
    embed.add_field(name="Ticket privacy", value="Only the ticket creator, configured ticket managers and the bot can view tickets. Support roles are not given automatic access.", inline=False)
    embed.add_field(name="Closed tickets", value="Managers can reply. The ticket creator becomes read-only.", inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@ticket.command(name="close", description="Close the ticket you are in.")
async def ticket_close_command(interaction: discord.Interaction):
    if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
        return await interaction.response.send_message("Use this inside a ticket channel.", ephemeral=True)
    row = db.execute("SELECT opener_id,status FROM tickets WHERE channel_id=? AND guild_id=?",
        (interaction.channel.id, interaction.guild.id)).fetchone()
    if not row:
        return await interaction.response.send_message("This channel is not a registered ticket.", ephemeral=True)
    if interaction.user.id != row["opener_id"] and not is_ticket_manager(interaction.user):
        return await interaction.response.send_message("Only the ticket creator or a configured ticket manager can close this ticket.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    if await close_ticket_channel(interaction.channel, interaction.user):
        await interaction.followup.send("Ticket closed.", ephemeral=True)
    else:
        await interaction.followup.send("This ticket is already closed.", ephemeral=True)


@ticket.command(name="reopen", description="Reopen a closed ticket (ticket managers only).")
async def ticket_reopen_command(interaction: discord.Interaction):
    if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
        return await interaction.response.send_message("Use this inside a ticket channel.", ephemeral=True)
    if not is_ticket_manager(interaction.user):
        return await interaction.response.send_message("Only configured ticket managers can reopen tickets.", ephemeral=True)
    row = db.execute("SELECT opener_id,status FROM tickets WHERE channel_id=? AND guild_id=?",
        (interaction.channel.id, interaction.guild.id)).fetchone()
    if not row or row["status"] != "closed":
        return await interaction.response.send_message("This is not a closed ticket.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    opener = interaction.guild.get_member(row["opener_id"])
    if opener:
        await interaction.channel.set_permissions(opener, view_channel=True, send_messages=True, read_message_history=True)
    await apply_ticket_role_permissions(interaction.channel, closed=False)
    db.execute("UPDATE tickets SET status='open' WHERE channel_id=?", (interaction.channel.id,))
    db.commit()
    new_name = interaction.channel.name.removeprefix("closed-")
    await interaction.channel.edit(name=new_name[:100], reason=f"Ticket reopened by {interaction.user}")
    await interaction.channel.send(embed=discord.Embed(
        title="Ticket reopened", description=f"Reopened by {interaction.user.mention}. Support staff can reply again.",
        color=discord.Color.green(), timestamp=datetime.now(timezone.utc)))
    await interaction.followup.send("Ticket reopened.", ephemeral=True)



# Channel typing locks: everyone can still view, only explicitly added members can type.
db.executescript("""
CREATE TABLE IF NOT EXISTS channel_lock_members (
    channel_id INTEGER NOT NULL,
    member_id INTEGER NOT NULL,
    PRIMARY KEY (channel_id, member_id)
);
CREATE TABLE IF NOT EXISTS channel_lock_roles (
    channel_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    PRIMARY KEY (channel_id, role_id)
)
""")
db.commit()

channel_lock = app_commands.Group(name="channel-lock", description="Restrict who can type without hiding the channel.")


def can_manage_channel_lock(interaction: discord.Interaction):
    return bool(interaction.guild and isinstance(interaction.user, discord.Member)
                and (interaction.user.guild_permissions.manage_channels
                     or interaction.user.guild_permissions.administrator))


@channel_lock.command(name="add", description="Allow a member to type in this locked channel.")
async def channel_lock_add(interaction: discord.Interaction, member: discord.Member):
    if not can_manage_channel_lock(interaction):
        return await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
    if not isinstance(interaction.channel, discord.TextChannel):
        return await interaction.response.send_message("Use this in a text channel.", ephemeral=True)
    channel = interaction.channel
    if not channel.permissions_for(interaction.guild.default_role).view_channel:
        return await interaction.response.send_message("This channel is not visible to @everyone. This lock system keeps the channel visible.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    default_overwrite = channel.overwrites_for(interaction.guild.default_role)
    default_overwrite.view_channel = True
    default_overwrite.send_messages = False
    await channel.set_permissions(interaction.guild.default_role, overwrite=default_overwrite,
                                  reason=f"Typing lock configured by {interaction.user}")
    member_overwrite = channel.overwrites_for(member)
    member_overwrite.view_channel = True
    member_overwrite.send_messages = True
    await channel.set_permissions(member, overwrite=member_overwrite,
                                  reason=f"Typing access granted by {interaction.user}")
    db.execute("INSERT OR IGNORE INTO channel_lock_members (channel_id,member_id) VALUES (?,?)",
               (channel.id, member.id))
    db.commit()
    await interaction.followup.send(
        f"{member.mention} can now type here. Everyone else can still view but cannot send messages.",
        ephemeral=True
    )


@channel_lock.command(name="remove", description="Remove a member's permission to type in this locked channel.")
async def channel_lock_remove(interaction: discord.Interaction, member: discord.Member):
    if not can_manage_channel_lock(interaction):
        return await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
    if not isinstance(interaction.channel, discord.TextChannel):
        return await interaction.response.send_message("Use this in a text channel.", ephemeral=True)
    channel = interaction.channel
    await interaction.response.defer(ephemeral=True)
    overwrite = channel.overwrites_for(member)
    overwrite.send_messages = None
    if overwrite.is_empty():
        await channel.set_permissions(member, overwrite=None, reason=f"Typing access removed by {interaction.user}")
    else:
        await channel.set_permissions(member, overwrite=overwrite, reason=f"Typing access removed by {interaction.user}")
    db.execute("DELETE FROM channel_lock_members WHERE channel_id=? AND member_id=?", (channel.id, member.id))
    db.commit()
    await interaction.followup.send(
        f"Removed the explicit typing permission for {member.mention}. They may still type if another role grants it.",
        ephemeral=True
    )


@channel_lock.command(name="add-role", description="Allow a role to type in this locked channel.")
async def channel_lock_add_role(interaction: discord.Interaction, role: discord.Role):
    if not can_manage_channel_lock(interaction):
        return await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
    if not isinstance(interaction.channel, discord.TextChannel):
        return await interaction.response.send_message("Use this in a text channel.", ephemeral=True)
    channel = interaction.channel
    if not channel.permissions_for(interaction.guild.default_role).view_channel:
        return await interaction.response.send_message("This channel is not visible to @everyone.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    default_overwrite = channel.overwrites_for(interaction.guild.default_role)
    default_overwrite.view_channel = True
    default_overwrite.send_messages = False
    await channel.set_permissions(interaction.guild.default_role, overwrite=default_overwrite,
                                  reason=f"Typing lock configured by {interaction.user}")
    role_overwrite = channel.overwrites_for(role)
    role_overwrite.view_channel = True
    role_overwrite.send_messages = True
    await channel.set_permissions(role, overwrite=role_overwrite,
                                  reason=f"Typing access granted to role by {interaction.user}")
    db.execute("INSERT OR IGNORE INTO channel_lock_roles (channel_id,role_id) VALUES (?,?)",
               (channel.id, role.id))
    db.commit()
    await interaction.followup.send(
        f"Members with {role.mention} can now type here. Everyone else is blocked unless separately allowed by Discord permissions.",
        ephemeral=True
    )


@channel_lock.command(name="remove-role", description="Remove a role's typing access in this locked channel.")
async def channel_lock_remove_role(interaction: discord.Interaction, role: discord.Role):
    if not can_manage_channel_lock(interaction):
        return await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
    if not isinstance(interaction.channel, discord.TextChannel):
        return await interaction.response.send_message("Use this in a text channel.", ephemeral=True)
    channel = interaction.channel
    await interaction.response.defer(ephemeral=True)
    overwrite = channel.overwrites_for(role)
    overwrite.send_messages = False
    if overwrite.is_empty():
        await channel.set_permissions(role, overwrite=None,
                                      reason=f"Typing access removed from role by {interaction.user}")
    else:
        await channel.set_permissions(role, overwrite=overwrite,
                                      reason=f"Typing access removed from role by {interaction.user}")
    db.execute("DELETE FROM channel_lock_roles WHERE channel_id=? AND role_id=?", (channel.id, role.id))
    db.commit()
    await interaction.followup.send(
        f"Removed typing access from {role.mention}. Members explicitly allowed as individuals can still type.",
        ephemeral=True
    )


@channel_lock.command(name="enable", description="Lock this channel so everyone can view but only allowed members or roles can type.")
async def channel_lock_enable(interaction: discord.Interaction):
    if not can_manage_channel_lock(interaction):
        return await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
    if not isinstance(interaction.channel, discord.TextChannel):
        return await interaction.response.send_message("Use this in a text channel.", ephemeral=True)
    channel = interaction.channel
    if not channel.permissions_for(interaction.guild.default_role).view_channel:
        return await interaction.response.send_message("This channel is not visible to @everyone. Make it visible first.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    everyone = channel.overwrites_for(interaction.guild.default_role)
    everyone.view_channel = True
    everyone.send_messages = False
    await channel.set_permissions(interaction.guild.default_role, overwrite=everyone,
                                  reason=f"Channel typing lock enabled by {interaction.user}")
    await interaction.followup.send(
        "Channel lock enabled. Everyone can view, but typing is restricted. Use /channel-lock add or /channel-lock add-role to grant access.",
        ephemeral=True
    )


@channel_lock.command(name="unlock", description="Let everyone type in this channel again.")
async def channel_lock_unlock(interaction: discord.Interaction):
    if not can_manage_channel_lock(interaction):
        return await interaction.response.send_message("You need Manage Channels permission.", ephemeral=True)
    if not isinstance(interaction.channel, discord.TextChannel):
        return await interaction.response.send_message("Use this in a text channel.", ephemeral=True)
    channel = interaction.channel
    await interaction.response.defer(ephemeral=True)
    default_overwrite = channel.overwrites_for(interaction.guild.default_role)
    default_overwrite.send_messages = None
    if default_overwrite.is_empty():
        await channel.set_permissions(interaction.guild.default_role, overwrite=None,
                                      reason=f"Typing lock removed by {interaction.user}")
    else:
        await channel.set_permissions(interaction.guild.default_role, overwrite=default_overwrite,
                                      reason=f"Typing lock removed by {interaction.user}")
    rows = db.execute("SELECT member_id FROM channel_lock_members WHERE channel_id=?", (channel.id,)).fetchall()
    for row in rows:
        member = interaction.guild.get_member(row["member_id"])
        if member:
            overwrite = channel.overwrites_for(member)
            overwrite.send_messages = None
            if overwrite.is_empty():
                await channel.set_permissions(member, overwrite=None, reason="Channel typing lock removed")
            else:
                await channel.set_permissions(member, overwrite=overwrite, reason="Channel typing lock removed")
    role_rows = db.execute("SELECT role_id FROM channel_lock_roles WHERE channel_id=?", (channel.id,)).fetchall()
    for row in role_rows:
        role = interaction.guild.get_role(row["role_id"])
        if role:
            overwrite = channel.overwrites_for(role)
            overwrite.send_messages = None
            if overwrite.is_empty():
                await channel.set_permissions(role, overwrite=None, reason="Channel typing lock removed")
            else:
                await channel.set_permissions(role, overwrite=overwrite, reason="Channel typing lock removed")
    db.execute("DELETE FROM channel_lock_members WHERE channel_id=?", (channel.id,))
    db.execute("DELETE FROM channel_lock_roles WHERE channel_id=?", (channel.id,))
    db.commit()
    await interaction.followup.send("Channel unlocked. Everyone can type again, subject to their normal role permissions.", ephemeral=True)


@channel_lock.command(name="disable", description="Disable the typing lock and restore normal channel permissions.")
async def channel_lock_disable(interaction: discord.Interaction):
    await channel_lock_unlock(interaction)


bot.tree.add_command(channel_lock)


bot.tree.add_command(ticket)


@bot.event
async def on_ready():
    global _license_api_checked
    if not _license_api_checked:
        _license_api_checked = True
        asyncio.create_task(asyncio.to_thread(_check_fantasy_license_api))

    # Remove legacy blanket support-role overwrites from existing tickets.
    # Keep manager access, because managers are the configured ticket administrators.
    for row in db.execute("SELECT channel_id,guild_id FROM tickets").fetchall():
        guild = bot.get_guild(row["guild_id"])
        channel = guild.get_channel(row["channel_id"]) if guild else None
        if not isinstance(channel, discord.TextChannel):
            continue
        manager_ids = set(ticket_role_ids(guild.id, "manager"))
        for role_id in ticket_role_ids(guild.id, "support"):
            if role_id not in manager_ids:
                role = guild.get_role(role_id)
                if role and channel.overwrites_for(role).view_channel is True:
                    try:
                        await channel.set_permissions(role, overwrite=None, reason="Remove blanket support-role ticket access")
                    except discord.HTTPException as exc:
                        print(f"Could not remove legacy support access from ticket {channel.id}: {exc!r}")
    print(f"Fantasy Bot online as {bot.user} ({bot.user.id})", flush=True)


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



# Temporary bans are stored in SQLite so they survive bot restarts.
db.execute("""
CREATE TABLE IF NOT EXISTS temporary_bans (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    expires_at TEXT NOT NULL,
    moderator_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id)
)
""")
db.commit()


@tasks.loop(seconds=30)
async def temp_ban_expiry():
    now = datetime.now(timezone.utc).isoformat()
    rows = db.execute(
        "SELECT guild_id,user_id FROM temporary_bans WHERE expires_at <= ?",
        (now,),
    ).fetchall()
    for row in rows:
        guild = bot.get_guild(row["guild_id"])
        if guild is None:
            continue
        try:
            await guild.unban(discord.Object(id=row["user_id"]), reason="Temporary ban expired")
        except discord.NotFound:
            pass
        except discord.Forbidden:
            print(f"Could not automatically unban {row['user_id']} in {guild.id}: missing Ban Members permission.")
            continue
        except discord.HTTPException as exc:
            print(f"Temporary unban failed for {row['user_id']} in {guild.id}: {exc!r}")
            continue
        db.execute("DELETE FROM temporary_bans WHERE guild_id=? AND user_id=?", (row["guild_id"], row["user_id"]))
        db.commit()


@temp_ban_expiry.before_loop
async def before_temp_ban_expiry():
    await bot.wait_until_ready()


def can_moderate_target(interaction: discord.Interaction, member: discord.Member):
    guild = interaction.guild
    if not guild or not isinstance(interaction.user, discord.Member):
        return False, "This action can only be used inside a server."
    if member.id == interaction.user.id:
        return False, "You cannot moderate yourself."
    if member.id == guild.owner_id:
        return False, "You cannot moderate the server owner."
    if interaction.user.id != guild.owner_id and member.top_role >= interaction.user.top_role:
        return False, "That member has an equal or higher role than you."
    bot_member = guild.me
    if bot_member is None or member.top_role >= bot_member.top_role:
        return False, "My highest role must be above the target member's highest role."
    return True, ""


class ProfileActionModal(discord.ui.Modal):
    def __init__(self, action: str, target_id: int):
        self.action = action
        self.target_id = target_id
        titles = {"timeout": "Timeout member", "tempban": "Temporarily ban member", "ban": "Ban member", "kick": "Kick member"}
        super().__init__(title=titles[action])
        if action in {"timeout", "tempban"}:
            self.duration = discord.ui.TextInput(label="Duration in minutes", placeholder="Example: 60", required=True, max_length=7)
            self.add_item(self.duration)
        self.reason = discord.ui.TextInput(label="Reason", placeholder="Enter a moderation reason", required=False, max_length=500, style=discord.TextStyle.paragraph)
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not guild:
            return await interaction.response.send_message("Use this inside a server.", ephemeral=True)
        if not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("Only server administrators can use this panel.", ephemeral=True)
        target = guild.get_member(self.target_id)
        if target is None:
            try:
                target = await guild.fetch_member(self.target_id)
            except discord.NotFound:
                return await interaction.response.send_message("That member is no longer in the server.", ephemeral=True)
        allowed, error = can_moderate_target(interaction, target)
        if not allowed:
            return await interaction.response.send_message(error, ephemeral=True)

        reason = str(self.reason.value).strip() or f"Action by {interaction.user}"
        bot_member = guild.me
        try:
            if self.action == "timeout":
                if not interaction.user.guild_permissions.moderate_members:
                    return await interaction.response.send_message("You also need Moderate Members permission.", ephemeral=True)
                if not bot_member.guild_permissions.moderate_members:
                    return await interaction.response.send_message("I need Moderate Members permission.", ephemeral=True)
                try:
                    minutes = int(self.duration.value)
                    if not 1 <= minutes <= 40320:
                        raise ValueError
                except ValueError:
                    return await interaction.response.send_message("Duration must be between 1 and 40320 minutes.", ephemeral=True)
                await target.timeout(timedelta(minutes=minutes), reason=reason)
                result = f"Timed out {target.mention} for {minutes} minutes."

            elif self.action == "tempban":
                if not interaction.user.guild_permissions.ban_members:
                    return await interaction.response.send_message("You also need Ban Members permission.", ephemeral=True)
                if not bot_member.guild_permissions.ban_members:
                    return await interaction.response.send_message("I need Ban Members permission.", ephemeral=True)
                try:
                    minutes = int(self.duration.value)
                    if not 1 <= minutes <= 525600:
                        raise ValueError
                except ValueError:
                    return await interaction.response.send_message("Duration must be between 1 and 525600 minutes.", ephemeral=True)
                expires = datetime.now(timezone.utc) + timedelta(minutes=minutes)
                await target.ban(reason=reason)
                db.execute(
                    "INSERT INTO temporary_bans (guild_id,user_id,expires_at,moderator_id,reason) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(guild_id,user_id) DO UPDATE SET expires_at=excluded.expires_at,moderator_id=excluded.moderator_id,reason=excluded.reason",
                    (guild.id, target.id, expires.isoformat(), interaction.user.id, reason),
                )
                db.commit()
                result = f"Temporarily banned {target} for {minutes} minutes. They will be unbanned automatically."

            elif self.action == "ban":
                if not interaction.user.guild_permissions.ban_members:
                    return await interaction.response.send_message("You also need Ban Members permission.", ephemeral=True)
                if not bot_member.guild_permissions.ban_members:
                    return await interaction.response.send_message("I need Ban Members permission.", ephemeral=True)
                await target.ban(reason=reason)
                result = f"Banned {target}."

            else:
                if not interaction.user.guild_permissions.kick_members:
                    return await interaction.response.send_message("You also need Kick Members permission.", ephemeral=True)
                if not bot_member.guild_permissions.kick_members:
                    return await interaction.response.send_message("I need Kick Members permission.", ephemeral=True)
                await target.kick(reason=reason)
                result = f"Kicked {target}."

            await interaction.response.send_message(result, ephemeral=True)
            await log_action(guild, f"{result} Moderator: {interaction.user}. Reason: {reason}")
        except discord.Forbidden:
            await interaction.response.send_message("Discord denied that action. Check my permissions and role position.", ephemeral=True)
        except discord.HTTPException as exc:
            print(f"Profile moderation action failed: {exc!r}")
            await interaction.response.send_message("Discord could not complete that moderation action.", ephemeral=True)


class MemberProfileView(discord.ui.View):
    def __init__(self, target_id: int):
        super().__init__(timeout=300)
        self.target_id = target_id

    async def interaction_check(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Only server administrators can use this panel.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Mute voice", style=discord.ButtonStyle.secondary, emoji="🔇")
    async def voice_mute(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        member = guild.get_member(self.target_id) if guild else None
        if member is None:
            return await interaction.response.send_message("That member is no longer in the server.", ephemeral=True)
        allowed, error = can_moderate_target(interaction, member)
        if not allowed:
            return await interaction.response.send_message(error, ephemeral=True)
        if not interaction.user.guild_permissions.mute_members:
            return await interaction.response.send_message("You need Mute Members permission.", ephemeral=True)
        if not guild.me.guild_permissions.mute_members:
            return await interaction.response.send_message("I need Mute Members permission.", ephemeral=True)
        if not member.voice or not member.voice.channel:
            return await interaction.response.send_message("That member is not currently in a voice channel.", ephemeral=True)
        try:
            new_state = not member.voice.mute
            await member.edit(mute=new_state, reason=f"Voice mute toggled by {interaction.user}")
            await interaction.response.send_message(f"{member.mention} has been {'muted' if new_state else 'unmuted'} in voice.", ephemeral=True)
            await log_action(guild, f"{member} voice mute toggled by {interaction.user}.")
        except discord.Forbidden:
            await interaction.response.send_message("I cannot change that member's voice mute.", ephemeral=True)

    @discord.ui.button(label="Timeout", style=discord.ButtonStyle.primary, emoji="⏱️")
    async def timeout_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ProfileActionModal("timeout", self.target_id))

    @discord.ui.button(label="Temp ban", style=discord.ButtonStyle.danger, emoji="🕒")
    async def tempban_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ProfileActionModal("tempban", self.target_id))

    @discord.ui.button(label="Ban", style=discord.ButtonStyle.danger, emoji="🔨")
    async def ban_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ProfileActionModal("ban", self.target_id))

    @discord.ui.button(label="Kick", style=discord.ButtonStyle.secondary, emoji="👢")
    async def kick_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ProfileActionModal("kick", self.target_id))


@bot.tree.command(name="view", description="View a member's profile and moderation controls.")
@app_commands.checks.has_permissions(administrator=True)
async def view_member(interaction: discord.Interaction, member: discord.Member):
    if not interaction.guild:
        return await interaction.response.send_message("Use this command inside a server.", ephemeral=True)
    warnings_count = db.execute(
        "SELECT COUNT(*) AS total FROM warnings WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id),
    ).fetchone()["total"]
    roles = [role.mention for role in reversed(member.roles) if role != interaction.guild.default_role]
    roles_text = ", ".join(roles[:12]) if roles else "No roles"
    if len(roles) > 12:
        roles_text += f" and {len(roles) - 12} more"
    account_age = discord.utils.format_dt(member.created_at, style="R")
    joined = discord.utils.format_dt(member.joined_at, style="F") if member.joined_at else "Unknown"
    embed = discord.Embed(
        title=f"Member profile: {member}",
        description=f"**User ID:** {member.id}\n**Account created:** {discord.utils.format_dt(member.created_at, style='F')} ({account_age})\n**Joined server:** {joined}\n**Top role:** {member.top_role.mention}\n**Warnings:** {warnings_count}",
        color=discord.Color.blurple(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name=f"Roles ({len(roles)})", value=roles_text[:1024], inline=False)
    if member.premium_since:
        embed.add_field(name="Server boost", value=discord.utils.format_dt(member.premium_since, style="R"))
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text=f"{interaction.guild.name} • Admin moderation panel")
    await interaction.response.send_message(embed=embed, view=MemberProfileView(member.id), ephemeral=True)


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




# Fantasy Client moderation API helpers.
def _fantasy_api_request(method: str = "GET", payload: dict | None = None):
    if not re.fullmatch(r"[a-f0-9]{64}", DISCORD_BOT_API_KEY):
        raise LicenseAPIError("The Fantasy API key is missing or malformed.", 401)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        FANTASY_COSMETIC_API_URL, data=data,
        headers={"Authorization": f"Bearer {DISCORD_BOT_API_KEY}", "Content-Type": "application/json",
                 "User-Agent": "FantasyDiscordBot/1.0", "Accept": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            details = json.loads(exc.read().decode("utf-8", errors="replace"))
            message = details.get("error", f"Fantasy API returned HTTP {exc.code}.") if isinstance(details, dict) else f"Fantasy API returned HTTP {exc.code}."
        except Exception:
            message = f"Fantasy API returned HTTP {exc.code}."
        raise LicenseAPIError(str(message), exc.code) from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise LicenseAPIError(f"Could not contact the Fantasy API: {type(exc).__name__}.", 503) from exc
    if not isinstance(result, dict):
        raise LicenseAPIError("Fantasy API returned an invalid response.", 502)
    return result


async def fantasy_api_request(method: str = "GET", payload: dict | None = None):
    return await asyncio.to_thread(_fantasy_api_request, method, payload)


async def fantasy_resolve_owner(player: str) -> dict:
    compact = player.replace("-", "")
    if re.fullmatch(r"[a-fA-F0-9]{32}", compact):
        owner = f"{compact[:8]}-{compact[8:12]}-{compact[12:16]}-{compact[16:20]}-{compact[20:]}"
        return {"owner": owner, "name": player}
    result = await fantasy_api_request("POST", {"type": "resolve", "player": player})
    resolved = result.get("player")
    if not isinstance(resolved, dict) or not isinstance(resolved.get("owner"), str):
        raise LicenseAPIError("The Fantasy API did not return a valid player UUID.", 502)
    return resolved


fantasy = app_commands.Group(name="fantasy", description="Manage Fantasy Client licenses and moderation.")
fantasy_license = app_commands.Group(name="license", description="Issue, revoke and inspect Fantasy licenses.")
fantasy_admin = app_commands.Group(name="admin", description="Manage Fantasy administrator access.")


@fantasy.command(name="status", description="Show live Fantasy Client moderation status.")
@app_commands.checks.has_permissions(manage_guild=True)
async def fantasy_status(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        data = await fantasy_api_request()
        embed = discord.Embed(title="Fantasy Client status", color=discord.Color.blurple())
        embed.add_field(name="Integrity lock", value="Enabled" if data.get("enabled") else "Disabled")
        embed.add_field(name="License requirement", value="Enabled" if data.get("licensesRequired") else "Disabled")
        embed.add_field(name="Blacklist entries", value=str(len(data.get("entries", []))))
        embed.add_field(name="Active licenses", value=str(len(data.get("licenses", []))))
        embed.add_field(name="Admin accounts", value=str(len(data.get("admins", []))))
        embed.add_field(name="Full API access", value="Confirmed" if data.get("fullAccess") else "Unavailable")
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"Fantasy API error: {exc}", ephemeral=True)


@fantasy.command(name="blacklist", description="Show recent Fantasy blacklist entries.")
@app_commands.checks.has_permissions(manage_guild=True)
async def fantasy_blacklist(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        entries = (await fantasy_api_request()).get("entries", [])
        if not entries:
            return await interaction.followup.send("The Fantasy blacklist is empty.", ephemeral=True)
        lines = [f"**{e.get('name') or 'Unknown'}** | {e.get('owner', 'unknown')}" +
                 (f" | {e.get('reason')}" if e.get("reason") else "") for e in entries[:20]]
        embed = discord.Embed(title=f"Fantasy blacklist ({len(entries)} total)", description="\n".join(lines)[:4000], color=discord.Color.red())
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"Fantasy API error: {exc}", ephemeral=True)


@fantasy.command(name="block", description="Block a Minecraft account from Fantasy Client.")
@app_commands.checks.has_permissions(manage_guild=True)
async def fantasy_block(interaction: discord.Interaction, player: str, reason: str = "Blocked by Discord staff"):
    await interaction.response.defer(ephemeral=True)
    try:
        await fantasy_api_request("POST", {"type": "block", "player": player, "reason": reason})
        await interaction.followup.send(f"Blocked {player} from Fantasy Client.", ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"Could not block player: {exc}", ephemeral=True)


@fantasy.command(name="unblock", description="Remove a Minecraft account from the Fantasy blacklist.")
@app_commands.checks.has_permissions(manage_guild=True)
async def fantasy_unblock(interaction: discord.Interaction, player: str):
    await interaction.response.defer(ephemeral=True)
    try:
        resolved = await fantasy_resolve_owner(player)
        await fantasy_api_request("POST", {"type": "unblock", "owner": resolved["owner"]})
        await interaction.followup.send(f"Unblocked {resolved.get('name') or player}.", ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"Could not unblock player: {exc}", ephemeral=True)


@fantasy.command(name="resolve", description="Look up a Minecraft username or UUID.")
@app_commands.checks.has_permissions(manage_guild=True)
async def fantasy_resolve(interaction: discord.Interaction, player: str):
    await interaction.response.defer(ephemeral=True)
    try:
        resolved = await fantasy_resolve_owner(player)
        await interaction.followup.send(f"{resolved.get('name') or player}\nUUID: {resolved['owner']}", ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"Player lookup failed: {exc}", ephemeral=True)


@fantasy_license.command(name="issue", description="Issue a Fantasy Client license key.")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.choices(duration=[app_commands.Choice(name="1 month", value="month"), app_commands.Choice(name="Lifetime", value="permanent")])
async def fantasy_license_issue(interaction: discord.Interaction, player: str, duration: app_commands.Choice[str]):
    await interaction.response.defer(ephemeral=True)
    try:
        data = await fantasy_api_request("POST", {"type": "license_issue", "player": player, "duration": duration.value})
        issued = data.get("issued") or {}
        token = issued.get("token")
        if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{64}", token):
            raise LicenseAPIError("The API did not return a valid license key.", 502)
        await interaction.followup.send(f"License created for {issued.get('name', player)} ({issued.get('kind', 'License')}).\nKey: {token}", ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"License issue failed: {exc}", ephemeral=True)


@fantasy_license.command(name="revoke", description="Revoke a license by Minecraft username or UUID.")
@app_commands.checks.has_permissions(manage_guild=True)
async def fantasy_license_revoke(interaction: discord.Interaction, player: str):
    await interaction.response.defer(ephemeral=True)
    try:
        resolved = await fantasy_resolve_owner(player)
        await fantasy_api_request("POST", {"type": "license_revoke", "owner": resolved["owner"]})
        await interaction.followup.send(f"Revoked the Fantasy license for {resolved.get('name') or player}.", ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"License revoke failed: {exc}", ephemeral=True)


@fantasy_license.command(name="list", description="List issued Fantasy Client licenses.")
@app_commands.checks.has_permissions(manage_guild=True)
async def fantasy_license_list(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        licenses = (await fantasy_api_request()).get("licenses", [])
        if not licenses:
            return await interaction.followup.send("No Fantasy licenses found.", ephemeral=True)
        lines = []
        for item in licenses[:25]:
            expires = item.get("expires")
            expiry = "Lifetime" if not expires else f"<t:{int(expires) // 1000}:R>"
            lines.append(f"{item.get('name') or 'Unknown'} | {item.get('owner')} | {expiry}")
        embed = discord.Embed(title=f"Fantasy licenses ({len(licenses)})", description="\n".join(lines)[:4000], color=discord.Color.green())
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"Could not load licenses: {exc}", ephemeral=True)


@fantasy_license.command(name="requirement", description="Enable or disable the license requirement.")
@app_commands.checks.has_permissions(manage_guild=True)
async def fantasy_license_requirement(interaction: discord.Interaction, enabled: bool):
    await interaction.response.defer(ephemeral=True)
    try:
        await fantasy_api_request("POST", {"type": "license_policy", "enabled": enabled})
        await interaction.followup.send(f"Fantasy license requirement {'enabled' if enabled else 'disabled'}.", ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"Could not update license policy: {exc}", ephemeral=True)


@fantasy_admin.command(name="grant", description="Grant Fantasy Client administrator access.")
@app_commands.checks.has_permissions(manage_guild=True)
async def fantasy_admin_grant(interaction: discord.Interaction, player: str):
    await interaction.response.defer(ephemeral=True)
    try:
        data = await fantasy_api_request("POST", {"type": "admin_grant", "player": player})
        issued = data.get("issued") or {}
        token = issued.get("token")
        if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{64}", token):
            raise LicenseAPIError("The API did not return a valid administrator key.", 502)
        await interaction.followup.send(f"Admin access granted to {issued.get('name', player)}. Sign-in key: {token}", ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"Admin grant failed: {exc}", ephemeral=True)


@fantasy_admin.command(name="revoke", description="Revoke Fantasy Client administrator access.")
@app_commands.checks.has_permissions(manage_guild=True)
async def fantasy_admin_revoke(interaction: discord.Interaction, player: str):
    await interaction.response.defer(ephemeral=True)
    try:
        resolved = await fantasy_resolve_owner(player)
        await fantasy_api_request("POST", {"type": "admin_revoke", "owner": resolved["owner"]})
        await interaction.followup.send(f"Revoked Fantasy administrator access for {resolved.get('name') or player}.", ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"Admin revoke failed: {exc}", ephemeral=True)


@fantasy_admin.command(name="list", description="List Fantasy Client administrators.")
@app_commands.checks.has_permissions(manage_guild=True)
async def fantasy_admin_list(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        admins = (await fantasy_api_request()).get("admins", [])
        if not admins:
            return await interaction.followup.send("No Fantasy administrators found.", ephemeral=True)
        lines = [f"{item.get('name') or 'Unknown'} | {item.get('owner')}" for item in admins[:25]]
        embed = discord.Embed(title=f"Fantasy administrators ({len(admins)})", description="\n".join(lines)[:4000], color=discord.Color.blurple())
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"Could not load administrators: {exc}", ephemeral=True)


@fantasy.command(name="integrity", description="Enable or disable the Fantasy integrity lock.")
@app_commands.checks.has_permissions(manage_guild=True)
async def fantasy_integrity(interaction: discord.Interaction, enabled: bool):
    await interaction.response.defer(ephemeral=True)
    try:
        await fantasy_api_request("POST", {"type": "integrity_lock", "enabled": enabled})
        await interaction.followup.send(f"Fantasy integrity lock {'enabled' if enabled else 'disabled'}.", ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"Could not update integrity lock: {exc}", ephemeral=True)


@fantasy.command(name="label", description="Change a blacklisted account's displayed name.")
@app_commands.checks.has_permissions(manage_guild=True)
async def fantasy_label(interaction: discord.Interaction, player: str, name: str):
    await interaction.response.defer(ephemeral=True)
    try:
        resolved = await fantasy_resolve_owner(player)
        await fantasy_api_request("POST", {"type": "label", "owner": resolved["owner"], "name": name})
        await interaction.followup.send(f"Updated blacklist label for {resolved['owner']} to {name}.", ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"Could not update label: {exc}", ephemeral=True)


@fantasy.command(name="activity", description="Show recent Fantasy moderation activity.")
@app_commands.checks.has_permissions(manage_guild=True)
async def fantasy_activity(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        activity = (await fantasy_api_request()).get("activity", [])
        if not activity:
            return await interaction.followup.send("No recent Fantasy moderation activity.", ephemeral=True)
        lines = [f"<t:{int(item.get('created', 0)) // 1000}:R> | {item.get('actor', 'unknown')} | {item.get('action', 'unknown')}" for item in activity[:20]]
        embed = discord.Embed(title="Recent Fantasy activity", description="\n".join(lines)[:4000], color=discord.Color.blurple())
        await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as exc:
        await interaction.followup.send(f"Could not load activity: {exc}", ephemeral=True)


fantasy.add_command(fantasy_license)
fantasy.add_command(fantasy_admin)
bot.tree.add_command(fantasy)


@bot.tree.command(name="automod", description="Enable or disable AutoMod and invite blocking.")
@app_commands.checks.has_permissions(manage_guild=True)
async def automod(interaction: discord.Interaction, enabled: bool, block_invites: bool = True):
    db.execute(
        "INSERT INTO guild_settings (guild_id, automod_enabled, block_invites) VALUES (?, ?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET automod_enabled = excluded.automod_enabled, block_invites = excluded.block_invites",
        (interaction.guild.id, int(enabled), int(block_invites)),
    )
    db.commit()
    _settings_cache.pop(interaction.guild.id, None)
    await interaction.response.send_message(
        f"AutoMod {'enabled' if enabled else 'disabled'}; invite blocking {'on' if block_invites else 'off'}.",
        ephemeral=True,
    )


@bot.tree.command(name="automodword", description="Add a blocked word or phrase.")
@app_commands.checks.has_permissions(manage_guild=True)
async def automod_word(interaction: discord.Interaction, word: str):
    cfg = get_settings(interaction.guild.id)
    clean_word = word.strip().casefold()
    if not clean_word:
        return await interaction.response.send_message("Enter a word or phrase to block.", ephemeral=True)
    words = [item.strip().casefold() for item in (cfg["blocked_words"] or "").splitlines() if item.strip()]
    if clean_word not in words:
        words.append(clean_word)
    db.execute("UPDATE guild_settings SET blocked_words = ? WHERE guild_id = ?", ("\n".join(words), interaction.guild.id))
    db.commit()
    _settings_cache.pop(interaction.guild.id, None)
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
    _settings_cache.pop(interaction.guild.id, None)
    await interaction.response.send_message(f"Logs will be sent to {channel.mention}.", ephemeral=True)


@bot.event
async def on_message(message: discord.Message):
    # Ignore bot/webhook traffic before doing any database work.
    if message.author.bot or message.webhook_id is not None or not message.guild:
        return

    cfg = get_settings(message.guild.id)
    if cfg["automod_enabled"] and isinstance(message.author, discord.Member):
        # Moderators and administrators are exempt from automatic message filtering.
        perms = message.author.guild_permissions
        if not (perms.manage_messages or perms.manage_guild or perms.administrator):
            content = (message.content or "").casefold()
            reason = None

            # Normalize common invite obfuscation before checking. This catches
            # links with spaces or dashes inserted into the domain/path.
            normalized_content = re.sub(r"[\s-]+", "", content)

            # Match discord.gg/code and discord.com/invite/code, including
            # links written without a protocol or www prefix.
            invite_pattern = r"(?:https?://)?(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/[a-z0-9]+"
            if cfg["block_invites"] and re.search(invite_pattern, normalized_content, flags=re.IGNORECASE):
                reason = "Discord invite links are not allowed."

            # Phrases are stored one per line. splitlines() correctly reads them back.
            blocked_words = [
                item.strip().casefold()
                for item in (cfg["blocked_words"] or "").splitlines()
                if item.strip()
            ]
            if not reason and any(phrase in content for phrase in blocked_words):
                reason = "Your message contains a blocked word or phrase."

            if reason:
                try:
                    await message.delete()
                    await message.channel.send(
                        f"{message.author.mention} {reason}",
                        delete_after=5,
                        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
                    )
                    await log_action(
                        message.guild,
                        f"AutoMod removed a message from {message.author} in {message.channel.mention}. Reason: {reason}",
                    )
                except discord.Forbidden:
                    print(
                        f"AutoMod could not remove a message in #{message.channel}: "
                        "the bot is missing Manage Messages or channel access."
                    )
                except discord.HTTPException as exc:
                    print(f"AutoMod Discord API error: {exc!r}")
                return

    # Avoid a database lookup for every ordinary message when no automation exists.
    if message.content and db.execute(
        "SELECT 1 FROM custom_automations WHERE guild_id=? LIMIT 1", (message.guild.id,)
    ).fetchone():
        row = db.execute(
            "SELECT action,value FROM custom_automations WHERE guild_id=? AND lower(trigger_text)=lower(?)",
            (message.guild.id, message.content.strip())
        ).fetchone()
    else:
        row = None
    if row:
        try:
            await run_exact_automation(message, row["action"], row["value"])
        except Exception as exc:
            print(f"Exact phrase automation failed: {exc!r}")

    if message.content.startswith("!") and len(message.content) <= 2000:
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
    print('Starting Discord gateway connection...', flush=True)
    bot.run(TOKEN, log_handler=None)
except BaseException:
    logging.exception('FATAL: Fantasy Bot stopped because of an uncaught startup/runtime exception')
    raise
finally:
    print('Fantasy Bot process is shutting down; closing database.', flush=True)
    db.close()
