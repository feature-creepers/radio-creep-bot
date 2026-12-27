"""L'interrupteur : désactiver, réactiver, redémarrer, Discord absent.

Première moitié : la page et le bot de démonstration. Seconde moitié : le vrai RadioBot et le vrai
discord.py face à un faux Discord local (fake_discord.py), car un client fermé ne se rouvre pas."""
from __future__ import annotations

import asyncio
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import discord

from bot import client, power
from bot.client import RadioBot
from bot.config import Config
from bot.core import Core
from bot.library import Track
from bot.panel import window
from bot.panel.demo import DemoBackend, DemoBot, FakePlayer, FakeStreamer
from bot.panel.server import PanelServer
from bot.power import OFF, ON, RETRY, Power, PowerError
from bot.state import JsonStore

from .fake_discord import OWNER, TEXT, VOICE, FakeDiscord, GUILD
from .helpers import PanelCase, free_port, until


class SwitchCase(PanelCase):
    """Le panneau, servi par le programme : l'interrupteur est branché."""

    async def asyncSetUp(self) -> None:
        self.power = Power(lambda core: DemoBot(self.speed, self.fault, core), "", first_retry=0.05)
        self.bot = self.power.bot
        self.backend = DemoBackend(self.bot, self.power)
        self.port = free_port()
        self.panel = PanelServer(self.bot, self.port, self.backend)
        await self.panel.start()
        await self.power.open()
        await self.open_page()
        await until(lambda: self.power.phase == ON and self.now_bot.streamer.active and self.now_bot.playlists or self.fault)

    async def open_page(self) -> None:
        from aiohttp import ClientSession, CookieJar

        self.http = ClientSession(cookie_jar=CookieJar(unsafe=True))
        self.base = f"http://127.0.0.1:{self.port}"
        await self.login()

    async def asyncTearDown(self) -> None:
        await self.http.close()
        await self.panel.stop()
        await self.power.close()

    @property
    def now_bot(self) -> DemoBot:
        return self.backend.bot  # type: ignore[return-value]

    async def state(self) -> dict:
        async with self.http.get(self.base + "/api/state") as r:
            self.assertEqual(r.status, 200)
            return await r.json()

    async def switch(self, on: bool, confirmed: bool = True) -> dict:
        code, res = await self.do("power", {"on": on, "confirmed": confirmed})
        self.assertEqual(code, 200)
        return res


