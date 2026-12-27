"""Démo du panneau : une fausse radio, sans Discord ni Apple Music.

    python -m bot.panel.demo                  # ouvre la démo dans une fenêtre
    python -m bot.panel.demo --panne apple    # montre un problème : discord, apple, son ou retour

« discord » : Discord ne répond jamais. « retour » : il refuse les deux premières tentatives à chaque
activation, puis accepte.

Le vrai code du bot tourne (interrupteur, file des demandes, modes, favoris, station, panneau). Seuls sont
faux : Discord, Apple Music (avec ses lenteurs), le son, les fichiers et le catalogue. Rien n'est
lu dans .env, rien n'est écrit sur le disque. Le morceau « Capricieux » échoue toujours."""
from __future__ import annotations

import argparse
import asyncio
import logging
import math
import random
import struct
import sys
import time
import zlib
from types import SimpleNamespace

from ..applemusic_ui import PlaylistInfo, QueueEntry, UIError
from ..client import RadioBot
from ..config import Config
from ..core import Core
from ..journal import RECENT
from ..library import Track
from ..power import Power
from ..smtc import NowPlaying
from ..state import JsonStore
from ..textutil import norm
from .backend import Backend
from .server import PanelServer

log = logging.getLogger("bot.demo")

DEMO_PORT = 8791
OWNER = 1

# titre, artiste, album, durée. Tout est inventé.
SONGS = [
    ("Derniers phares", "Nora Vesper", "Périphérique", 251),
    ("Minuit moins le quart", "Les Néons Fatigués", "Insomnies, vol. 2", 198),
    ("Station-service", "Nora Vesper", "Périphérique", 224),
    ("Capricieux", "Le Sabotage", "Ne marche jamais", 187),
    ("Ondes courtes", "Radio Kaliningrad", "Brouillage", 312),
    ("Vestiaire", "Milo Sarrasin", "After", 203),
    ("Taxi jaune sous la pluie", "Les Néons Fatigués", "Insomnies, vol. 2", 266),
    ("4 h 12", "Hiver Digital", "Somnambules", 341),
    ("Grésil", "Hiver Digital", "Somnambules", 289),
    ("La gardienne du phare", "Ada Moreau", "Sel", 233),
    ("Bitume tiède", "Milo Sarrasin", "After", 176),
    ("Parking, niveau -3 (feat. Ada Moreau)", "Le Grand Sommeil", "Sous-sols", 257),
    ("Un titre vraiment beaucoup trop long pour tenir sur une seule ligne, même en plein écran (Remastered 2026)",
     "L'Orchestre symphonique des noctambules anonymes de Saint-Pierre-des-Corps", "Intégrale", 402),
    ("<img src=x onerror=alert(1)>", "<b>Injection</b> & Fils", "\"><script>alert(2)</script>", 180),
    ("Lampadaires", "Ada Moreau", "Sel", 215),
    ("Fréquence perdue", "Radio Kaliningrad", "Brouillage", 274),
]
CATALOG = [
    ("Phares dans le brouillard", "Côte Ouest", "Corniche", 239, False),
    ("Pleins phares", "DJ Rétroviseur", "Autoroute A6", 207, True),
    ("Les phares d'Ouessant", "Marée Basse", "Finistère", 318, False),
    ("Minuit passé", "Solène K.", "Veilleuse", 192, False),
    ("Nuit blanche", "Solène K.", "Veilleuse", 221, True),
    ("Pluie de novembre", "Côte Ouest", "Corniche", 284, False),
]
PLAYLISTS = [
    ("Nuit", None), ("Après minuit", "Nuit"), ("Route de nuit", "Nuit"), ("Insomnie douce", "Nuit"),
    ("Rap FR", None), ("Rock lourd", None), ("Dimanche soir", None), ("Titres récents", None),
    ("Les 25 plus écoutés", None), ("Électro lente", None), ("Vinyles de papa", None), ("Playlist en panne", None),
]


