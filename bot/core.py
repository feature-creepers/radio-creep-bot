"""Ce qui appartient à la radio et non à la connexion Discord : Apple Music, la file des demandes,
les favoris, la bibliothèque, les réglages.

Un client discord.py fermé ne se rouvre pas proprement. À chaque activation, l'interrupteur
(power.py) repart donc d'un RadioBot neuf, et lui passe ce Core : rien n'est perdu ni relu."""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from .applemusic_ui import AppleMusicUI, PlaylistInfo
from .catalog import Catalog
from .config import DATA_DIR, Config
from .favorites import Favorites
from .jukebox import Jukebox, Request
from .library import Library
from .smtc import AppleMusicMedia, NowPlaying
from .state import JsonStore

if TYPE_CHECKING:
    import discord


class Core:
    def __init__(self, config: Config, store: JsonStore | None = None):
        self.store = store or JsonStore(DATA_DIR / "state.json")
        self.media: Any = AppleMusicMedia()
        self.ui: Any = AppleMusicUI()
        self.library = Library(config.library_xml, config.library_dirs, DATA_DIR / "library_cache.json")
        self.catalog = Catalog(config.catalog_country, config.catalog)
        self.jukebox = Jukebox(self.store, config.max_pending_per_user, config.max_queue)
        self.favorites = Favorites(self.store)
        self.playlists: list[PlaylistInfo] = []
        self.now: NowPlaying | None = None
        self.now_at = 0.0  # horloge (monotonic) de la dernière lecture réussie de `now`
        self.announced: tuple | None = None  # dernier morceau annoncé sur Discord
        self.started_at = time.time()
        self.request_mode: str = self.store.get("request_mode") or config.request_mode
        # demande → messages de notification DJ (pour les mettre à jour partout)
        self.notif_messages: dict[int, list[discord.Message]] = {}
        self.pushing: Request | None = None  # demande en cours d'insertion dans Apple Music
        self.pump_lock = asyncio.Lock()
        self.ui_lock = asyncio.Lock()
        self.ui_busy: tuple[str, float] | None = None  # (opération, début) dans l'appli
        self.ui_last: tuple[bool, str, float] | None = None  # (réussie, message, date) de la dernière
        self.volume_known: int | None = None  # dernier volume lu ou réglé (le lire ouvre un popup)


class shared:
    """Attribut d'un RadioBot rangé dans son Core : `bot.now` lit et écrit `bot.core.now`."""

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    def __get__(self, bot: Any, owner: type | None = None) -> Any:
        return self if bot is None else getattr(bot.core, self.name)

    def __set__(self, bot: Any, value: Any) -> None:
        setattr(bot.core, self.name, value)
