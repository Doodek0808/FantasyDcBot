import asyncio
import os
from datetime import datetime, timezone, timedelta
import aiohttp
import discord

PANEL_URL = os.getenv("PANEL_URL", "https://fantasydcbot.doodekabc.workers.dev").rstrip("/")
PANEL_API_SECRET = os.getenv("PANEL_API_SECRET", "")

class PanelBridge:
    def __init__(self, bot, database, settings_getter):
        self.bot, self.db, self.get_settings = bot, database, settings_getter
        self.session = None
        self.started = False

    async def start(self):
        if self.started:
            return
        self.started = True
        if not PANEL_API_SECRET:
            print("Panel bridge disabled: set PANEL_API_SECRET in Wispbyte variables.")
            return
        self.session = aiohttp.ClientSession(
            headers={"Authorization": "Bearer " + PANEL_API_SECRET},
            timeout=aiohttp.ClientTimeout(total=20),
        )
        self.bot.loop.create_task(self.heartbeat_loop())
        self.bot.loop.create_task(self.actions_loop())
        print("Fantasy moderation panel bridge started.")

    async def call(self, path, method="GET", payload=None):
        async with self.session.request(method, PANEL_URL + path, json=payload) as r:
            data = await r.json(content_type=None)
            if r.status >= 400:
                raise RuntimeError(data.get("error", "Panel HTTP " + str(r.status)))
            return data

    async def heartbeat_loop(self):
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            try:
                config = (await self.call("/api/bot/config")).get("config", {})
                for guild in self.bot.guilds:
                    try:
                        await guild.chunk(cache=True)
                    except (discord.HTTPException, discord.Forbidden):
                        pass
                    members = [{
                        "id": str(m.id), "name": str(m), "display_name": m.display_name,
                        "joined_at": m.joined_at.isoformat() if m.joined_at else None,
                        "roles": [r.name for r in m.roles if r.name != "@everyone"], "bot": m.bot
                    } for m in guild.members[:2000]]
                    cfg = self.get_settings(guild.id)
                    auto = config.get("automod")
                    if auto is not None:
                        self.db.execute(
                            "UPDATE guild_settings SET automod_enabled=?, block_invites=?, blocked_words=? WHERE guild_id=?",
                            (int(auto.get("enabled", True)), int(auto.get("block_invites", True)),
                             "\n".join(auto.get("blocked_words", [])), guild.id))
                    for c in config.get("commands", []):
                        self.db.execute(
                            "INSERT INTO custom_commands (guild_id,name,response,created_by) VALUES (?,?,?,0) "
                            "ON CONFLICT(guild_id,name) DO UPDATE SET response=excluded.response",
                            (guild.id, c["name"], c["response"]))
                    self.db.commit()
                    warnings = self.db.execute("SELECT COUNT(*) FROM warnings WHERE guild_id=?", (guild.id,)).fetchone()[0]
                    rows = self.db.execute("SELECT name,response FROM custom_commands WHERE guild_id=? ORDER BY name", (guild.id,)).fetchall()
                    await self.call("/api/bot/heartbeat", "POST", {
                        "guild":{"id":str(guild.id),"name":guild.name,"member_count":guild.member_count},
                        "members":members,"online":True,"latency_ms":round(self.bot.latency*1000),
                        "warning_count":warnings,
                        "automod":{"enabled":bool(cfg["automod_enabled"]),"block_invites":bool(cfg["block_invites"]),
                                   "blocked_words":[x for x in cfg["blocked_words"].split("\n") if x]},
                        "commands":[{"name":r["name"],"response":r["response"]} for r in rows]
                    })
                await asyncio.sleep(15)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print("Panel heartbeat error:", repr(exc))
                await asyncio.sleep(10)

    async def actions_loop(self):
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            try:
                actions = (await self.call("/api/bot/actions")).get("actions", [])
                for action in actions:
                    status, message = "success", "Completed"
                    try:
                        await self.execute(action)
                    except Exception as exc:
                        status, message = "error", str(exc)[:350]
                    await self.call("/api/bot/ack", "POST", {"id":action["id"],"status":status,"message":message})
                await asyncio.sleep(4)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print("Panel action error:", repr(exc))
                await asyncio.sleep(8)

    async def execute(self, action):
        guild = self.bot.get_guild(int(os.getenv("GUILD_ID", "0"))) if os.getenv("GUILD_ID") else (self.bot.guilds[0] if self.bot.guilds else None)
        if guild is None:
            raise RuntimeError("Bot is not connected to a server")
        try:
            member = guild.get_member(int(action["user_id"])) or await guild.fetch_member(int(action["user_id"]))
        except discord.NotFound:
            raise RuntimeError("Member not found")
        reason = "Dashboard: " + str(action.get("reason", "No reason"))
        kind = action["action"]
        if kind == "warn":
            self.db.execute(
                "INSERT INTO warnings (guild_id,user_id,moderator_id,reason,created_at) VALUES (?,?,?,?,?)",
                (guild.id,member.id,0,action["reason"],datetime.now(timezone.utc).isoformat()))
            self.db.commit()
        elif kind == "timeout":
            minutes = max(1,min(40320,int(action.get("minutes",10))))
            await member.timeout(timedelta(minutes=minutes),reason=reason)
        elif kind == "kick":
            await member.kick(reason=reason)
        elif kind == "ban":
            await member.ban(reason=reason)
        else:
            raise RuntimeError("Unsupported action")
