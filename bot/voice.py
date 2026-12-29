"""Diffusion directe (optionnelle) : le bot rejoint un salon vocal et y envoie la sortie
« Voicemeeter Out B2 », celle que le compte RADIO CREEP utilise comme micro dans Chrome.

Le routage audio ne change pas (Apple Music → AUX → B2) : le bot devient simplement un
auditeur de plus de B2, en capture partagée (Chrome peut continuer à l'utiliser en même
temps). Activée par /diffusion (DJ) ou STREAM_CHANNEL_ID dans .env.

Le bot se reconnecte tout seul (coupure réseau, redémarrage, déconnexion par un modo)."""
from __future__ import annotations

import array
import asyncio
import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import discord

if TYPE_CHECKING:
    from .client import RadioBot

log = logging.getLogger(__name__)

RATE = 48000  # Discord : 48 kHz stéréo 16 bits, trames de 20 ms
FRAME_BYTES = 3840
SAMPLE_BYTES = 4  # un échantillon stéréo 16 bits
# Réserve (« jitter buffer ») entre la capture et l'envoi à Discord. Une radio n'a pas besoin
# de faible latence : on garde une bonne marge pour encaisser les à-coups (bot occupé un
# instant, envoi qui rattrape son retard) sans trou dans le son. Sur 13 gels de la capture notés
# du 2026-11-06 au 2026-12-28, 500 ms en couvrent 10 ; 120 ms n'en couvraient aucun.
TARGET_FRAMES = 25  # 500 ms visés
# Tampon de Windows, en amont du bot. Il garde le son pendant un gel, sans ajouter de retard.
# Par défaut il fait 40 ms : au-delà, le son était perdu (mesuré : 361 ms perdues pour un gel
# de 150 ms puis un de 300 ms ; aucune perte avec 500 ms).
CAPTURE_BUFFER = 0.5
# 2 s : garde-fou. Au-delà, retour brutal à la cible (cas exceptionnel).
MAX_FRAMES = 100
STALL_WARN = 0.150  # un trou plus long dans la capture ou l'envoi est noté dans le log
DRIFT_MARGIN = 2 * FRAME_BYTES  # écart toléré avant de compenser la dérive d'horloge
# Retard d'envoi (s) au-delà duquel on saute les paquets manqués au lieu de les rattraper d'un coup
# (voir LineIn._skip_late). En dessous, le tampon de l'auditeur absorbe le rattrapage.
LATE_MAX = 0.040
STATS_EVERY = 4  # bilan dans les logs tous les 4 passages du superviseur (~1 min)
SUPERVISE_EVERY = 15.0
# Réglages Opus de la diffusion. expected_packet_loss doit rester sous 9 % : au-delà (15 % par
# défaut dans discord.py), Opus passe en mode voix (« hybride ») pour glisser une copie de secours
# dans les paquets, et la musique est abîmée au-dessus de 1 kHz, quel que soit le débit.
ENCODER = {"signal_type": "music", "expected_packet_loss": 0.05}
E2EE_GRACE = 20.0  # chiffrement de bout en bout (DAVE) pas prêt au-delà : on se reconnecte


class StreamError(Exception):
    pass


# PortAudio (sounddevice) initialise COM dans le thread qui l'appelle. Dans le thread de la
# boucle asyncio, ça bloque ensuite les appels WinRT (pochette SMTC : annonces et /now figés).
# Tout ce qui touche à PortAudio passe donc par ce thread dédié, y compris l'import.
_AUDIO = ThreadPoolExecutor(max_workers=1, thread_name_prefix="audio")
# Le volume du mélangeur Windows passe par COM en mode multithread : thread à part, pour ne
# gêner ni PortAudio ni WinRT.
_MIXER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mixer")


def _raise_priority() -> None:
    """Priorité « supérieure à la normale » : un jeu ou une appli gourmande ne doit pas
    priver la diffusion de processeur (sinon le son hache)."""
    try:
        import ctypes
        from ctypes import wintypes

        # Types explicites : sans eux, le pseudo-handle du processus est tronqué en 64 bits et
        # Windows répond « handle invalide » (erreur 6). Instance à part, pour ne pas toucher à
        # ctypes.windll, partagé avec le reste du processus.
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.SetPriorityClass.restype = wintypes.BOOL
        if k32.SetPriorityClass(k32.GetCurrentProcess(), 0x00008000):  # ABOVE_NORMAL_PRIORITY_CLASS
            log.info("priorité du processus : supérieure à la normale")
        else:
            log.warning("priorité du processus non modifiée (erreur Windows %d)", ctypes.get_last_error())
    except Exception:
        log.warning("priorité du processus non modifiée", exc_info=True)