class Switch(SwitchCase):
    async def test_off_then_on(self):
        was = self.now_bot
        self.assertTrue((await self.switch(False))["ok"])
        s = await self.state()
        self.assertEqual((s["power"]["phase"], s["power"]["enabled"], s["stream"]["active"], s["listeners"]), (OFF, False, False, None))
        self.assertEqual((s["health"]["discord"]["level"], s["health"]["sound"]["level"]), ("off", "off"))
        self.assertFalse(was.online)
        self.assertFalse(was.streamer.active)
        self.assertEqual(self.power.bot.store.get("stream_channel_id", "env"), "env", "le salon choisi ne doit pas être oublié")
        res = await self.switch(True)
        self.assertTrue(res["ok"], res["message"])
        self.assertIsNot(self.now_bot, was, "un client fermé ne ressert pas")
        self.assertTrue(await until(lambda: self.now_bot.streamer.channel_id == 10))
        self.assertEqual((await self.state())["power"]["phase"], ON)

    async def test_music_goes_on(self):
        player = self.now_bot.media
        track, level = player.track, player.level
        await self.switch(False)
        self.assertEqual((player.track, player.level, player.playing), (track, level, True))
        for action, params in (("pause", {}), ("play", {}), ("next", {}), ("volume", {"value": 40}), ("search", {"q": "phares"}),
                               ("station", {}), ("apple_queue", {}), ("reload", {}), ("mode", {"mode": "auto"}),
                               ("playlist", {"aid": self.now_bot.playlists[4].aid})):
            _, res = await self.do(action, params)
            self.assertTrue(res["ok"], f"{action} : {res['message']}")
        playing = player.track.title
        self.assertTrue(await until(lambda: self.now_bot.now.title == playing, 4), "le panneau suit la musique")

    async def test_requests_wait(self):
        before = [(r.id, r.status) for r in self.now_bot.jukebox.active()]
        self.now_bot.set_request_mode("auto")
        favorites = len(self.now_bot.favorites.list(1))
        await self.switch(False)
        for action in ("accept", "reject", "done", "remove"):
            _, res = await self.do(action, {"id": before[0][0]})
            self.assertFalse(res["ok"])
            self.assertIn("désactivé", res["message"])
        for action in ("stream_start", "stream_stop"):
            self.assertFalse((await self.do(action))[1]["ok"])
        self.assertEqual([(r.id, r.status) for r in self.now_bot.jukebox.active()], before)
        await self.switch(True)
        self.assertEqual([(r.id, r.status) for r in self.now_bot.jukebox.active()], before)
        self.assertEqual((self.now_bot.request_mode, len(self.now_bot.favorites.list(1))), ("auto", favorites))
        self.assertTrue((await self.do("accept", {"id": before[0][0]}))[1]["ok"])

    async def test_waiting_song_enters_after_the_return(self):
        await self.switch(False)
        req = self.now_bot.jukebox.active()[0]
        self.now_bot.jukebox.set_status(req, "approved")
        await self.now_bot.pump()
        self.assertEqual(req.status, "approved")
        await self.switch(True)
        self.assertTrue(await until(lambda: req.status == "queued"))

    async def test_request_played_while_off_is_not_played_again(self):
        played, removed = self.now_bot.jukebox.active()[:2]
        await self.do("accept", {"id": played.id})
        self.assertEqual(played.status, "queued")
        removed.skip_if_played = True
        self.now_bot.jukebox.set_status(removed, "removed")
        await self.switch(False)
        await self.now_bot.media.next()
        self.assertTrue(await until(lambda: played.status == "played", 4))
        self.now_bot.media.queue.insert(0, Track("x", removed.title, removed.artist, "", 200))
        await self.now_bot.media.next()
        self.assertTrue(await until(lambda: not removed.skip_if_played, 4))
        self.assertEqual(self.now_bot.media.track.title, removed.title, "hors ligne, le bot ne saute rien")
        await self.switch(True)
        self.assertEqual(self.now_bot.media.queue, [])

    async def test_song_being_added_when_switched_off(self):
        """L'ajout commencé dans Apple Music va au bout : ni perdu, ni fait deux fois."""
        req = self.now_bot.jukebox.active()[0]
        bot = self.now_bot
        bot.media.speed = 0.05
        adding = asyncio.create_task(bot.approve(req))
        await until(lambda: bot.pushing is req)
        await self.switch(False)
        await adding
        self.assertEqual((req.status, bot.pushing, bot.ui_busy), ("queued", None, None))
        await self.switch(True)
        await asyncio.sleep(0.2)
        self.assertEqual([t.title for t in self.now_bot.media.queue], [req.title])

    async def test_many_times(self):
        seen = {id(self.now_bot)}
        keep = [self.now_bot]
        for _ in range(4):
            self.assertTrue((await self.switch(False))["ok"])
            self.assertTrue((await self.switch(True))["ok"])
            seen.add(id(self.now_bot))
            keep.append(self.now_bot)
        self.assertEqual(len(seen), 5)
        self.assertEqual([b.online for b in keep], [False] * 4 + [True])
        self.assertTrue(all(b._poll_task.done() for b in keep[:-1]), "les anciennes boucles sont arrêtées")

    async def test_double_click(self):
        for on in (False, True):
            codes = await asyncio.gather(*(self.do("power", {"on": on, "confirmed": True}) for _ in range(2)))
            self.assertEqual(sorted(c for c, _ in codes), [200, 409])
        self.assertEqual(self.power.phase, ON)

    async def test_opposite_clicks(self):
        """Deux fenêtres ouvertes, deux ordres contraires : le second est refusé, pas mélangé."""
        codes = await asyncio.gather(self.do("power", {"on": False, "confirmed": True}), self.do("power", {"on": True}))
        self.assertEqual([c for c, _ in codes], [200, 409])
        self.assertEqual(self.power.phase, OFF)

    async def test_listeners_need_a_confirmation(self):
        res = await self.switch(False, confirmed=False)
        self.assertEqual((res["ok"], res["data"]), (False, {"confirm": 7}))
        self.assertEqual(self.power.phase, ON)
        self.now_bot.listeners = lambda: []
        self.assertTrue((await self.switch(False, confirmed=False))["ok"])

    async def test_same_protection_as_the_other_buttons(self):
        body = {"on": False, "confirmed": True}
        for change in ({"Origin": "http://evil.example"}, {"Origin": None}, {"X_Radio_Panel": None}, {"Host": "evil.example"}):
            code, _ = await self.do("power", body, self.headers(**change))
            self.assertEqual(code, 403, change)
        self.http.cookie_jar.clear()
        self.assertEqual((await self.do("power", body))[0], 403)
        self.assertEqual(self.power.phase, ON)

    async def test_malformed(self):
        for params in ({}, {"on": "oui"}, {"on": 0}, {"on": False, "confirmed": 1}):
            self.assertEqual((await self.do("power", params))[0], 400, params)
        self.assertEqual(self.power.phase, ON)


