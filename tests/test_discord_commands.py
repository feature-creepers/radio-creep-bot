"""Les commandes Discord qui partagent maintenant leur code avec le panneau : mêmes réponses, mêmes effets."""
from __future__ import annotations

import importlib
import unittest
from types import SimpleNamespace

from bot.applemusic_ui import UIError
from bot.cogs import dj

from .helpers import DemoCase


class FakeInteraction:
    """Retient ce que le bot répond."""

    def __init__(self):
        self.said: list[str] = []
        self.user = SimpleNamespace(id=1, display_name="Luna")

        async def say(text: str = "", **_kw):
            self.said.append(text)

        async def defer(**_kw):
            pass

        self.response = SimpleNamespace(send_message=say, defer=defer)
        self.followup = SimpleNamespace(send=say)


class Commands(DemoCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.cog = dj.DJ(self.bot)
        self.bot.streamer.bitrate = 256

    async def call(self, name: str, *args) -> str:
        i = FakeInteraction()
        await getattr(dj.DJ, name).callback(self.cog, i, *args)
        return i.said[-1]

    async def test_mode(self):
        self.assertIn("**manual**", await self.call("mode", SimpleNamespace(value="manual")))
        self.assertEqual((self.bot.request_mode, self.bot.store.get("request_mode")), ("manual", "manual"))

    async def test_volume(self):
        self.assertIn("**62 %**", await self.call("volume", None))
        self.assertIn("40", await self.call("volume", 40))
        self.assertEqual(self.bot.media.level, 0.4)

        def broken(value=None):
            raise UIError("curseur introuvable")

        self.bot.ui.volume = broken
        self.assertIn("curseur introuvable", await self.call("volume", None))

    async def test_retirer(self):
        waiting, inside = self.req("Ondes courtes"), self.req("La gardienne du phare")
        self.bot.jukebox.set_status(inside, "queued")
        self.assertNotIn("sauterai", await self.call("retirer", waiting.id))
        self.assertIn("sauterai", await self.call("retirer", inside.id))
        self.assertEqual((waiting.skip_if_played, inside.skip_if_played), (False, True))
        self.assertIn("introuvable", await self.call("retirer", waiting.id))

    async def test_diffusion(self):
        await self.call("diffusion", SimpleNamespace(value="stop"), None)
        self.assertFalse(self.bot.streamer.active)
        self.assertIsNone(self.bot.store.get("stream_channel_id"))
        text = await self.call("diffusion", SimpleNamespace(value="start"), None)
        self.assertIn("256 kbps", text)
        self.assertEqual(self.bot.store.get("stream_channel_id"), 10)

        async def fail(_id):
            raise RuntimeError("périphérique introuvable")

        self.bot.streamer.start = fail
        self.assertIn("périphérique introuvable", await self.call("diffusion", SimpleNamespace(value="start"), None))
        self.assertFalse(self.bot.streamer.active)

    async def test_search_keeps_the_discord_limit(self):
        local, more, _ = await self.bot.get_cog("Radio").find_tracks("a")
        self.assertLessEqual(len(local) + len(more), 25)


class Imports(unittest.TestCase):
    def test_every_module_loads(self):
        for name in ("__main__", "selfcheck", "discordcheck", "voice", "cogs.announcer", "cogs.watch", "panel.window"):
            importlib.import_module(f"bot.{name}")


if __name__ == "__main__":
    unittest.main()