async def in_audio_thread(fn, *args):
    return await asyncio.get_running_loop().run_in_executor(_AUDIO, fn, *args)


def find_device(name: str) -> tuple[int, str]:
    """Périphérique d'enregistrement dont le nom contient `name` (WASAPI de préférence)."""
    import sounddevice as sd

    apis = sd.query_hostapis()
    order = {"Windows WASAPI": 0, "Windows DirectSound": 1, "MME": 2}
    found = []
    for i, d in enumerate(sd.query_devices()):
        api = apis[d["hostapi"]]["name"]
        if d["max_input_channels"] >= 2 and name.lower() in d["name"].lower() and api in order:
            found.append((order[api], i, f"{d['name']} ({api})"))
    if not found:
        raise StreamError(f"aucun périphérique d'enregistrement « {name} » (Voicemeeter est-il lancé ?)")
    found.sort()
    return found[0][1], found[0][2]


def squeeze(chunk: bytes) -> bytes:
    """Une trame de 20 ms à partir d'un échantillon stéréo de plus ou de moins.

    Le décalage est étalé sur toute la trame (fondu entre le signal et le même décalé d'un
    échantillon) : couper ou répéter un échantillon d'un coup fait un petit clic."""
    a = array.array("h", chunk)
    n = FRAME_BYTES // SAMPLE_BYTES
    step = len(a) // 2 - n  # +1 : un échantillon de trop, -1 : un de moins
    out = array.array("h", bytes(FRAME_BYTES))
    for i in range(n):
        # position lue : du premier au dernier échantillon reçu
        num = i * (n - 1 + step)
        j, frac = divmod(num, n - 1)
        k = min(j + 1, n - 1 + step)
        for c in (0, 1):
            x = a[2 * j + c]
            out[2 * i + c] = x + round((a[2 * k + c] - x) * frac / (n - 1))
    return out.tobytes()