def cover_png(seed: str, size: int = 220) -> bytes:
    """Pochette abstraite, dessinée sans bibliothèque d'images."""
    rnd = random.Random(seed)
    hue = rnd.random()

    def rgb(h: float, s: float, v: float) -> tuple[float, float, float]:
        k = [abs((h * 6 + n) % 6 - 3) - 1 for n in (0, 4, 2)]
        return tuple(255 * v * (1 - s * (1 - min(1, max(0, x)))) for x in k)  # type: ignore[return-value]

    a, b, c = rgb(hue, 0.8, 0.22), rgb((hue + 0.06) % 1, 0.75, 0.95), rgb((hue + 0.5) % 1, 0.55, 0.9)
    cx, cy, r = rnd.uniform(0.3, 0.7), rnd.uniform(0.35, 0.65), rnd.uniform(0.18, 0.32)
    bands = rnd.randint(5, 11)
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        v = y / size
        for x in range(size):
            u = x / size
            d = math.hypot(u - cx, v - cy)
            if d < r:
                col, t = c if int(v * 60) % 4 or v < cy else a, 1 - d / r * 0.3
            else:
                col, t = b, max(0.0, 0.5 + 0.5 * math.sin((d - r) * bands * 6.283)) * (1 - v * 0.7) * 0.8
            rows += bytes(int(a[i] * (1 - t) + col[i] * t) for i in range(3))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    head = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(bytes(rows), 6)) + chunk(b"IEND", b"")


class MemoryStore(JsonStore):
    """Même interface que state.json, sans fichier."""

    def __init__(self, data: dict):
        self.data = data

    def save(self) -> None:
        pass


class FakePlayer:
    """Le faux Apple Music : une file, une position, un volume. Sert de media (SMTC) et d'ui."""

    def __init__(self, songs: list[Track], speed: float, broken: bool):
        self.songs, self.speed, self.broken = songs, speed, broken
        self.queue: list[Track] = []
        self.index = 0
        self.track = songs[0]
        self.playing = True
        self.offset, self.since = 71.0, time.monotonic()
        self.level = 0.62
        self._covers: dict[str, bytes] = {}

    # --- media (SMTC)
    def _position(self) -> float:
        return self.offset + (time.monotonic() - self.since if self.playing else 0)

    def _start(self, track: Track) -> None:
        self.track, self.offset, self.since, self.playing = track, 0.0, time.monotonic(), True

    def _advance(self) -> None:
        if self.queue:
            self._start(self.queue.pop(0))
            return
        self.index = (self.index + 1) % len(self.songs)
        self._start(self.songs[self.index])

    async def now_playing(self) -> NowPlaying | None:
        if self.broken:
            return None
        if self._position() >= self.track.duration:
            self._advance()
        t = self.track
        return NowPlaying(
            t.title, t.artist, t.album, self.playing, "playing" if self.playing else "paused",
            self._position(), t.duration, True,
        )

    async def thumbnail(self) -> bytes | None:
        if self.broken:
            return None
        album = self.track.album
        if album not in self._covers:
            self._covers[album] = await asyncio.to_thread(cover_png, album, 320)
        return self._covers[album]

    async def play(self) -> bool:
        await asyncio.sleep(0.3 * self.speed)
        if not self.playing and not self.broken:
            self.playing, self.since = True, time.monotonic()
        return not self.broken

    async def pause(self) -> bool:
        await asyncio.sleep(0.3 * self.speed)
        if self.playing and not self.broken:
            self.offset, self.playing = self._position(), False
        return not self.broken

    async def next(self) -> bool:
        await asyncio.sleep(0.4 * self.speed)
        if not self.broken:
            self._advance()
        return not self.broken

    # --- ui (UI Automation) : mêmes noms et mêmes paramètres que AppleMusicUI
    async def run(self, fn, *args):
        if self.broken:
            await asyncio.sleep(0.5 * self.speed)
            raise UIError("Fenêtre Apple Music introuvable (l'appli est-elle ouverte ?)")
        seconds, result = fn(*args)
        await asyncio.sleep(seconds * self.speed)
        return result() if callable(result) else result

    def list_playlists(self):
        out = [
            PlaylistInfo(n, f"demo-ePlaylist-{i}", f"{p} / {n}" if p else n, any(q == n for _, q in PLAYLISTS))
            for i, (n, p) in enumerate(PLAYLISTS)
        ]
        return 2.0, out

    def play_playlist(self, aid: str, shuffle: bool = False):
        def go():
            i = int(aid.rsplit("-", 1)[1])
            if PLAYLISTS[i][0] == "Playlist en panne":
                raise UIError("Playlist introuvable dans la barre latérale")
            order = self.songs[i % len(self.songs):] + self.songs[: i % len(self.songs)]
            if shuffle:
                order = random.sample(order, len(order))
            self.songs, self.index, self.queue = order, 0, []
            self._start(order[0])

        return 4.0, go

    def push_next(self, title: str, artist: str, album: str = "", hint: str = "", catalog: bool = False):
        def go():
            if title == "Capricieux":
                raise UIError("Apple Music n'a pas pris « Capricieux » dans sa file")
            self.queue.insert(0, Track("demo", title, artist, album, 200))

        return 7.0, go

    def search_catalog(self, query: str):
        words = norm(query).split()
        return 2.5, [(t, a, x) for t, a, al, _, x in CATALOG if all(w in norm(f"{t} {a} {al}") for w in words)]

    def create_station(self, title: str, artist: str):
        def go():
            random.shuffle(self.songs)
            self.index = 0
            self._start(self.songs[0])
            return "lcd"

        return 5.0, go

    def favorite_current(self, expected_title: str):
        return 1.5, "added"

    def volume(self, value: float | None = None):
        def go():
            if value is not None:
                self.level = value
            return self.level

        return 1.2, go

    def read_queue(self):
        rest = self.queue + self.songs[self.index + 1:]
        return 2.0, [QueueEntry(t.title, t.artist, t.album, f"{int(t.duration) // 60}:{int(t.duration) % 60:02d}") for t in rest]


