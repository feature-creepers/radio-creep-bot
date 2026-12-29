"""Corrections du bot : chaque test rejoue une panne vue dans le journal ou trouvée en relisant."""
from __future__ import annotations

import array
import asyncio
import json
import logging
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord

from bot import client, voice
from bot.applemusic_ui import AppleMusicUI, UIError
from bot.config import PANEL_PORT, panel_port
from bot.journal import RecentProblems, redact
from bot.jukebox import Jukebox
from bot.library import Library, Track
from bot.panel import window
from bot.smtc import is_nothing
from bot.state import JsonStore

from .helpers import DemoCase, until


class Tmp(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)


class State(Tmp):
    def test_damaged_file_does_not_stop_the_bot(self):
        p = self.dir / "state.json"
        for bad in (b"{", b"\xff\xfe\x00", b"[]", b""):
            p.write_bytes(bad)
            self.assertEqual(JsonStore(p).data, {})
            self.assertEqual(p.with_suffix(".bak").read_bytes(), bad, "l'original doit être gardé")

    def test_file_held_a_moment_by_another_program(self):
        store = JsonStore(self.dir / "state.json")
        real, calls = os.replace, []

        def flaky(a, b):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError
            real(a, b)

        with mock.patch("bot.state.os.replace", flaky):
            store.set("a", 1)
        self.assertEqual(json.loads((self.dir / "state.json").read_text()), {"a": 1})
        with mock.patch("bot.state.os.replace", side_effect=PermissionError):
            store.set("a", 2)  # ne lève pas
        self.assertEqual(store.get("a"), 2)


class Requests(Tmp):
    def test_unreadable_rows_are_skipped(self):
        store = JsonStore(self.dir / "state.json")
        good = Jukebox(store, 2, 25).add(Track("1", "Titre", "Artiste", "", 1), 5, "Luna")
        rows = store.get("requests")
        store.set("requests", [rows[0] | {"champ_du_futur": 1}, {"id": 2}, "?", None])
        self.assertEqual([r.title for r in Jukebox(store, 2, 25).requests], [good.title])


class Search(Tmp):
    def library(self) -> Library:
        lib = Library(None, (), self.dir / "cache.json")
        lib.index([Track("1", "L'Été", "Zoé", "A", 1), Track("2", "Nuit", "Zoé", "A", 1), Track("3", "Nuit", "Max", "B", 1)], "test")
        return lib

    def test_find_local(self):
        lib = self.library()
        self.assertEqual(lib.find_local("nuit", "MAX").id, "3")
        self.assertEqual(lib.find_local("NUIT").id, "3")  # sans artiste : premier dans l'ordre alphabétique des artistes
        self.assertIsNone(lib.find_local("Nuit", "Autre"))
        self.assertTrue(lib.has_local("l'ete", "zoe"))
        self.assertEqual([t.id for t in lib.search("nuit max")], ["3"])

    def test_unplugged_drive_keeps_its_cache(self):
        gone = self.dir / "disque"
        cache = self.dir / "cache.json"
        entry = {str(gone / "a.mp3"): {"sig": "1", "tags": ["T", "A", "Al", 1.0]}}
        cache.write_text(json.dumps(entry), encoding="utf-8")
        Library(None, (gone,), cache).load()
        self.assertEqual(set(json.loads(cache.read_text(encoding="utf-8"))), set(entry))


class NothingPlaying(unittest.TestCase):
    def test_fake_title(self):
        self.assertTrue(is_nothing("Not Playing", ""))
        self.assertTrue(is_nothing("", None))
        self.assertFalse(is_nothing("Not Playing", "Un vrai groupe"))
        self.assertFalse(is_nothing("Nuit", ""))


class Journal(unittest.TestCase):
    def test_masks(self):
        token = "A" * 24 + "." + "b" * 6 + "." + "c" * 30
        text = redact(rf"token={token} {token} vic@exemple.fr <@123456789012345678> 123456789012345678 C:\Users\nom\x")
        for hidden in ("AAAA", "exemple", "123456", "nom"):
            self.assertNotIn(hidden, text)

    def test_repeats_are_grouped(self):
        h = RecentProblems(size=2)
        for text in ("figé 153 ms", "figé 210 ms", "autre", "encore un autre"):
            h.handle(logging.LogRecord("x", logging.WARNING, "", 0, text, None, None))
        self.assertEqual([x["text"] for x in h.latest()], ["encore un autre", "autre"])
        h.handle(logging.LogRecord("x", logging.WARNING, "", 0, "autre", None, None))
        self.assertEqual((h.latest()[0]["text"], h.latest()[0]["count"]), ("autre", 2))


