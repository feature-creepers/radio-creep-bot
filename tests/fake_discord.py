"""Un faux Discord sur ce PC : juste ce qu'il faut de l'API et de la passerelle pour que le vrai
discord.py se connecte, se ferme et revienne. Rien ne sort de 127.0.0.1.

Il note les connexions ouvertes et tous les messages envoyés : c'est ce que les tests regardent."""
from __future__ import annotations

import asyncio
import json
from unittest import mock

import discord
import yarl
from aiohttp import WSMsgType, web

GUILD, TEXT, VOICE, OWNER, BOT = 100, 101, 102, 1, 900


def user(uid: int, name: str, bot: bool = False) -> dict:
    return {"id": str(uid), "username": name, "discriminator": "0", "avatar": None, "global_name": None, "bot": bot}


def member(uid: int, name: str, bot: bool = False) -> dict:
    return {"user": user(uid, name, bot), "roles": [], "joined_at": "2026-01-01T00:00:00+00:00", "deaf": False, "mute": False, "flags": 0}


def answer(data) -> web.Response:
    # discord.py ne lit le JSON que si le type est exactement celui-là, sans « charset »
    return web.Response(body=json.dumps(data).encode(), headers={"Content-Type": "application/json"})


class FakeDiscord:
    def __init__(self) -> None:
        self.down = False  # Discord injoignable
        self.logins = 0
        self.open = 0  # connexions ouvertes en ce moment
        self.most = 0
        self.sent: list[tuple[str, str]] = []  # (méthode, chemin) des messages et réglages envoyés
        self.sockets: set[web.WebSocketResponse] = set()
        self.messages = 0

    async def __aenter__(self) -> FakeDiscord:
        app = web.Application()
        app.router.add_get("/gateway/", self._gateway)
        app.router.add_route("*", "/api/{path:.*}", self._api)
        self.runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.5)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        base = f"127.0.0.1:{self.runner.addresses[0][1]}"
        self.patches = [
            mock.patch.object(discord.http.Route, "BASE", f"http://{base}/api"),
            mock.patch.object(discord.gateway.DiscordWebSocket, "DEFAULT_GATEWAY", yarl.URL(f"ws://{base}/gateway/")),
        ]
        for p in self.patches:
            p.start()
        return self

    async def __aexit__(self, *exc) -> None:
        for p in self.patches:
            p.stop()
        await self.runner.cleanup()

    def posts(self) -> int:
        """Messages envoyés sur Discord, tous salons confondus."""
        return sum(m == "POST" and p.endswith("/messages") for m, p in self.sent)

    async def _api(self, request: web.Request) -> web.Response:
        path = request.match_info["path"]
        if self.down:
            request.transport.close()  # coupure nette, comme un réseau tombé
            return web.Response()
        if path == "users/@me":
            self.logins += 1
            return answer(user(BOT, "radio", True))
        if path == "oauth2/applications/@me":
            return answer({
                "id": "900", "name": "radio", "description": "", "icon": None, "rpc_origins": [], "summary": "",
                "bot_public": True, "bot_require_code_grant": False, "verify_key": "", "flags": 1 << 14, "owner": user(OWNER, "victor"),
            })
        self.sent.append((request.method, path))
        if path.endswith("/commands"):
            return answer([])
        if "/messages" in path and request.method != "PUT":
            self.messages += request.method == "POST"
            mid = path.rpartition("/")[2] if request.method != "POST" else str(5000 + self.messages)
            return answer({
                "id": mid, "channel_id": path.split("/")[1], "author": user(BOT, "radio", True), "content": "", "embeds": [],
                "timestamp": "2026-01-01T00:00:00+00:00", "edited_timestamp": None, "tts": False, "mention_everyone": False,
                "mentions": [], "mention_roles": [], "attachments": [], "pinned": True, "type": 0, "components": [],
            })
        if path == "users/@me/channels":
            return answer({"id": "777", "type": 1, "recipients": [user(OWNER, "victor")], "last_message_id": None})
        if path == f"users/{OWNER}":
            return answer(user(OWNER, "victor"))
        return web.Response(status=204)

    async def _gateway(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sockets.add(ws)
        self.open += 1
        self.most = max(self.most, self.open)
        seq = 0

        async def say(op: int, data=None, event: str | None = None) -> None:
            nonlocal seq
            seq += event is not None
            await ws.send_str(json.dumps({"op": op, "d": data, "s": seq or None, "t": event}))

        try:
            await say(10, {"heartbeat_interval": 40000})
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                got = json.loads(msg.data)
                if got["op"] == 1:
                    await say(11)
                elif got["op"] == 2:
                    await say(0, {
                        "v": 10, "user": user(BOT, "radio", True), "guilds": [{"id": str(GUILD), "unavailable": True}],
                        "session_id": "s", "resume_gateway_url": str(discord.gateway.DiscordWebSocket.DEFAULT_GATEWAY),
                        "application": {"id": "900", "flags": 1 << 14},
                    }, "READY")
                    everyone = {
                        "id": str(GUILD), "name": "@everyone", "permissions": str(discord.Permissions.all().value), "position": 0,
                        "color": 0, "colors": {"primary_color": 0, "secondary_color": None, "tertiary_color": None},
                        "hoist": False, "managed": False, "mentionable": False, "flags": 0,
                    }
                    channel = {"position": 0, "permission_overwrites": [], "nsfw": False, "parent_id": None, "guild_id": str(GUILD)}
                    await say(0, {
                        "id": str(GUILD), "name": "test", "owner_id": str(OWNER), "unavailable": False, "member_count": 2, "large": False,
                        "roles": [everyone], "emojis": [], "stickers": [], "features": [], "threads": [], "presences": [],
                        "channels": [
                            {"id": str(TEXT), "type": 0, "name": "radio", "topic": None, "last_message_id": None, **channel},
                            {"id": str(VOICE), "type": 2, "name": "-radio", "bitrate": 64000, "user_limit": 0, **channel},
                        ],
                        "members": [member(BOT, "radio", True), member(OWNER, "victor")], "voice_states": [], "stage_instances": [],
                        "guild_scheduled_events": [], "soundboard_sounds": [], "verification_level": 0, "default_message_notifications": 0,
                        "explicit_content_filter": 0, "mfa_level": 0, "nsfw_level": 0, "premium_tier": 0, "preferred_locale": "fr",
                        "afk_timeout": 60, "system_channel_flags": 0, "joined_at": "2026-01-01T00:00:00+00:00",
                    }, "GUILD_CREATE")
        finally:
            self.sockets.discard(ws)
            self.open -= 1
        return ws

    async def cut(self) -> None:
        """Le réseau tombe : toutes les connexions se ferment d'un coup."""
        self.down = True
        for ws in list(self.sockets):
            await ws.close(code=1011)
        await asyncio.sleep(0)