class FakeStreamer:
    """La diffusion vocale, sans Discord : état, démarrage, arrêt et niveau du son."""

    def __init__(self, player: FakePlayer, silent: bool, down: bool = False):
        self.player, self.silent, self.down = player, silent, down
        self.channel_id: int | None = None
        self.last_error = ""
        self.source = self
        self.latency = 0.041

    @property
    def active(self) -> bool:
        return self.channel_id is not None

    @property
    def level(self) -> int:
        if self.silent or not self.player.playing or self.player.broken:
            return 0
        t = time.monotonic()
        return int(32768 * 10 ** ((-9 + 5 * math.sin(t * 1.7) + 3 * math.sin(t * 4.1)) / 20))

    @property
    def level_db(self) -> float:
        return 20 * math.log10(self.level / 32768) if self.level else -120.0

    def voice_client(self):
        return self if self.active else None

    def is_connected(self) -> bool:
        return not self.down

    @staticmethod
    def e2ee_ok(vc) -> bool:
        return True

    async def start(self, channel_id: int) -> None:
        await asyncio.sleep(2.0 * self.player.speed)
        self.channel_id = channel_id

    async def stop(self) -> None:
        await asyncio.sleep(0.6 * self.player.speed)
        self.channel_id = None


class DemoBot(RadioBot):
    """Le vrai bot, débranché : jamais connecté à Discord, jamais relié à Apple Music."""

    def __init__(self, speed: float = 1.0, fault: str = "", core: Core | None = None):
        config = Config(
            token="", guild_id=0, voice_channel_id=10, text_channel_id=0, dj_role_id=0, owner_id=OWNER,
            radio_account_id=None, dj_channel_id=None, request_mode="approve", max_pending_per_user=9,
            max_queue=25, show_apple_queue=False, announce_delete_previous=False, ui_idle_seconds=0,
            library_xml=None, library_dirs=(), stream_channel_id=10,
        )
        super().__init__(config, MemoryStore({}), core)
        self.speed, self.fault = speed, fault
        self.online = False  # le faux Discord
        self.room = SimpleNamespace(
            id=10, name="🎶 -radio", mention="#-radio", guild=SimpleNamespace(get_member=lambda _id: None)
        )
        if core is None:
            self._furnish(speed, fault)
        self.streamer = FakeStreamer(self.media, silent=fault == "son", down=fault == "discord")  # type: ignore[assignment]

    def _furnish(self, speed: float, fault: str) -> None:
        """Le décor, posé une seule fois : il survit aux bascules de l'interrupteur."""
        songs = [Track(f"demo{i}", t, a, al, d, path=f"demo:{al}") for i, (t, a, al, d) in enumerate(SONGS)]
        self.library.index(songs, "démo")
        self.library.load = lambda: time.sleep(1.0 * speed)  # type: ignore[method-assign]
        player = FakePlayer([s for s in songs if s.title != "Capricieux"], speed, broken=fault == "apple")
        self.media = self.ui = player
        self.core.refusals = 0  # type: ignore[attr-defined]  # tentatives ratées depuis le dernier succès

        async def no_link(text: str, timeout: float = 3.0):
            return None

        async def search(query: str, limit: int = 25, timeout: float = 2.0, fetch: int = 50):
            words = norm(query).split()
            out = [
                Track(f"ct:demo{i}", t, a, al, d, explicit=x)
                for i, (t, a, al, d, x) in enumerate(CATALOG) if all(w in norm(f"{t} {a} {al}") for w in words)
            ]
            self.catalog.tracks.update({t.id: t for t in out})
            return out[:limit]

        self.catalog.from_link = no_link  # type: ignore[method-assign]
        self.catalog.search = search  # type: ignore[method-assign]
        self._fill(songs)

    def _fill(self, songs: list[Track]) -> None:
        """Un peu de vie : demandes, favoris et historique déjà là à l'ouverture."""
        for i, who in ((9, "Luna"), (4, "gros_minet"), (3, "Sam <3"), (13, "xX_pirate_Xx")):
            r = self.jukebox.add(songs[i], 100 + i, who)
            r.created_at -= (14 - i) * 60
        now = time.time()
        past = [songs[i] for i in (12, 7, 10, 2, 14, 6, 1)]
        self.store.data["history"] = [
            {"t": t.title, "a": t.artist, "al": t.album, "ts": now - 240 * (len(past) - i), "by": "Luna" if i == 3 else ""}
            for i, t in enumerate(past)
        ]
        for i in (15, 4, 7, 0):
            self.favorites.add(OWNER, songs[i].title, songs[i].artist, songs[i].album)

    # --- Discord, en faux
    async def start(self, token: str, *, reconnect: bool = True) -> None:
        await asyncio.sleep(2.0 * self.speed)
        if self.fault == "discord" or self.fault == "retour" and self.core.refusals < 2:  # type: ignore[attr-defined]
            self.core.refusals += 1  # type: ignore[attr-defined]
            raise OSError("(démo) réseau coupé")
        self.core.refusals = 0  # type: ignore[attr-defined]
        await self.go_online()
        while not self.is_closed():
            await asyncio.sleep(0.05)

    async def go_online(self) -> None:
        self.online = True
        await self.on_ready()

    async def close(self) -> None:
        self.online = False
        await asyncio.sleep(0.5 * self.speed)
        await super().close()

    @property
    def latency(self) -> float:
        return 0.043

    def is_ready(self) -> bool:
        return self.online

    @property
    def guild(self):
        return SimpleNamespace(
            get_member=lambda _id: SimpleNamespace(display_name="Victor"), voice_client=None
        )

    def voice_channel(self):
        return self.room if self.online else None

    def text_channel(self):
        return None

    def get_channel(self, _id: int, /):
        return self.room

    def listeners(self) -> list:
        return [None] * 7 if self.online and self.streamer.active else []

    async def notify_djs(self, req, failure: str = "") -> None:
        log.info("(démo) message aux DJ pour la demande #%d", req.id)

    async def alert_owner(self, text: str) -> None:
        log.info("(démo) message au propriétaire")