class PanelPort(unittest.TestCase):
    def test_wrong_value_does_not_stop_the_bot(self):
        for raw, want in (("", PANEL_PORT), ("abc", PANEL_PORT), ("80", PANEL_PORT), ("99999", PANEL_PORT), ("9000", 9000)):
            with mock.patch.dict(os.environ, {"PANEL_PORT": raw}):
                self.assertEqual(panel_port(), want)


class Window(Tmp):
    def test_own_window_without_edge(self):
        """Edge peut manquer (c'est le cas sur le PC de la radio) : Chrome prend le relais."""
        chrome = self.dir / "Google/Chrome/Application/chrome.exe"
        chrome.parent.mkdir(parents=True)
        chrome.touch()
        with mock.patch.dict(os.environ, {"ProgramFiles": str(self.dir)}, clear=True):
            self.assertEqual(window.browser(), chrome)
            with mock.patch.object(window.subprocess, "Popen") as run:
                window.open_window("http://127.0.0.1:1/")
            self.assertIn("--app=http://127.0.0.1:1/", run.call_args.args[0])
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(window.webbrowser, "open") as tab:
            window.open_window("http://127.0.0.1:1/")
        tab.assert_called_once()


class UiThread(unittest.IsolatedAsyncioTestCase):
    async def test_a_failed_start_is_retried(self):
        """Du 2026-11-26 au 2026-12-18, un échec au démarrage condamnait tout le pilotage."""
        ui = AppleMusicUI()
        tries = []

        def init():
            tries.append(1)
            if len(tries) == 1:
                raise ImportError("comtypes.gen")
            ui.auto = object()

        ui._init_thread = init
        ui._call_shown = lambda fn, *a: fn(*a)
        with self.assertRaises(UIError):
            await ui.run(lambda: 1)
        self.assertEqual(await ui.run(lambda: 1), 1)
        self.assertEqual(await ui.run(lambda: 2), 2)
        self.assertEqual(len(tries), 2)


class Sidebar(unittest.TestCase):
    """Barre latérale réduite en icônes : le bot ne voyait plus aucune playlist (2026-12-26)."""

    def run_with(self, name: str, call=lambda ui: ui.list_playlists()) -> tuple[list, str]:
        ui, clicks = AppleMusicUI(), []
        toggle = SimpleNamespace(Name=name)

        def click():
            clicks.append(1)
            toggle.Name = "Close Navigation" if toggle.Name == "Open Navigation" else "Open Navigation"

        toggle.GetInvokePattern = lambda: SimpleNamespace(Invoke=click)
        ui._window = lambda: None
        ui._find = lambda w, aid: toggle
        ui._playlist_items = lambda w: [(None, toggle.Name)]
        ui._submit_search = lambda w, q: self.seen.append((q, toggle.Name))
        ui._song_rows = lambda w: []
        with mock.patch("bot.applemusic_ui.time.sleep"):
            return call(ui) + [len(clicks)], toggle.Name

    def test_opened_then_put_back(self):
        self.assertEqual(self.run_with("Open Navigation"), (["Close Navigation", 2], "Open Navigation"))

    def test_search_field_is_there_too(self):
        """Le champ de recherche disparaît avec la barre : plus de recherche ni d'ajout de morceau."""
        def search(ui):
            toggle = ui._find(None, "")
            toggle.GetTogglePattern = lambda: SimpleNamespace(ToggleState=1)
            ui._wait = lambda test, timeout: test()
            return ui._search(None, "toto", "SearchLibrary")

        self.seen = []
        self.assertEqual(self.run_with("Open Navigation", search), ([2], "Open Navigation"))
        self.assertEqual(self.seen, [("toto", "Close Navigation")])

    def test_left_alone_when_already_open(self):
        self.assertEqual(self.run_with("Close Navigation"), (["Close Navigation", 0], "Close Navigation"))