class LineIn(discord.AudioSource):
    """Source audio PCM lue en continu sur un périphérique d'enregistrement.

    L'horloge de la carte son (Voicemeeter) et celle qui cadence l'envoi à Discord ne
    tournent jamais exactement à la même vitesse (mesuré : ~70 millionièmes). Plutôt que de
    couper des morceaux ou d'insérer des silences quand la réserve déborde ou se vide, on
    consomme UN échantillon de plus ou de moins par trame de 20 ms tant que la réserve moyenne
    s'écarte de sa cible (voir squeeze) : ça compense jusqu'à 0,1 % de dérive."""

    def __init__(self, device: int):
        import sounddevice as sd

        self.client: discord.VoiceClient | None = None  # posé avant la lecture (voir _skip_late)
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._filling = True
        self._avg = float(TARGET_FRAMES * FRAME_BYTES)  # réserve moyenne (octets)
        self.underruns = 0
        self.dropped = 0  # débordements (retour brutal à la cible)
        self.corrections = 0
        self.skipped = 0  # paquets sautés après un gel de l'envoi
        self._debt = 0  # son (octets) encore à sauter pour rester dans le direct
        self._debt_until = 0.0
        self._win_min = 1 << 30
        self._win_max = 0
        self._last_cb = self._last_read = 0.0
        self._gap_cb = self._gap_read = 0.0  # plus longs trous (s) entre deux captures / deux lectures
        self.level = 0  # crête de la dernière seconde (0 à 32767)
        self._peak = 0
        self._blocks = 0
        self._stream = sd.RawInputStream(
            device=device, samplerate=RATE, channels=2, dtype="int16", blocksize=960,
            latency=CAPTURE_BUFFER, callback=self._callback,
        )
        self._stream.start()

    def _callback(self, indata, frames, time_info, status) -> None:
        now = time.perf_counter()
        if self._last_cb:
            gap = now - self._last_cb
            self._gap_cb = max(self._gap_cb, gap)
            if gap > STALL_WARN:
                log.warning("diffusion : la capture s'est figée %.0f ms", gap * 1000)
        self._last_cb = now
        data = bytes(indata)
        a = array.array("h", data)[::16]  # sous-échantillonné : estimation de crête bon marché
        self._peak = max(self._peak, max(a, default=0), -min(a, default=0))
        self._blocks += 1
        if self._blocks >= 50:
            self.level, self._peak, self._blocks = self._peak, 0, 0
        with self._lock:
            self._buf += data
            if len(self._buf) > MAX_FRAMES * FRAME_BYTES:
                cut = len(self._buf) - TARGET_FRAMES * FRAME_BYTES
                cut -= cut % SAMPLE_BYTES
                del self._buf[:cut]
                self.dropped += 1

    def read(self) -> bytes:
        # Ne jamais renvoyer b"" : discord.py arrêterait la lecture. Silence en cas de manque.
        now = time.perf_counter()
        if self._last_read:
            gap = now - self._last_read
            self._gap_read = max(self._gap_read, gap)
            if gap > STALL_WARN:
                log.warning("diffusion : l'envoi à Discord s'est figé %.0f ms", gap * 1000)
        self._last_read = now
        self._skip_late(now)
        with self._lock:
            if self._debt:
                self._drop_missed(now)
            depth = len(self._buf)
            if not self._filling:
                self._win_min = min(self._win_min, depth)
            self._win_max = max(self._win_max, depth)
            if self._filling:
                if depth < TARGET_FRAMES * FRAME_BYTES:
                    return b"\x00" * FRAME_BYTES
                self._filling = False
                self._avg = float(depth)
            if depth < FRAME_BYTES:
                self.underruns += 1
                self._filling = True  # on reconstitue la réserve avant de reprendre
                return b"\x00" * FRAME_BYTES
            self._avg += (depth - self._avg) * 0.005  # moyenne glissante (~4 s)
            target = TARGET_FRAMES * FRAME_BYTES
            if self._avg > target + DRIFT_MARGIN and depth >= FRAME_BYTES + SAMPLE_BYTES:
                # capture plus rapide que l'envoi : on consomme un échantillon de plus
                size = FRAME_BYTES + SAMPLE_BYTES
            elif self._avg < target - DRIFT_MARGIN:
                # capture plus lente : on consomme un échantillon de moins
                size = FRAME_BYTES - SAMPLE_BYTES
            else:
                size = FRAME_BYTES
            out = bytes(self._buf[:size])
            del self._buf[:size]
            if size != FRAME_BYTES:
                self.corrections += 1
        return out if size == FRAME_BYTES else squeeze(out)

    def _skip_late(self, now: float) -> None:
        """Après un gel de l'envoi, reprend à la cadence normale au lieu de tout rattraper.

        discord.py envoie d'un coup tous les paquets en retard. Chez l'auditeur, ils s'empilent, et
        Discord joue plus vite pour revenir au direct : la musique accélère puis ralentit (mesuré avec
        le récepteur de Chromium : jusqu'à +55 % pendant 3,6 s après un gel de 964 ms). On avance donc
        l'horloge du lecteur et l'horodatage des paquets du temps perdu, comme après un silence, et
        on saute le son correspondant : l'auditeur entend un blanc, puis la musique en mesure.

        Appelé par read(), donc dans le thread du lecteur, juste avant l'envoi du paquet."""
        vc = self.client
        player = vc._player if vc is not None else None  # discord.py 2.7 : non exposé publiquement
        if player is None or player.source is not self:
            return
        late = now - (player._start + player.DELAY * (player.loops + 1))
        if late < LATE_MAX:
            return
        n = int(late / player.DELAY)
        player.loops += n
        vc.timestamp = (vc.timestamp + n * discord.opus.Encoder.SAMPLES_PER_FRAME) % (1 << 32)
        self.skipped += n
        self._debt, self._debt_until = n * FRAME_BYTES, now + 0.5

    def _drop_missed(self, now: float) -> None:
        """Saute le son capté pendant un gel de l'envoi, sans descendre sous la réserve visée.

        Étalé sur une demi-seconde au plus : Windows rend le son du gel avec un peu de retard."""
        cut = min(self._debt, len(self._buf) - TARGET_FRAMES * FRAME_BYTES)
        if cut > 0:
            cut -= cut % SAMPLE_BYTES
            del self._buf[:cut]
            self._debt -= cut
        if now > self._debt_until:
            self._debt = 0

    def window_stats(self) -> str:
        """Bilan depuis le dernier appel (réserve en ms), puis remise à zéro de la fenêtre."""
        with self._lock:
            ms = lambda b: b / (FRAME_BYTES / 20)  # noqa: E731
            lo = ms(self._win_min) if self._win_min < (1 << 30) else 0
            text = (
                f"réserve {ms(self._avg):.0f} ms (min {lo:.0f}, max {ms(self._win_max):.0f}) · "
                f"manques {self.underruns} · débordements {self.dropped} · corrections {self.corrections} · "
                f"sautés {self.skipped} · "
                f"plus long trou capture {self._gap_cb * 1000:.0f} ms, envoi {self._gap_read * 1000:.0f} ms"
            )
            self._win_min, self._win_max = 1 << 30, 0
            self._gap_cb = self._gap_read = 0.0
        return text

    def is_opus(self) -> bool:
        return False

    @property
    def level_db(self) -> float:
        return 20 * math.log10(self.level / 32768) if self.level > 0 else -120.0

    def cleanup(self) -> None:
        # appelé depuis le thread du lecteur discord.py : on ferme dans le thread audio
        self.client = None  # sinon source et connexion se retiennent l'une l'autre en mémoire
        if getattr(self, "_closed", False) or not hasattr(self, "_stream"):
            return
        self._closed = True
        try:
            _AUDIO.submit(self._close)
        except RuntimeError:  # arrêt de Python en cours
            self._close()

    def _close(self) -> None:
        try:
            self._stream.stop()
            self._stream.close()
        except Exception:
            pass