class DemoBackend(Backend):
    demo = True

    def __init__(self, bot: DemoBot, power: Power | None = None):
        super().__init__(bot, power)
        self.art.reader = lambda track: cover_png(track.album, 96)

    def window_state(self) -> str:
        return "closed" if self.bot.fault == "apple" else "open"  # type: ignore[attr-defined]


async def serve(port: int = DEMO_PORT, speed: float = 1.0, fault: str = "", window: bool = True) -> None:
    power = Power(lambda core: DemoBot(speed, fault, core), "", first_retry=max(0.1, 5.0 * speed))
    bot = power.bot
    try:
        panel = PanelServer(bot, port, DemoBackend(bot, power))
        await asyncio.gather(bot.media.thumbnail(), *(panel.backend.art.get(t) for t in bot.library.tracks))
        await power.open()
        try:
            await panel.start()
        except OSError:
            print(f"Le port {port} est déjà pris : une démo est-elle déjà ouverte ? (sinon : --port 8792)")
            return
        if fault:
            log.warning("démo d'une panne : %s", fault)
        print(f"Démo du panneau : {panel.url}   (Ctrl+C pour arrêter)")
        if window:
            from .window import open_window

            open_window(panel.url)
        try:
            await asyncio.Event().wait()
        finally:
            await panel.stop()
    finally:
        await power.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="Démo du panneau : fausse radio, sans Discord ni Apple Music")
    ap.add_argument("--port", type=int, default=DEMO_PORT)
    ap.add_argument("--panne", choices=("discord", "apple", "son", "retour"), default="")
    ap.add_argument("--vitesse", type=float, default=1.0, help="0.1 = attentes dix fois plus courtes")
    ap.add_argument("--sans-fenetre", action="store_true", help="n'ouvre pas la fenêtre")
    args = ap.parse_args()
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger().addHandler(RECENT)
    try:
        asyncio.run(serve(args.port, args.vitesse, args.panne, not args.sans_fenetre))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