class ComThread(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows")
    def test_event_loop_thread_is_left_alone(self):
        """comtypes chargé dans la boucle asyncio figeait /now, les annonces et la pochette (2026-12-26)."""
        code = (
            "import asyncio, ctypes; from bot.applemusic_ui import AppleMusicUI; "
            "{}import comtypes; print(ctypes.windll.ole32.CoInitializeEx(None, 0) >= 0)"
        )
        for before, free in (("asyncio.run(AppleMusicUI().prepare()); ", "True"), ("", "False")):
            out = subprocess.run([sys.executable, "-c", code.format(before)], capture_output=True, text=True, timeout=60)
            self.assertEqual(out.stdout.strip(), free, out.stderr)


class VoiceEncryption(unittest.IsolatedAsyncioTestCase):
    """Seul dans le salon, pas de chiffrement et c'est normal ; avec quelqu'un, on se reconnecte comme avant."""

    async def passes(self, people: set[int], seconds: float) -> int:
        """Nombre de reconnexions quand le chiffrement n'est pas prêt pendant `seconds`."""
        connects = []
        ch = mock.Mock(spec=discord.VoiceChannel, id=10)
        ch.guild = SimpleNamespace(me=SimpleNamespace(id=1))
        ch.voice_states = {uid: None for uid in people}
        ch.permissions_for.return_value = SimpleNamespace(connect=True, speak=True)
        vc = mock.Mock(spec=discord.VoiceClient, channel=ch)
        vc._connection = SimpleNamespace(dave_protocol_version=1, can_encrypt=False)

        async def connect(**_kw):
            connects.append(1)
            return vc

        ch.connect = connect
        st = voice.VoiceStreamer(SimpleNamespace(get_channel=lambda _id: ch), "", 256)
        st.channel_id, st.voice_client = 10, lambda: vc
        clock = asyncio.get_running_loop().time
        with mock.patch.object(voice.asyncio, "sleep", mock.AsyncMock()):
            for t in range(0, int(seconds), 15):
                with mock.patch.object(asyncio.get_running_loop(), "time", lambda t=t: clock() + t):
                    await st._ensure()
        return len(connects)

    async def test_alone(self):
        self.assertEqual(await self.passes({1}, 600), 0)

    async def test_with_a_listener(self):
        self.assertGreater(await self.passes({1, 2}, 60), 0)


def tone(count: int, start: int = 0, freq: float = 1000.0) -> bytes:
    """`count` échantillons stéréo d'une note pure (pas de musique protégée dans le dépôt)."""
    a = array.array("h")
    for i in range(start, start + count):
        v = round(12000 * math.sin(2 * math.pi * freq * i / voice.RATE))
        a.extend((v, -v))
    return a.tobytes()


class Sound(unittest.IsolatedAsyncioTestCase):
    """Qualité du son diffusé : réglages d'Opus, gels du PC, dérive d'horloge (2026-12-29)."""

    def line_in(self) -> voice.LineIn:
        """Une source dont la carte son est fausse : le test appelle _callback lui-même."""
        self.sd = mock.Mock()
        with mock.patch.dict(sys.modules, sounddevice=self.sd):
            src = voice.LineIn(0)
        # Sans ça, le ramasse-miettes la ferme n'importe quand, et peut bloquer le thread audio.
        self.addCleanup(src.cleanup)
        return src

    async def encoder_options(self) -> dict:
        """Les réglages d'encodage que la diffusion donne vraiment à discord.py."""
        ch = mock.Mock(spec=discord.VoiceChannel, id=10)
        ch.guild = SimpleNamespace(me=SimpleNamespace(id=1))
        ch.voice_states = {1: None}
        ch.permissions_for.return_value = SimpleNamespace(connect=True, speak=True)
        vc = mock.Mock(spec=discord.VoiceClient, channel=ch)
        vc._connection = SimpleNamespace(dave_protocol_version=0)
        vc.is_playing.return_value = False
        st = voice.VoiceStreamer(SimpleNamespace(get_channel=lambda _id: ch), "", 128)
        st.channel_id, st.voice_client = 10, lambda: vc
        with mock.patch.object(voice, "find_device", lambda name: (0, "B2")), mock.patch.object(voice, "LineIn"):
            await st._ensure()
        options = dict(vc.play.call_args.kwargs)
        options.pop("after")
        self.assertEqual(options.pop("bitrate"), 128)
        return options

    async def test_music_is_never_encoded_as_voice(self):
        """Avec les réglages par défaut de discord.py, Opus passait en mode voix (« hybride »)."""
        options = await self.encoder_options()
        pcm = [tone(960, 960 * i) for i in range(50)]
        for bitrate in (64, 96, 128, 256, 512):
            encoder = discord.opus.Encoder(bitrate=bitrate, **options)
            configs = {encoder.encode(p, 960)[0] >> 3 for p in pcm}
            self.assertTrue(all(c >= 16 for c in configs), f"{bitrate} kbps : {configs}")  # 16 et plus : mode musique

    def test_a_freeze_makes_no_hole(self):
        """La capture se fige 480 ms, puis Windows rend d'un coup le son gardé : rien ne manque."""
        src = self.line_in()
        self.assertEqual(self.sd.RawInputStream.call_args.kwargs["latency"], 0.5)
        sent = 0

        def capture(frames: int) -> None:
            nonlocal sent
            for _ in range(frames):
                src._callback(tone(960, sent), 960, None, None)
                sent += 960

        capture(voice.TARGET_FRAMES)
        heard = []
        for i in range(100):
            if not 30 <= i < 54:
                capture(1)
            if i == 54:
                capture(24)
            heard.append(src.read())
        self.assertEqual((src.underruns, src.dropped, src.corrections), (0, 0, 0))
        self.assertEqual(b"".join(heard), tone(960 * 100))

    def test_a_frozen_sender_never_catches_up(self):
        """L'envoi se fige : pas de rafale ensuite (elle accélérait la musique), une simple pause.

        Le vrai lecteur de discord.py tourne sur une horloge fausse."""
        for freeze in (0.17, 0.964, 23.156):
            clock, sent = [100.0], []
            src = self.line_in()
            vc = mock.Mock(spec=discord.VoiceClient, timestamp=2**32 - 9600, client=None)
            vc.is_connected.return_value = True

            def send(data, *, encode, clock=clock, sent=sent, vc=vc, src=src):
                if len(sent) == 200:
                    return  # les 5 trames de silence que discord.py envoie en s'arrêtant
                sent.append((clock[0], vc.timestamp))
                vc.timestamp = (vc.timestamp + 960) % 2**32
                src._callback(tone(960), 960, None, None)
                if len(sent) == 50:
                    clock[0] += freeze
                    for _ in range(min(round(freeze / 0.02), 25)):  # ce que Windows a gardé
                        src._callback(tone(960), 960, None, None)
                if len(sent) == 200:
                    vc._player._end.set()

            vc.send_audio_packet.side_effect = send
            player = vc._player = discord.player.AudioPlayer(src, vc)
            src.client = vc
            fake = SimpleNamespace(
                perf_counter=lambda clock=clock: clock[0],
                sleep=lambda d, clock=clock: clock.__setitem__(0, clock[0] + d),
            )
            with (
                mock.patch.object(discord.player, "time", fake),
                mock.patch.object(voice.time, "perf_counter", fake.perf_counter),
                mock.patch.object(player, "_speak"),
                mock.patch.object(voice.log, "warning"),
            ):
                player.run()  # comme en vrai : la source est fermée à la fin
            self.assertIsNone(src.client)
            self.assertEqual(len(sent), 200)
            steps = [(b[0] - a[0], (b[1] - a[1]) % 2**32 / voice.RATE) for a, b in zip(sent, sent[1:])]
            short = [round(dt * 1000) for dt, _ in steps if dt < 0.019]
            self.assertLessEqual(len(short), 1, f"gel de {freeze} s : rafale {short}")
            # l'horodatage suit l'heure réelle à moins de deux paquets près, gel compris
            self.assertAlmostEqual(sum(dt for dt, _ in steps), sum(ts for _, ts in steps), delta=voice.LATE_MAX)
            self.assertEqual((src.dropped, src.underruns), (0, 0))
            # la réserve revient aussitôt à sa cible, sans longue compensation derrière
            self.assertAlmostEqual(len(src._buf) / voice.FRAME_BYTES, voice.TARGET_FRAMES, delta=2)
            self.assertEqual(src.corrections, 0)

    def test_clock_drift_does_not_click(self):
        """Un échantillon de plus ou de moins : la trame suit le signal étiré, sans saut."""
        for extra in (1, -1):
            n = 960 + extra
            out = array.array("h", voice.squeeze(tone(n)))
            self.assertEqual(len(out), 1920)
            for i in range(960):
                want = 12000 * math.sin(2 * math.pi * 1000 * i * (n - 1) / 959 / voice.RATE)
                self.assertAlmostEqual(out[2 * i], want, delta=30)
                self.assertAlmostEqual(out[2 * i + 1], -want, delta=30)

    def test_drift_is_absorbed(self):
        """Réserve trop pleine ou trop vide : une trame garde sa taille et consomme un échantillon de plus ou de moins."""
        for excess, used in ((10, 961), (-10, 959)):
            src = self.line_in()
            src._filling = False
            src._buf = bytearray(tone(960 * (voice.TARGET_FRAMES + excess)))
            src._avg = float(len(src._buf))
            before = len(src._buf)
            self.assertEqual(len(src.read()), voice.FRAME_BYTES)
            self.assertEqual(before - len(src._buf), used * voice.SAMPLE_BYTES)
            self.assertEqual(src.corrections, 1)


class Bot(DemoCase):
    async def test_com_error_becomes_a_clear_message(self):
        def boom():
            raise OSError("COM")

        with self.assertRaises(UIError):
            await self.bot.ui_call(boom, idle_wait=0)
        self.assertFalse(self.bot.ui_last[0])
        self.assertFalse(self.bot.core.ui_lock.locked())

    async def test_removed_while_being_added(self):
        """Retirée pendant ses ~10 s d'ajout : elle ne doit pas revenir, et sera sautée."""
        self.bot.ui.speed = 0.05
        req = self.req("Ondes courtes")
        task = asyncio.create_task(self.bot.approve(req))
        await until(lambda: self.bot.pushing is req)
        self.bot.remove_request(req, "test")
        await task
        self.assertEqual((req.status, req.skip_if_played), ("removed", True))

    async def test_history(self):
        self.bot.store.set("history", [])
        for i in range(60):
            self.bot._remember_track(SimpleNamespace(title=f"T{i}", artist="A", album=""), None)
        self.bot._remember_track(SimpleNamespace(title="T59", artist="A", album=""), None)
        hist = self.bot.store.get("history")
        self.assertEqual((len(hist), hist[-1]["t"], hist[-2]["t"]), (client.HISTORY_SIZE, "T59", "T58"))


class Broadcast(DemoCase):
    async def test_first_connection_is_retried(self):
        """Voicemeeter pas encore lancé à l'ouverture de session : la diffusion doit finir par partir."""
        tries, alerts = [], []

        async def start(channel_id):
            self.bot.streamer.channel_id = channel_id  # comme le vrai : noté avant l'échec
            tries.append(1)
            if len(tries) < 5:
                raise RuntimeError("périphérique introuvable")

        async def alert(text):
            alerts.append(text)

        self.bot.streamer.start, self.bot.alert_owner = start, alert
        with mock.patch.object(client, "STREAM_RETRY", 0.01):
            await asyncio.wait_for(self.bot._start_stream(10), 2)
        self.assertEqual((len(tries), len(alerts)), (5, 1))

    async def test_retry_stops_when_someone_stops_the_broadcast(self):
        async def start(channel_id):
            self.bot.streamer.channel_id = channel_id
            raise RuntimeError("non")

        self.bot.streamer.start = start
        with mock.patch.object(client, "STREAM_RETRY", 0.05):
            task = asyncio.create_task(self.bot._start_stream(10))
            await asyncio.sleep(0.02)
            await self.bot.stop_broadcast()
            await asyncio.wait_for(task, 2)


if __name__ == "__main__":
    unittest.main()
