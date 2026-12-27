"""Outils communs aux tests."""
from __future__ import annotations

import asyncio
import logging
import socket
import unittest

from aiohttp import ClientSession, CookieJar

from bot.panel.demo import DemoBackend, DemoBot
from bot.panel.server import HEADER, PanelServer


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def until(test, seconds: float = 5.0) -> bool:
    """Attend qu'une condition devienne vraie."""
    for _ in range(int(seconds / 0.01)):
        if test():
            return True
        await asyncio.sleep(0.01)
    return bool(test())


class logs_on:
    """Rallume les journaux (coupés pendant les tests) le temps d'une vérification."""

    def __enter__(self):
        logging.disable(logging.NOTSET)

    def __exit__(self, *exc):
        logging.disable(logging.CRITICAL)


class DemoCase(unittest.IsolatedAsyncioTestCase):
    """Le vrai bot et le vrai panneau, avec un faux lecteur et un faux Discord."""

    speed = 0.01
    fault = ""

    async def asyncSetUp(self) -> None:
        self.bot = DemoBot(self.speed, self.fault)
        await self.bot.idle()
        if self.fault != "discord":
            await self.bot.go_online()
        self.bot.streamer.channel_id = 10
        self._playlists = asyncio.create_task(self.bot.refresh_playlists())
        self.backend = DemoBackend(self.bot)
        await until(lambda: self.bot.now is not None or self.fault == "apple")
        await until(lambda: self.bot.playlists or self.fault == "apple")

    async def asyncTearDown(self) -> None:
        await self.bot.retire()

    def req(self, title: str):
        return next(r for r in reversed(self.bot.jukebox.requests) if r.title == title)


class PanelCase(DemoCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.port = free_port()
        self.panel = PanelServer(self.bot, self.port, self.backend)
        await self.panel.start()
        self.http = ClientSession(cookie_jar=CookieJar(unsafe=True))  # « unsafe » : cookies sur une IP
        self.base = f"http://127.0.0.1:{self.port}"

    async def asyncTearDown(self) -> None:
        await self.http.close()
        await self.panel.stop()
        await super().asyncTearDown()

    async def login(self) -> None:
        async with self.http.get(self.base + "/") as r:
            self.assertEqual(r.status, 200)
            await r.read()

    def headers(self, **change: str | None) -> dict[str, str]:
        """En-têtes de la vraie page. `Nom=None` en retire un (tiret écrit « _ »)."""
        base = {"Origin": self.base, HEADER: "1", "Sec-Fetch-Site": "same-origin"}
        for name, value in change.items():
            name = name.replace("_", "-")
            base.pop(name, None)
            if value is not None:
                base[name] = value
        return base

    async def do(self, action: str, params=None, headers=None, **kw):
        """Envoie une action comme la page. Renvoie (code HTTP, réponse JSON)."""
        if not kw:
            kw = {"json": {} if params is None else params}
        async with self.http.post(
            f"{self.base}/api/do/{action}", headers=self.headers() if headers is None else headers, **kw
        ) as r:
            return r.status, await r.json()