class VoiceStreamer:
    def __init__(self, bot: RadioBot, device_name: str, bitrate: int):
        self.bot = bot
        self.device_name = device_name
        self.bitrate = bitrate
        self.channel_id: int | None = None
        self.device_label = ""
        self.source: LineIn | None = None
        self.last_error = ""
        self.failures = 0
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._e2ee_bad_since: float | None = None

    @property
    def active(self) -> bool:
        return self.channel_id is not None

    def voice_client(self) -> discord.VoiceClient | None:
        g = self.bot.guild
        vc = g.voice_client if g else None
        return vc if isinstance(vc, discord.VoiceClient) else None

    async def start(self, channel_id: int) -> None:
        """Rejoint le salon et diffuse. Lève StreamError si c'est impossible tout de suite."""
        _raise_priority()
        self.channel_id = channel_id
        self.failures = 0
        await self._ensure()
        await self._keep_full_volume()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._supervise())

    async def _keep_full_volume(self) -> None:
        """Remet le volume du bot à 100 dans le mélangeur Windows (voir session_volume)."""
        from .session_volume import force_full_volume

        try:
            fixed = await asyncio.get_running_loop().run_in_executor(_MIXER, force_full_volume)
            if fixed:
                log.info("mélangeur Windows : %s", ", ".join(fixed))
            self._mixer_warned = False
        except Exception:
            if not getattr(self, "_mixer_warned", False):  # une fois, pas toutes les 15 s
                log.warning("volume du bot dans le mélangeur Windows non vérifié", exc_info=True)
                self._mixer_warned = True

    async def stop(self) -> None:
        self.channel_id = None
        if self._task is not None:
            self._task.cancel()
            self._task = None
        vc = self.voice_client()
        if vc is not None:
            vc.stop()
            await vc.disconnect(force=True)

    async def _supervise(self) -> None:
        n = 0
        while self.channel_id is not None:
            await asyncio.sleep(SUPERVISE_EVERY)
            n += 1
            if n % STATS_EVERY == 0 and self.source is not None:
                log.info("diffusion : %s", self.source.window_stats())
            try:
                await self._ensure()
                self.failures = 0
            except Exception as e:
                self.failures += 1
                self.last_error = str(e)
                log.warning("diffusion : %s (échec %d)", e, self.failures)
                if self.failures == 3:
                    await self.bot.alert_owner(f"🔇 La diffusion du bot n'arrive pas à reprendre : {e}")
            await self._keep_full_volume()

    async def _ensure(self) -> None:
        async with self._lock:
            if self.channel_id is None:
                return
            ch = self.bot.get_channel(self.channel_id)
            if not isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
                raise StreamError(f"salon vocal {self.channel_id} introuvable")
            me = ch.guild.me
            perms = ch.permissions_for(me)
            if not (perms.connect and perms.speak):
                raise StreamError(f"il manque au bot les permissions « Se connecter » et « Parler » dans {ch.name}")
            vc = self.voice_client()
            if vc is None or not vc.is_connected():
                if vc is not None:
                    await vc.disconnect(force=True)
                log.info("diffusion : connexion à %s", ch.name)
                vc = await ch.connect(self_deaf=True, reconnect=True, timeout=30)
            elif vc.channel is None or vc.channel.id != ch.id:
                # Pas de move_to : après un déplacement, la voix ne se rétablit pas toujours
                # (son muet alors que la connexion semble OK). On repart d'une connexion neuve.
                log.info("diffusion : changement de salon → %s", ch.name)
                vc.stop()
                await vc.disconnect(force=True)
                await asyncio.sleep(1.0)
                vc = await ch.connect(self_deaf=True, reconnect=True, timeout=30)
            if not self.e2ee_ok(vc) and not self._alone(ch):
                # Sans chiffrement prêt, discord.py envoie le son en clair : les clients le jettent
                # (le bot « parle » mais personne ne l'entend). On repart d'une connexion neuve.
                now = asyncio.get_running_loop().time()
                if self._e2ee_bad_since is None:
                    self._e2ee_bad_since = now
                elif now - self._e2ee_bad_since > E2EE_GRACE:
                    log.warning("diffusion : chiffrement vocal pas prêt, reconnexion")
                    self._e2ee_bad_since = None
                    vc.stop()
                    await vc.disconnect(force=True)
                    await asyncio.sleep(1.0)
                    vc = await ch.connect(self_deaf=True, reconnect=True, timeout=30)
            else:
                self._e2ee_bad_since = None
            if not vc.is_playing():
                device, self.device_label = await in_audio_thread(find_device, self.device_name)
                self.source = await in_audio_thread(LineIn, device)
                self.source.client = vc
                vc.play(self.source, bitrate=self.bitrate, after=self._after, **ENCODER)
                log.info("diffusion : %s → %s (%d kbps)", self.device_label, ch.name, self.bitrate)
            self.last_error = ""

    @staticmethod
    def e2ee_ok(vc: discord.VoiceClient) -> bool:
        st = vc._connection  # discord.py 2.7 : état DAVE non exposé publiquement
        return getattr(st, "dave_protocol_version", 0) == 0 or bool(getattr(st, "can_encrypt", True))

    @staticmethod
    def _alone(ch: discord.VoiceChannel | discord.StageChannel) -> bool:
        """Personne d'autre dans le salon. Discord ne négocie alors aucun chiffrement (il faut être
        deux) : c'est normal, et se reconnecter n'y change rien (731 fois pour rien entre le
        2026-11-06 et le 2026-12-26). Il se met en place quand quelqu'un arrive."""
        return not any(uid != ch.guild.me.id for uid in ch.voice_states)

    def _after(self, error: Exception | None) -> None:
        if error:
            log.warning("diffusion interrompue : %s", error)
            self.last_error = str(error)

    def status(self) -> str:
        if self.channel_id is None:
            return "arrêtée"
        vc = self.voice_client()
        ch = self.bot.get_channel(self.channel_id)
        where = getattr(ch, "mention", str(self.channel_id))
        if vc is None or not vc.is_connected():
            return f"en cours de connexion à {where}" + (f" ({self.last_error})" if self.last_error else "")
        s = self.source
        extra = ""
        if s:
            lvl = "silence !" if s.level < 30 else f"{s.level_db:.0f} dB"
            extra = (
                f" · son capté {lvl} · manques {s.underruns} · débordements {s.dropped}"
                f" · corrections de dérive {s.corrections}"
            )
        ping = f" · ping {vc.latency * 1000:.0f} ms" if vc.latency != float("inf") else ""
        if self.e2ee_ok(vc):
            ping += " · chiffrement OK"
        elif self._alone(vc.channel):
            ping += " · personne dans le salon"
        else:
            ping += " · ⚠️ chiffrement pas prêt (personne n'entend, reconnexion auto)"
        return f"en direct dans {where} · {self.device_label} · {self.bitrate} kbps{ping}{extra}"