class DiscordAway(SwitchCase):
    fault = "retour"

    async def test_panel_works_and_the_bot_comes_back_alone(self):
        await until(lambda: self.power.phase == ON)
        await self.switch(False)
        res = await self.switch(True)
        self.assertFalse(res["ok"])
        self.assertIn("injoignable", res["message"])
        s = await self.state()
        self.assertTrue(s["power"]["enabled"])
        self.assertTrue((await self.do("pause"))[1]["ok"])
        self.assertTrue(await until(lambda: self.power.phase == ON))
        self.assertTrue(await until(lambda: self.now_bot.streamer.active))


class DiscordDead(SwitchCase):
    fault = "discord"

    async def test_can_still_be_switched_off(self):
        await until(lambda: self.power.phase == RETRY)
        s = await self.state()
        self.assertEqual((s["power"]["phase"], s["power"]["enabled"]), (RETRY, True))
        self.assertIsNotNone(s["now"])
        tries, seen = self.now_bot.core.refusals, set()
        while self.now_bot.core.refusals < tries + 2:
            seen.add((self.power.phase, bool(self.power.problem)))
            await asyncio.sleep(0.005)
        self.assertEqual(seen, {(RETRY, True)}, "la cause reste affichée pendant chaque nouvel essai")
        self.assertTrue((await self.switch(False))["ok"])
        tries = self.now_bot.core.refusals
        await asyncio.sleep(0.4)
        self.assertEqual((self.power.phase, self.now_bot.core.refusals), (OFF, tries), "aucune reconnexion tout seul")


# ------------------------------------------------------------ vrai discord.py
class Streamer(FakeStreamer):
    """Note qui parle dans le salon : jamais deux à la fois."""

    talking: set[FakeStreamer] = set()
    most = 0

    async def start(self, channel_id: int) -> None:
        self.channel_id = channel_id
        Streamer.talking.add(self)
        Streamer.most = max(Streamer.most, len(Streamer.talking))

    async def stop(self) -> None:
        self.channel_id = None
        Streamer.talking.discard(self)


