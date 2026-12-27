"""Ce que le panneau affiche et ce qu'il peut faire, à partir du bot.

Rien n'est réécrit ici : chaque action appelle la même fonction que la commande Discord
équivalente, donc passe par les mêmes verrous (une seule opération à la fois dans Apple Music).
Le panneau est utilisé par le propriétaire de la radio : il a les droits d'un DJ."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from collections import deque
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from ..applemusic_ui import UIError, window_state
from ..catalog import is_apple_link
from ..config import REQUEST_MODES
from ..favorites import track_key
from ..journal import RECENT, redact
from ..jukebox import Request, RequestError
from ..library import Track
from ..power import OFF, ON, RETRY, STARTING, STOPPING, PowerError
from ..smtc import NowPlaying
from .artwork import ArtCache, image_type, remote_artwork

if TYPE_CHECKING:
    from ..client import RadioBot
    from ..power import Power

log = logging.getLogger(__name__)

SEARCH_LIMIT = 40
MAX_QUERY = 200
CONFIRM_SECONDS = 4.0  # temps laissé à Apple Music pour montrer l'effet de lecture/pause/suivant
SILENCE_LEVEL = 30  # même seuil que /diffusion état

UI_LABELS = {
    "list_playlists": "lecture des playlists",
    "play_playlist": "lancement d'une playlist",
    "push_next": "ajout d'un morceau",
    "search_catalog": "recherche",
    "search_library_full": "recherche",
    "create_station": "lancement d'une station",
    "favorite_current": "ajout aux favoris",
    "volume": "volume",
    "read_queue": "lecture de la file",
}


# Ce qui passe par Discord ou par la file des demandes : grisé tant que le bot n'est pas en ligne
# (même liste dans app.js). La lecture, le volume, les playlists et la recherche marchent sans lui.
NEEDS_BOT = {"request", "accept", "done", "reject", "remove", "stream_start", "stream_stop"}


class ActionError(Exception):
    """L'action a échoué ; le message est affiché tel quel. `data` part avec la réponse."""

    def __init__(self, text: str, data: Any = None):
        super().__init__(text)
        self.data = data


class BadRequest(Exception):
    """Demande mal formée (ne devrait pas venir de la page)."""


class Busy(Exception):
    """La même action est déjà en cours."""


# ------------------------------------------------------------ lecture des paramètres
def _int(p: dict, name: str, lo: int, hi: int) -> int:
    v = p.get(name)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise BadRequest(f"{name} invalide")
    return v


def _str(p: dict, name: str, size: int = 200) -> str:
    v = p.get(name)
    if not isinstance(v, str) or not v.strip() or len(v) > size:
        raise BadRequest(f"{name} invalide")
    return v.strip()


def _bool(p: dict, name: str) -> bool:
    v = p.get(name, False)
    if not isinstance(v, bool):
        raise BadRequest(f"{name} invalide")
    return v


def operation_key(action: str, p: dict) -> str:
    """Même règle que keyOf() dans app.js : c'est ainsi que la page retrouve le bouton concerné."""
    arg = p.get("id", p.get("aid", p.get("key", "")))
    return f"{action}:{arg}" + (":s" if p.get("shuffle") else "")


