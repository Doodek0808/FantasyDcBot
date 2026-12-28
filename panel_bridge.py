import asyncio
import os
from datetime import datetime, timezone, timedelta

import aiohttp
import discord

PANEL_URL = os.getenv("PANEL_URL", "https://fantasydcbot.doodekabc.workers.dev").rstrip("/")
PANEL_API_SECRET = os.getenv("PANEL_API_SECRET", "")


class PanelBridge:
    def __init__(self, bot, database, settings_getter):
        self.bot = bot
        self.db = database
        self.get_settings = settings_getter
        self.session = None
        self.started = False
        self.tasks = []

    async def start(self):
        if self.started:
            return
        self.started = True

        if not PANEL_API_SECRET:
            print("PANEL BRIDGE ERROR: PANEL_API_SECRET is missing. Add it to Wispbyte variables.")
            return

        self.session = aiohttp.ClientSession(
            headers={"Authorization": "Bearer " + PANEL_API_SECRET},
            timeout=aiohttp.ClientTimeout(total=30),
        )
        self.tasks = [
            asyncio.create_task(self.heartbeat_loop(), name="panel-heartbeat"),
            asyncio.create_task(self.actions_loop(), name="panel-actions"),
        ]
        print("PANEL BRIDGE: started; waiting for Discord connection.")

    async def call(self, path, method="GET", payload=None):
        if self.session is None or self.session.closed:
            raise RuntimeError("Panel HTTP session is not available")
        async with self.session.request(
            method, PANEL_URL + path, json=payload
        ) as response:
            raw = await response.text()
            try:
                data = await response.json(content_type=None)
            except Exception:
                data = {"error": raw[:300] or "Panel returned an empty response"}
            if response.status >= 400:
                raise RuntimeError(
                    f"Panel API {path} returned HTTP {response.status}: "
                    f"{data.get('error', raw[:200])}"
                )
            return data

    async def heartbeat_loop(self):
        await self.bot.wait_until_ready()
        print(
            f"PANEL BRIDGE: Discord connected; "
            f"{len(self.bot.guilds)} server(s) detected."
        )

        while not self.bot.is_closed():
            try:
                config = (await self.call("/api/bot/config")).get("config", {})
                if not self.bot.guilds:
                    await self.call("/api/bot/heartbeat", "POST", {
                        "online": True,
                        "guild": None,
                        "guild_count": 0,
                        "members": [],
                        "latency_ms": round(self.bot.latency * 1000),
                    })

                for guild in list(self.bot.guilds):
                    # Use the member cache immediately. A failed or slow chunk must
                    # never prevent the panel from receiving its online heartbeat.
                    members = [{
                        "id": str(member.id),
                        "name": str(member),
                        "display_name": member.display_name,
                        "joined_at": member.joined_at.isoformat() if member.joined_at else None,
                        "roles": [
                            role.name for role in member.roles
                            if role.name != "@everyone"
                        ],
                        "bot": member.bot,
                    } for member in list(guild.members)[:2000]]

                    cfg = self.get_settings(guild.id)
                    auto = config.get("automod")
                    if auto is not None:
                        self.db.execute(
                            "UPDATE guild_settings SET automod_enabled=?, "
                            "block_invites=?, blocked_words=? WHERE guild_id=?",
                            (
                                int(auto.get("enabled", True)),
                                int(auto.get("block_invites", True)),
                                "\n".join(auto.get("blocked_words", [])),
                                guild.id,
                            ),
                        )

                    for command in config.get("commands", []):
                        self.db.execute(
                            "INSERT INTO custom_commands "
                            "(guild_id,name,response,created_by) VALUES (?,?,?,0) "
                            "ON CONFLICT(guild_id,name) DO UPDATE SET "
                            "response=excluded.response",
                            (guild.id, command["name"], command["response"]),
                        )
                    self.db.commit()

                    warnings = self.db.execute(
                        "SELECT COUNT(*) FROM warnings WHERE guild_id=?",
                        (guild.id,),
                    ).fetchone()[0]
                    rows = self.db.execute(
                        "SELECT name,response FROM custom_commands "
                        "WHERE guild_id=? ORDER BY name",
                        (guild.id,),
                    ).fetchall()

                    await self.call("/api/bot/heartbeat", "POST", {
                        "guild": {
                            "id": str(guild.id),
                            "name": guild.name,
                            "member_count": guild.member_count,
                        },
                        "guild_count": len(self.bot.guilds),
                        "members": members,
                        "online": True,
                        "latency_ms": round(self.bot.latency * 1000),
                        "warning_count": warnings,
                        "automod": {
                            "enabled": bool(cfg["automod_enabled"]),
                            "block_invites": bool(cfg["block_invites"]),
                            "blocked_words": [
                                word for word in cfg["blocked_words"].split("\n")
                                if word
                            ],
                        },
                        "commands": [
                            {"name": row["name"], "response": row["response"]}
                            for row in rows
                        ],
                    })

                print(
                    f"PANEL BRIDGE: heartbeat sent successfully "
                    f"({len(self.bot.guilds)} server(s))."
                )
                await asyncio.sleep(15)

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print("PANEL BRIDGE HEARTBEAT ERROR:", repr(exc))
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
                    await self.call(
                        "/api/bot/ack",
                        "POST",
                        {
                            "id": action["id"],
                            "status": status,
                            "message": message,
                        },
                    )
                await asyncio.sleep(4)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print("PANEL BRIDGE ACTION ERROR:", repr(exc))
                await asyncio.sleep(8)

    async def execute(self, action):
        configured_guild_id = os.getenv("GUILD_ID")
        guild = (
            self.bot.get_guild(int(configured_guild_id))
            if configured_guild_id
            else (self.bot.guilds[0] if self.bot.guilds else None)
        )
        if guild is None:
            raise RuntimeError("Bot is not connected to a server")

        try:
            member = (
                guild.get_member(int(action["user_id"]))
                or await guild.fetch_member(int(action["user_id"]))
            )
        except discord.NotFound:
            raise RuntimeError("Member not found")

        reason = "Dashboard: " + str(action.get("reason", "No reason"))
        kind = action["action"]

        if kind == "warn":
            self.db.execute(
                "INSERT INTO warnings "
                "(guild_id,user_id,moderator_id,reason,created_at) "
                "VALUES (?,?,?,?,?)",
                (
                    guild.id,
                    member.id,
                    0,
                    action.get("reason", "No reason"),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            self.db.commit()
        elif kind == "timeout":
            minutes = max(1, min(40320, int(action.get("minutes", 10))))
            await member.timeout(timedelta(minutes=minutes), reason=reason)
        elif kind == "kick":
            await member.kick(reason=reason)
        elif kind == "ban":
            await member.ban(reason=reason)
        else:
            raise RuntimeError("Unsupported action: " + str(kind))

    async def close(self):
        for task in self.tasks:
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.session and not self.session.closed:
            await self.session.close()