class RealClient(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "state.json")
        Streamer.talking, Streamer.most = set(), 0
        self.discord = await FakeDiscord().__aenter__()
        self.addAsyncCleanup(self.discord.__aexit__)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(client, "POLL_SECONDS", 0.05).start()
        mock.patch("bot.cogs.announcer.MIN_SECONDS_BETWEEN_ANNOUNCES", 0).start()
        self.program = self.new_program()

    def new_program(self) -> Power:
        """Comme au lancement de `python -m bot` : tout est relu depuis state.json."""
        config = Config(
            token="faux", guild_id=GUILD, voice_channel_id=VOICE, text_channel_id=TEXT, dj_role_id=0, owner_id=OWNER,
            radio_account_id=None, dj_channel_id=None, request_mode="approve", max_pending_per_user=9, max_queue=25,
            show_apple_queue=False, announce_delete_previous=False, ui_idle_seconds=0, library_xml=None, library_dirs=(),
            stream_channel_id=VOICE,
        )
        songs = [Track(f"t{i}", f"Titre {i}", "Artiste", "Album", 300) for i in range(6)]

        def make(core: Core | None) -> RadioBot:
            if core is None:
                core = Core(config, JsonStore(self.path))
                core.media = core.ui = FakePlayer(songs, 0.01, False)
                core.library.load = lambda: None
            bot = RadioBot(config, core=core)
            bot._connection.guild_ready_timeout = 0.05
            bot.streamer = Streamer(core.media, False)
            return bot

        p = Power(make, "faux", first_retry=0.1)
        self.addAsyncCleanup(p.close)
        return p

    async def online(self) -> None:
        self.assertTrue(await until(lambda: self.program.phase == ON), self.program.status())
        self.assertTrue(await until(lambda: self.program.bot.streamer.active))

    async def test_off_and_on_again_and_again(self):
        await self.program.open()
        await self.online()
        self.assertTrue(await until(lambda: "help_message_id" in self.program.bot.store.data))
        self.assertTrue(await until(lambda: "last_announce_id" in self.program.bot.store.data))
        self.assertEqual(self.discord.posts(), 2)  # l'aide et le titre en cours
        for _ in range(3):
            await self.program.disable()
            self.assertEqual((self.discord.open, len(Streamer.talking)), (0, 0))
            quiet = len(self.discord.sent)
            await self.program.bot.media.next()
            await asyncio.sleep(0.2)
            await self.program.bot.media.next()
            await asyncio.sleep(0.2)
            self.assertEqual(len(self.discord.sent), quiet, "hors ligne, rien ne part vers Discord")
            await self.program.enable()
            await self.online()
            self.assertEqual((self.discord.open, len(Streamer.talking)), (1, 1))
        await asyncio.sleep(1.8)  # le temps d'une annonce
        self.assertEqual((self.discord.most, Streamer.most), (1, 1), "jamais deux connexions")
        texts = [p for m, p in self.discord.sent if m == "POST" and p.endswith("/messages")]
        self.assertLessEqual(len(texts), 5)
        pins = [p for m, p in self.discord.sent if m == "PUT" and "pins" in p]
        self.assertLessEqual(len(pins), 1, "un seul message d'aide")
        self.assertEqual(self.discord.logins, 4)
        self.assertTrue(self.program.bot.get_cog("DJ") and self.program.bot.get_cog("Watch"))

    async def test_same_song_is_not_announced_twice(self):
        await self.program.open()
        await self.online()
        self.assertTrue(await until(lambda: self.program.bot.announced))
        await self.program.disable()
        await self.program.enable()
        await asyncio.sleep(1.8)
        self.assertEqual(self.discord.posts(), 2)

    async def test_messages_of_an_older_connection_are_updated(self):
        """Le MP « nouvelle demande » a été envoyé avant la bascule : ses boutons doivent quand même partir."""
        await self.program.open()
        await self.online()
        bot = self.program.bot
        req = bot.jukebox.add(Track("t9", "Titre 9", "Artiste", "Album", 200), 5, "Luna")
        await bot.notify_djs(req)
        self.assertTrue(bot.notif_messages[req.id])
        await self.program.disable()
        await self.program.enable()
        await self.program.bot.refresh_notifications(req, "Refusée")
        self.assertTrue(any(m == "PATCH" and p.startswith("channels/777/messages/") for m, p in self.discord.sent))

    async def test_stays_off_after_a_restart(self):
        await self.program.open()
        await self.online()
        self.program.bot.jukebox.add(Track("t9", "Titre 9", "Artiste", "Album", 200), 5, "Luna")
        await self.program.disable()
        await self.program.close()
        logins = self.discord.logins
        self.program = self.new_program()
        await self.program.open()
        self.assertTrue(await until(lambda: self.program.bot.now is not None), "le panneau a de quoi s'afficher")
        await asyncio.sleep(0.3)
        self.assertEqual((self.program.phase, self.program.enabled, self.discord.logins, self.discord.open), (OFF, False, logins, 0))
        await self.program.enable()
        await self.online()
        self.assertEqual([r.title for r in self.program.bot.jukebox.active()], ["Titre 9"])

    async def test_a_closed_program_keeps_the_choice(self):
        await self.program.open()
        await self.online()
        await self.program.close()
        self.assertEqual(self.discord.open, 0)
        self.assertTrue(self.new_program().enabled)

    async def test_without_panel_the_bot_always_starts(self):
        """PANEL=false : personne ne pourrait le réactiver."""
        self.program.bot.store.set("bot_enabled", False)
        await self.program.open(force=True)
        await self.online()

    async def test_discord_away_on_return(self):
        await self.program.open()
        await self.online()
        await self.program.disable()
        self.discord.down = True
        with self.assertRaises(PowerError) as e:
            await self.program.enable()
        self.assertIn("injoignable", str(e.exception))
        self.assertTrue(self.program.enabled)
        self.discord.down = False
        await self.online()
        self.assertEqual((self.discord.open, self.discord.most), (1, 1))

    async def test_switched_off_while_connecting(self):
        opening = asyncio.create_task(self.program.open())
        await until(lambda: self.discord.logins == 1)
        await opening
        await self.program.disable()
        await asyncio.sleep(0.3)
        self.assertEqual((self.program.phase, self.discord.open, len(Streamer.talking)), (OFF, 0, 0))
        await self.program.enable()
        await self.online()

    async def test_switched_off_during_an_outage(self):
        """Discord tombe en pleine diffusion : on peut désactiver, et rien ne revient tout seul."""
        await self.program.open()
        await self.online()
        await self.discord.cut()
        await asyncio.sleep(0.1)
        t0 = time.monotonic()
        await self.program.disable()
        self.assertLess(time.monotonic() - t0, 10)
        self.discord.down = False
        await asyncio.sleep(0.5)
        self.assertEqual((self.program.phase, self.discord.open), (OFF, 0))
        await self.program.enable()
        await self.online()

    async def test_stuck_departure_is_cut_short(self):
        await self.program.open()
        await self.online()

        async def stuck() -> None:
            await asyncio.sleep(60)

        self.program.bot.streamer.stop = stuck
        self.program.bot._connection.close = stuck
        with mock.patch.object(client, "LEAVE_TIMEOUT", 0.1):
            await self.program.disable()
        self.assertTrue(await until(lambda: self.discord.open == 0))
        self.assertEqual(self.program.phase, OFF)