class Backend:
    demo = False

    def __init__(self, bot: RadioBot, power: Power | None = None):
        self.bot = bot
        self.power = power
        if power is not None:
            power.on_swap = lambda new: setattr(self, "bot", new)
        self.art = ArtCache()
        self.ops: deque[dict] = deque(maxlen=12)
        self._running: dict[str, dict] = {}
        self._tasks: set[asyncio.Task] = set()
        self._op_id = 0
        self._fresh: tuple[NowPlaying | None, float] | None = None  # lecture faite par une action
        self.cover: bytes | None = None
        self.cover_id = ""
        self._cover_key: tuple | None = None
        self._cover_since = self._cover_read = 0.0
        self._cover_task: asyncio.Task | None = None
        # nom → (libellé affiché, fonction)
        self.actions: dict[str, tuple[Callable[[dict], str], Callable[[dict], Awaitable[Any]]]] = {
            "play": (lambda p: "Lecture", self.play),
            "pause": (lambda p: "Pause", self.pause),
            "next": (lambda p: "Morceau suivant", self.next),
            "volume": (lambda p: "Volume" if p.get("value") is None else f"Volume à {p['value']} %", self.volume),
            "search": (lambda p: "Recherche", self.search),
            "request": (lambda p: f"Ajout de « {self._title_of(p)} »", self.request),
            "accept": (lambda p: f"Ajout de « {self._title_of_request(p)} »", self.accept),
            "done": (lambda p: f"« {self._title_of_request(p)} » ajouté à la main", self.done),
            "reject": (lambda p: f"Refus de « {self._title_of_request(p)} »", self.reject),
            "remove": (lambda p: f"Retrait de « {self._title_of_request(p)} »", self.remove),
            "mode": (lambda p: "Mode des demandes", self.mode),
            "playlist": (lambda p: f"Playlist « {self._playlist_name(p)} »", self.playlist),
            "favorite": (lambda p: "Ajout aux favoris", self.favorite),
            "unfavorite": (lambda p: "Retrait des favoris", self.unfavorite),
            "station": (lambda p: "Station", self.station),
            "station_auto": (lambda p: "Station automatique", self.station_auto),
            "stream_start": (lambda p: "Démarrage de la diffusion", self.stream_start),
            "stream_stop": (lambda p: "Arrêt de la diffusion", self.stream_stop),
            "apple_queue": (lambda p: "Lecture de la file Apple Music", self.apple_queue),
            "reload": (lambda p: "Rechargement", self.reload),
            "power": (lambda p: "Activation du bot" if p.get("on") else "Désactivation du bot", self.switch),
        }

    # ------------------------------------------------------------ exécution
    async def run(self, action: str, params: dict) -> dict:
        """Lance une action et attend son résultat. Elle va au bout même si la page se ferme."""
        if action not in self.actions:
            raise BadRequest("action inconnue")
        label, fn = self.actions[action]
        key = operation_key(action, params)
        if key in self._running:
            raise Busy("C'est déjà en cours.")
        self._op_id += 1
        op = {
            "id": self._op_id, "key": key, "label": label(params), "status": "running",
            "message": "", "started": time.time(), "ended": None,
        }
        self._running[key] = op
        self.ops.append(op)
        task = asyncio.create_task(self._execute(op, fn, params))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return await asyncio.shield(task)

    async def _execute(self, op: dict, fn: Callable[[dict], Awaitable[Any]], params: dict) -> dict:
        data = None
        try:
            if op["key"].partition(":")[0] in NEEDS_BOT and self._phase() != ON:
                raise ActionError(
                    "Le bot n'est pas encore connecté à Discord." if self._power()["enabled"]
                    else "Le bot est désactivé : réactive-le d'abord."
                )
            res = await fn(params)
            op["message"], data = res if isinstance(res, tuple) else (res, None)
            op["status"] = "ok"
        except BadRequest:
            op["status"], op["message"] = "error", "demande invalide"
            self.ops.remove(op)
            raise
        except (ActionError, PowerError, RequestError, UIError) as e:
            op["status"], op["message"] = "error", redact(str(e))
            data = getattr(e, "data", None)
        except asyncio.TimeoutError:
            op["status"], op["message"] = "error", "Apple Music n'a pas répondu à temps."
        except Exception as e:
            log.exception("panneau : %s", op["key"].partition(":")[0])
            op["status"], op["message"] = "error", f"Erreur inattendue ({type(e).__name__}), voir logs\\bot.log."
        finally:
            op["ended"] = time.time()
            self._running.pop(op["key"], None)
        if op["status"] == "ok":
            log.info("panneau : %s", op["label"])
        else:
            log.warning("panneau : %s : %s", op["label"], op["message"])
        return {"ok": op["status"] == "ok", "op": op["id"], "message": op["message"], "data": data}

    def _who(self) -> str:
        """Nom montré sur Discord pour ce qui est décidé depuis le panneau."""
        guild, owner = self.bot.guild, self.bot.config.owner_id
        m = guild.get_member(owner) if guild and owner else None
        return m.display_name if m else "la régie"

    # ------------------------------------------------------------ interrupteur
    def _power(self) -> dict:
        if self.power is None:
            return {"enabled": True, "phase": ON, "problem": "", "retry_in": None}
        return self.power.status()

    def _phase(self) -> str:
        return self._power()["phase"]

    async def switch(self, p: dict) -> str:
        """Active ou désactive le bot. S'il y a des auditeurs, la page doit avoir demandé confirmation."""
        if self.power is None:
            raise ActionError("L'interrupteur n'est pas disponible ici.")
        if "on" not in p:
            raise BadRequest("on invalide")
        on, confirmed = _bool(p, "on"), _bool(p, "confirmed")
        if on:
            await self.power.enable()
            return "Bot activé." + (" La diffusion reprend." if self.bot.stream_target() else "")
        listeners = self._safe(self._listeners, None) or 0
        if listeners and not confirmed:
            many = "s" if listeners > 1 else ""
            raise ActionError(f"{listeners} auditeur{many} dans le salon : confirme d'abord.", {"confirm": listeners})
        await self.power.disable()
        return "Bot désactivé. Apple Music continue."

    # ------------------------------------------------------------ lecture
    def _note(self, np: NowPlaying | None) -> None:
        self._fresh = (np, time.monotonic())

    def current(self) -> tuple[NowPlaying | None, float]:
        """Dernière lecture connue du morceau en cours, et son heure (monotonic)."""
        if self._fresh and self._fresh[1] > self.bot.now_at:
            return self._fresh
        return self.bot.now, self.bot.now_at

    async def _confirm(self, test: Callable[[NowPlaying | None], bool]) -> bool:
        end = time.monotonic() + CONFIRM_SECONDS
        while True:
            np = await self.bot.media.now_playing()
            if test(np):
                self._note(np)
                return True
            if time.monotonic() > end:
                return False
            await asyncio.sleep(0.3)

    async def _settled(self) -> NowPlaying | None:
        """Morceau en cours, une fois que le bot l'a vu aussi. Sa boucle passe toutes les 2 s :
        juste après « suivant », bot.now désigne encore le morceau d'avant."""
        np = await self.bot.media.now_playing()
        end = time.monotonic() + CONFIRM_SECONDS
        while np is not None and (self.bot.now is None or self.bot.now.key != np.key) and time.monotonic() < end:
            await asyncio.sleep(0.2)
        return np

    async def _transport(self, name: str, test: Callable[[NowPlaying | None], bool], done: str) -> str:
        if not await getattr(self.bot.media, name)():
            raise ActionError("Apple Music n'a pas répondu. L'appli est-elle ouverte ?")
        if not await self._confirm(test):
            raise ActionError("Commande envoyée, mais Apple Music n'a pas réagi.")
        return done

    async def play(self, p: dict) -> str:
        return await self._transport("play", lambda np: np is not None and np.playing, "Lecture en cours.")

    async def pause(self, p: dict) -> str:
        self.bot.station.dj_paused_at = time.monotonic()  # comme /pause : pas de station auto
        return await self._transport("pause", lambda np: np is None or not np.playing, "Radio en pause.")

    async def next(self, p: dict) -> str:
        before = await self.bot.media.now_playing()
        if before is None:
            raise ActionError("Rien ne joue : il n'y a rien à passer.")

        def moved(np: NowPlaying | None) -> bool:
            return np is not None and (np.key != before.key or np.position + 2 < before.position)

        return await self._transport("next", moved, "Morceau passé.")

    async def volume(self, p: dict) -> str:
        value = None if p.get("value") is None else _int(p, "value", 0, 100)
        got = await self.bot.apple_volume(value, idle_wait=0)
        return f"Volume d'Apple Music : {got} %."

    # ------------------------------------------------------------ recherche et demandes
    def quick_search(self, query: str) -> list[dict]:
        """Fichiers de la radio seulement : instantané, sans toucher à l'appli."""
        q = query.strip()[:MAX_QUERY]
        return [self._track(t) for t in self.bot.library.search(q, limit=SEARCH_LIMIT)] if len(q) >= 2 else []

    async def search(self, p: dict) -> tuple[str, dict]:
        """Recherche complète, comme /search : fichiers + tout Apple Music (~3 s)."""
        q = _str(p, "q", MAX_QUERY)
        if len(q) < 2:
            raise ActionError("Tape au moins deux lettres.")
        radio: Any = self.bot.get_cog("Radio")
        if radio is None:
            raise ActionError("La recherche n'est pas encore prête.")
        local, more, problem = await radio.find_tracks(q, limit=20, cap=60)
        if not local and not more and problem:
            raise ActionError(f"Recherche impossible : {problem}.")
        n = len(local) + len(more)
        text = f"{n} morceau{'x' if n > 1 else ''} trouvé{'s' if n > 1 else ''}." if n else "Aucun résultat."
        return text, {
            "query": q,
            "link": is_apple_link(q),
            "tracks": [self._track(t) for t in local + more],
            "problem": redact(problem),
        }

    def _resolve(self, p: dict) -> Track:
        if p.get("key") is not None:  # favori ou historique : désigné par titre + artiste
            key = _str(p, "key", 20)
            for f in [*self._favorites(), *(self.bot.store.get("history") or [])]:
                if track_key(f["t"], f["a"]) == key:
                    return self.bot.track_named(f["t"], f["a"], f.get("al", ""))
            raise ActionError("Ce morceau n'est plus dans la liste.")
        track = self.bot.get_track(_str(p, "id", 80))
        if track is None:
            raise ActionError("Ce résultat est trop ancien : relance la recherche.")
        return track

    def _title_of(self, p: dict) -> str:
        try:
            return self._resolve(p).title
        except (ActionError, BadRequest):
            return "?"

    def _title_of_request(self, p: dict) -> str:
        r = next((r for r in self.bot.jukebox.requests if r.id == p.get("id")), None)
        return r.title if r else "?"

    async def request(self, p: dict) -> str:
        track = self._resolve(p)
        user = self.bot.user
        uid = self.bot.config.owner_id or (user.id if user else 0)
        # Le clic vaut accord : pas de validation à se redemander, quel que soit le mode.
        req = self.bot.jukebox.add(track, uid, self._who(), is_dj=True)
        await self.bot.approve(req)
        return self._outcome(req)

    def _outcome(self, req: Request) -> str:
        if req.status == "queued":
            return f"« {req.title} » passe juste après le morceau en cours."
        if req.status == "approved":
            pos = max(2, self.bot.jukebox.position(req))
            return f"« {req.title} » est en position {pos} : il entrera dans Apple Music à son tour."
        if req.status in ("removed", "rejected"):
            return f"« {req.title} » a été retiré pendant l'ajout."
        raise ActionError(f"« {req.title} » n'a pas pu être ajouté : {req.note}. La demande reste en attente.")

    def _request(self, p: dict, *statuses: str) -> Request:
        req = self.bot.jukebox.get(_int(p, "id", 1, 10**9))
        if req is None or req.status not in statuses:
            raise ActionError("Cette demande a déjà été traitée.")
        return req

    async def accept(self, p: dict) -> str:
        from ..views import _tell_requester

        req = self._request(p, "pending")
        await self.bot.approve(req)
        text = self._outcome(req)
        who = self._who()
        await self.bot.refresh_notifications(req, f"Acceptée par {who}")
        await _tell_requester(self.bot, req, f"✅ Ta demande **{req.label}** est dans la file de la radio !")
        return text

    async def done(self, p: dict) -> str:
        from ..views import _tell_requester

        req = self._request(p, "pending")
        req.pushed = False
        self.bot.jukebox.set_status(req, "queued")
        await self.bot.refresh_notifications(req, f"Ajoutée à la main par {self._who()}")
        await _tell_requester(self.bot, req, f"✅ Ta demande **{req.label}** est dans la file de la radio !")
        return "Noté : le bot la verra passer."

    async def reject(self, p: dict) -> str:
        from ..views import _tell_requester

        req = self._request(p, "pending")
        who = self._who()
        self.bot.jukebox.set_status(req, "rejected", note=f"par {who}")
        await self.bot.refresh_notifications(req, f"Refusée par {who}")
        await _tell_requester(self.bot, req, f"❌ Ta demande **{req.label}** n'a pas été retenue cette fois.")
        return f"« {req.title} » refusé."

    async def remove(self, p: dict) -> str:
        req = self._request(p, "pending", "approved", "queued")
        who = self._who()
        in_apple = self.bot.remove_request(req, who)
        await self.bot.refresh_notifications(req, f"Retirée par {who}")
        self._spawn(self.bot.pump())
        return f"« {req.title} » retiré." + (" Déjà dans Apple Music : il sera sauté." if in_apple else "")

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def mode(self, p: dict) -> str:
        mode = _str(p, "mode", 10)
        if mode not in REQUEST_MODES:
            raise BadRequest("mode invalide")
        self.bot.set_request_mode(mode)
        return {
            "auto": "Les demandes entrent toutes seules dans la file.",
            "approve": "Chaque demande attend ton accord.",
            "manual": "Les demandes attendent, le bot n'ajoute rien de lui-même.",
        }[mode]

    # ------------------------------------------------------------ playlists, favoris, station
    def playlists(self) -> list[dict]:
        return [{"aid": p.aid, "name": p.name, "path": p.path, "folder": p.is_folder} for p in self.bot.playlists]

    def _playlist_name(self, p: dict) -> str:
        return next((x.name for x in self.bot.playlists if x.aid == p.get("aid")), "?")

    async def playlist(self, p: dict) -> str:
        aid, shuffle = _str(p, "aid", 300), _bool(p, "shuffle")
        target = next((x for x in self.bot.playlists if x.aid == aid), None)
        if target is None:
            raise ActionError("Playlist introuvable : recharge la liste.")
        await self.bot.ui_call(self.bot.ui.play_playlist, target.aid, shuffle, idle_wait=0)
        return f"La radio passe sur « {target.name} »" + (" en aléatoire." if shuffle else ".")

    def _favorites(self) -> list[dict]:
        owner = self.bot.config.owner_id
        return self.bot.favorites.list(owner) if owner else []

    def favorites(self) -> list[dict]:
        return [self._named(f) | {"at": f.get("ts")} for f in self._favorites()]

    async def favorite(self, p: dict) -> str:
        """Le morceau en cours : dans la liste du bot, et « Favorite » dans Apple Music."""
        owner = self.bot.config.owner_id
        if not owner:
            raise ActionError("OWNER_ID n'est pas réglé dans .env : pas de liste de favoris.")
        np = await self._settled()
        if np is None:
            raise ActionError("Rien ne joue pour l'instant.")
        if p.get("title") not in (None, np.title):  # celui que la page montrait au moment du clic
            raise ActionError("Le morceau vient de changer : rien n'a été ajouté.")
        added = self.bot.favorites.add(owner, np.title, np.artist, np.album)
        text = "Ajouté à tes favoris." if added else "Déjà dans tes favoris."
        cog: Any = self.bot.get_cog("Favoris")
        if cog is not None:
            text += " " + (await cog.apple_favorite(np.title)).removeprefix("🍎 ")
        return text

    async def unfavorite(self, p: dict) -> str:
        gone = self.bot.favorites.remove(self.bot.config.owner_id or 0, _str(p, "key", 20))
        if gone is None:
            raise ActionError("Ce morceau n'est plus dans tes favoris.")
        return f"« {gone['t']} » retiré de tes favoris."

    async def station(self, p: dict) -> str:
        await self._settled()
        seed = self.bot.station_seed()
        if seed is None:
            raise ActionError("Aucun morceau de référence pour l'instant.")
        await self.bot.station.launch(*seed)
        return f"Station lancée dans le style de « {seed[0]} »."

    async def station_auto(self, p: dict) -> str:
        on = _bool(p, "on")
        self.bot.store.set("auto_station", on)
        return "Une station prendra le relais en fin de file." if on else "Plus de station en fin de file."

    # ------------------------------------------------------------ diffusion, appli
    async def stream_start(self, p: dict) -> str:
        channel = self.bot.voice_channel()
        if channel is None:
            raise ActionError("Salon vocal de la radio introuvable (Discord connecté ?).")
        try:
            doubled = await self.bot.start_broadcast(channel)
        except Exception as e:
            log.warning("panneau : diffusion impossible : %s", e)
            raise ActionError(f"Diffusion impossible : {e or type(e).__name__}") from e
        text = f"Le bot diffuse dans {channel.name}."
        return text + (" Attention, RADIO CREEP y diffuse aussi : le son est doublé." if doubled else "")

    async def stream_stop(self, p: dict) -> str:
        await self.bot.stop_broadcast()
        return "Diffusion du bot arrêtée."

    async def apple_queue(self, p: dict) -> tuple[str, list[dict]]:
        q = await self.bot.ui_call(self.bot.ui.read_queue, idle_wait=0)
        items = [{"title": x.title, "artist": x.artist, "duration": x.duration} for x in q[:30]]
        return (f"{len(q)} titres à suivre." if q else "La file d'Apple Music est vide."), items

    async def reload(self, p: dict) -> str:
        await self.bot.reload_library()
        err = await self.bot.refresh_playlists(idle_wait=0)
        n = len(self.bot.library.tracks)
        if err:
            raise ActionError(f"{n} morceaux relus, mais playlists indisponibles : {err}")
        return f"{n} morceaux et {len(self.bot.playlists)} playlists."

    # ------------------------------------------------------------ pochette du morceau en cours
    def _watch_cover(self, np: NowPlaying | None) -> None:
        now = time.monotonic()
        key = np.key if np else None
        if key != self._cover_key:
            self._cover_key, self._cover_since, self._cover_read = key, now, 0.0
            if key is None:
                self.cover, self.cover_id = None, ""
        if key is None or (self._cover_task and not self._cover_task.done()):
            return
        # Windows publie la pochette un peu après le titre : on relit pendant 12 s
        due = 2.5 if now - self._cover_since < 12 else (15 if self.cover is None else 1e9)
        if now - self._cover_read >= due:
            self._cover_read = now
            self._cover_task = asyncio.create_task(self._read_cover(key))

    async def _read_cover(self, key: tuple) -> None:
        try:
            data = await self.bot.media.thumbnail()
        except Exception:
            data = None
        if key != self._cover_key:
            return
        if data and image_type(data):
            self.cover, self.cover_id = data, hashlib.sha1(data).hexdigest()[:12]
        elif time.monotonic() - self._cover_since > 5:
            self.cover, self.cover_id = None, ""

    # ------------------------------------------------------------ état affiché
    def _art(self, track: Track | None, artwork: str = "") -> str:
        remote = remote_artwork(artwork or (track.artwork if track else ""))
        return remote or (f"/api/art/{track.id}" if track and track.path else "")

    def _track(self, t: Track) -> dict:
        return {
            "id": t.id, "title": t.title, "artist": t.artist, "album": t.album, "duration": t.duration,
            "explicit": t.explicit, "art": self._art(t),
            "source": "catalog" if t.from_catalog else "library" if t.from_apple else "file",
        }

    def _named(self, f: dict) -> dict:
        local = self.bot.library.find_local(f["t"], f["a"])
        return {
            "key": track_key(f["t"], f["a"]), "title": f["t"], "artist": f["a"], "album": f.get("al", ""),
            "duration": local.duration if local else 0, "art": self._art(local),
        }

    def _now(self) -> dict | None:
        np, at = self.current()
        self._watch_cover(np)
        if np is None:
            return None
        pos = np.position + (max(0.0, time.monotonic() - at) if np.playing else 0.0)
        req = next(
            (r for r in reversed(self.bot.jukebox.requests) if r.status == "played" and r.title == np.title), None
        )
        return {
            "title": np.title, "artist": np.artist, "album": np.album, "playing": np.playing,
            "position": min(pos, np.duration) if np.duration > 0 else pos, "duration": np.duration,
            "cover": f"/api/cover?v={self.cover_id}" if self.cover_id else "",
            "by": req.requester_name if req else "",
            "favorite": any(track_key(f["t"], f["a"]) == track_key(np.title, np.artist) for f in self._favorites()),
        }

    def _queue(self) -> list[dict]:
        order = {"queued": 0, "approved": 1, "pending": 2}
        pushing = self.bot.pushing
        return [
            {
                "id": r.id, "title": r.title, "artist": r.artist, "album": r.album, "duration": r.duration,
                "by": r.requester_name, "at": r.created_at, "status": r.status,
                "note": redact(r.note) if r.status == "pending" else "",
                "byhand": r.status == "queued" and not r.pushed,
                "pushing": pushing is not None and pushing.id == r.id,
                "art": self._art(self.bot.library.get(r.track_id), r.artwork),
            }
            for r in sorted(self.bot.jukebox.active(), key=lambda r: (order[r.status], r.id))
        ]

    def _stream(self) -> dict:
        st = self.bot.streamer
        vc = st.voice_client() if st.active else None
        connected = bool(vc and vc.is_connected())
        channel = self.bot.get_channel(st.channel_id) if st.active else None
        level = None
        if connected and st.source is not None:
            level = round(max(-60.0, st.source.level_db), 1) if st.source.level >= SILENCE_LEVEL else -60.0
        radio = self.bot.voice_channel()
        return {
            "active": st.active,
            "connected": connected,
            "channel": getattr(channel, "name", "") or getattr(radio, "name", ""),
            "level": level,
            "encrypted": bool(connected and st.e2ee_ok(vc)),
            "error": redact(st.last_error),
            "radio_account": bool(radio is not None and self.bot.radio_account_talks_in(radio)),
        }

    def _listeners(self) -> int | None:
        return len(self.bot.listeners()) if self.bot.voice_channel() is not None else None

    def _health(self, stream: dict, np: NowPlaying | None, listeners: int | None) -> dict:
        return {
            "discord": self._safe(self._health_discord, _unknown),
            "apple": self._safe(self._health_apple, _unknown),
            "sound": self._safe(lambda: self._health_sound(stream, np, listeners), _unknown),
        }

    def _health_discord(self) -> dict:
        power = self._power()
        if power["phase"] == OFF:
            return _h("off", "bot désactivé", "Il est hors ligne sur Discord. L'interrupteur est en haut de la page.")
        if power["phase"] == STOPPING:
            return _h("off", "désactivation en cours")
        if power["phase"] == STARTING:
            return _h("warn", "connexion en cours")
        if power["phase"] == RETRY:
            return _h("bad", "pas connecté", f"{power['problem']} Le bot réessaie tout seul.")
        if not self.bot.is_ready():
            return _h("bad", "déconnecté", "Le bot essaie de se reconnecter tout seul.")
        if self.bot.guild is None:
            return _h("bad", "serveur introuvable", "GUILD_ID est-il bon ? Le bot est-il invité ?")
        ms = self.bot.latency * 1000
        if not math.isfinite(ms):
            return _h("warn", "connexion en cours")
        return _h("ok" if ms < 500 else "warn", f"connecté, {ms:.0f} ms")

    def _health_apple(self) -> dict:
        state = self.window_state()
        if state == "closed":
            return _h("bad", "appli fermée", "Ouvre Apple Music sur ce PC.")
        if state == "hidden":
            return _h(
                "bad", "autre bureau virtuel",
                "Win+Tab, clic droit sur Apple Music, « Afficher cette fenêtre sur tous les bureaux ».",
            )
        if time.monotonic() - self.bot.now_at > 30:
            return _h("warn", "ne donne plus de nouvelles", "Windows ne dit plus ce qui joue.")
        last = self.bot.ui_last
        if last is not None and not last[0]:
            return _h("warn", "dernière opération ratée", redact(last[1]))
        if state == "minimized":
            return _h("ok", "ouverte (réduite)", "Mieux vaut la laisser ouverte derrière tes fenêtres.")
        return _h("ok", "ouverte")

    def _health_sound(self, stream: dict, np: NowPlaying | None, listeners: int | None) -> dict:
        phase = self._phase()
        if phase in (OFF, STOPPING):
            return _h("off", "le bot ne diffuse pas", "Il reprendra dans le même salon une fois réactivé.")
        if phase != ON:
            return _h("warn", "en attente de Discord")
        if stream["active"]:
            if not stream["connected"]:
                return _h("bad", "connexion au salon en cours", stream["error"])
            silent = stream["level"] is not None and stream["level"] <= -60
            if silent and np is not None and np.playing:  # à dire même sans auditeur, avant qu'il en vienne
                return _h("bad", "silence", (
                    "Apple Music joue, mais Voicemeeter B2 ne reçoit rien. Dans Windows ▸ Son ▸ Volume des "
                    "applications, sa sortie doit être « Voicemeeter AUX Input »."
                ))
            if not stream["encrypted"]:
                if not listeners:
                    return _h("ok", "prêt, personne n'écoute", "Personne dans le salon pour l'instant.")
                return _h("bad", "chiffrement pas prêt", "Personne n'entend. Le bot se reconnecte tout seul.")
            if silent:
                return _h("ok", "en pause")
            return _h("ok", "le bot diffuse")
        if not self.bot.config.radio_account_id:
            return _h("warn", "le bot ne diffuse pas", "Et aucun compte RADIO CREEP n'est surveillé.")
        watch: Any = self.bot.get_cog("Watch")
        why = watch.radio_problem() if watch is not None else ""
        if why:
            vc = self.bot.voice_channel()
            if vc is not None:
                why = why.replace(vc.mention, vc.name)
            return _h("bad", "radio muette ?", f"RADIO CREEP {why}.")
        if self.bot.voice_channel() is None:
            return _h("warn", "inconnu", "Salon vocal invisible pour l'instant.")
        return _h("ok", "via RADIO CREEP (Chrome)")

    def window_state(self) -> str:
        return window_state()

    @staticmethod
    def _safe(fn: Callable[[], Any], default: Any) -> Any:
        """Une partie de l'état qui échoue ne doit pas vider toute la page."""
        try:
            return fn()
        except Exception:
            log.debug("état du panneau", exc_info=True)
            return default() if callable(default) else default

    def state(self) -> dict:
        safe, bot = self._safe, self.bot
        np = self.current()[0]
        stream = safe(self._stream, lambda: {
            "active": False, "connected": False, "channel": "", "level": None, "encrypted": False,
            "error": "", "radio_account": False,
        })
        listeners = safe(self._listeners, None)
        busy = bot.ui_busy
        favs = self._favorites()
        return {
            "demo": self.demo,
            "power": self._power(),
            "now": safe(self._now, None),
            "volume": bot.volume_known,
            "mode": bot.request_mode,
            "queue": safe(self._queue, []),
            "history": safe(lambda: [
                self._named(h) | {"at": h.get("ts"), "by": h.get("by", "")}
                for h in reversed(bot.store.get("history") or [])
            ], []),
            "station": {"auto": bot.station.enabled, "busy": bot.station.busy, "seed": bot.station.last_seed},
            "stream": stream,
            "listeners": listeners,
            "health": self._health(stream, np, listeners),
            "library": {"tracks": len(bot.library.tracks), "playlists": len(bot.playlists)},
            "problems": RECENT.latest()[:12],
            "ops": [dict(o) for o in reversed(self.ops)],
            "busy": {"label": UI_LABELS.get(busy[0], "opération"), "since": busy[1]} if busy else None,
            # la page ne recharge ces listes que si elles ont changé
            "revs": {
                "playlists": _digest([p.aid + p.path for p in bot.playlists]),
                "favorites": _digest([f"{f['t']}|{f['a']}" for f in favs]) + str(bot.library.loaded_at),
            },
            "time": time.time(),
            "started": bot.started_at,
        }


def _h(level: str, text: str, hint: str = "") -> dict:
    return {"level": level, "text": text, "hint": hint}


def _unknown() -> dict:
    return _h("warn", "état inconnu")


def _digest(items: list[str]) -> str:
    return hashlib.sha1("\n".join(items).encode()).hexdigest()[:10]


__all__ = ["ActionError", "Backend", "BadRequest", "Busy", "operation_key"]