class Explain(unittest.TestCase):
    def test_messages(self):
        for error, word in (
            (discord.LoginFailure("x"), "DISCORD_TOKEN"), (discord.PrivilegedIntentsRequired(None), "Server Members Intent"),
            (OSError(), "injoignable"), (client.StartError("scope manquant"), "scope manquant"), (KeyError("x"), "inattendue"),
        ):
            self.assertIn(word, power.explain(error))


class Icon(unittest.TestCase):
    """L'icône du Bureau quand le programme est arrêté. La vraie tâche planifiée n'est jamais lancée ici."""

    def run_icon(self, code: int, answers: list[bool]):
        done = subprocess.CompletedProcess([], code)
        with mock.patch.object(window, "dotenv_values", return_value={}), mock.patch.object(window, "_tell") as tell, \
                mock.patch.object(window, "open_window") as opened, mock.patch.object(window, "START_TIMEOUT", 0), \
                mock.patch.object(window, "listening", side_effect=answers), mock.patch.object(window.time, "sleep"), \
                mock.patch.object(window.subprocess, "run", return_value=done) as run:
            return window.main(), run, opened, tell

    def test_already_running(self):
        code, run, opened, _ = self.run_icon(0, [True])
        self.assertEqual((code, run.called, opened.call_count), (0, False, 1))

    def test_starts_the_task(self):
        code, run, opened, _ = self.run_icon(0, [False, True])
        self.assertEqual((code, opened.call_count, run.call_args.args[0][1:]), (0, 1, ["/run", "/tn", "RadioCreepBot"]))

    def test_task_missing(self):
        code, _, opened, tell = self.run_icon(1, [False])
        self.assertEqual((code, opened.called), (1, False))
        self.assertIn("bot.ps1 install", tell.call_args.args[0])

    def test_panel_never_answers(self):
        with mock.patch.object(window, "wait_for_panel", return_value=False):
            code, _, opened, tell = self.run_icon(0, [False])
        self.assertEqual((code, opened.called), (1, False))
        self.assertIn("PANEL", tell.call_args.args[0])

    def test_same_task_name_as_the_scripts(self):
        text = (Path(window.ROOT) / "scripts" / "install-task.ps1").read_text(encoding="utf-8-sig")
        self.assertIn(f"$TaskName = '{window.TASK}'", text)


if __name__ == "__main__":
    unittest.main()
