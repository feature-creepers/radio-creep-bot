"""L'interrupteur du bot : activé (connecté à Discord) ou désactivé (hors ligne).

Le programme, lui, tourne toujours : c'est lui qui sert le panneau et qui parle à Apple Music.
Sans ça, on ne pourrait plus réactiver le bot depuis la page.

- Le choix est écrit dans state.json (`bot_enabled`) avant la bascule : il survit à un redémarrage.
- Chaque activation part d'un client Discord neuf (voir core.py) ; l'ancien est fermé d'abord,
  donc jamais deux connexions à la fois.
- Si Discord ne répond pas, le bot reste « activé » et réessaie tout seul. Le panneau n'en souffre pas."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable

import aiohttp
import discord

from .client import RadioBot, StartError
from .core import Core
from .journal import redact

log = logging.getLogger(__name__)

FIRST_RETRY, MAX_RETRY = 5.0, 60.0
SLOW_START = 40.0  # au-delà, on dit que Discord tarde (la connexion continue d'essayer)

OFF, STARTING, ON, STOPPING, RETRY = "off", "starting", "on", "stopping", "retry"


class PowerError(Exception):
    """La bascule n'a pas abouti ; le message est affiché tel quel."""


def explain(e: BaseException | None) -> str:
    if e is None:
        return "La connexion à Discord s'est fermée."
    if isinstance(e, discord.LoginFailure):
        return "Discord refuse le jeton du bot : vérifie DISCORD_TOKEN dans .env."
    if isinstance(e, discord.PrivilegedIntentsRequired):
        return "Active « Server Members Intent » dans le portail Discord (README, étape 1)."
    if isinstance(e, StartError):
        return str(e)
    if isinstance(e, (OSError, asyncio.TimeoutError, aiohttp.ClientError, discord.DiscordException)):
        return "Discord est injoignable."
    return f"Erreur inattendue ({type(e).__name__}), voir logs\\bot.log."


class Power:
    def __init__(self, make: Callable[[Core | None], RadioBot], token: str, first_retry: float = FIRST_RETRY):
        self._make = make
        self._token = token
        self._first_retry = first_retry
        self.bot = make(None)
        self.phase = OFF
        self.problem = ""
        self.retry_at: float | None = None
        self.on_swap: Callable[[RadioBot], None] = lambda bot: None  # le panneau suit le bot du moment
        self._task: asyncio.Task | None = None
        self._renewal: asyncio.Task | None = None
        self._chores: set[asyncio.Task] = set()
        self._leaving = False
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        """Ce que Victor a choisi, même si Discord ne répond pas encore."""
        return self.bot.store.get("bot_enabled", True) is not False

    def status(self) -> dict[str, Any]:
        wait = None if self.retry_at is None else max(0, round(self.retry_at - time.monotonic()))
        return {"enabled": self.enabled, "phase": self.phase, "problem": redact(self.problem), "retry_in": wait}

    def _set(self, phase: str, problem: str = "", retry_in: float | None = None) -> None:
        self.phase, self.problem = phase, problem
        self.retry_at = None if retry_in is None else time.monotonic() + retry_in

    # ------------------------------------------------------------ vie du programme
    async def open(self, force: bool = False) -> None:
        """Démarre dans l'état mémorisé. `force` : sans panneau, un bot désactivé ne pourrait plus
        être réactivé, donc on l'active."""
        await self.bot.idle()
        self._chores = {asyncio.create_task(self.bot.reload_library()), asyncio.create_task(self.bot.refresh_playlists())}
        if self.enabled or force:
            self._launch()
        else:
            log.info("bot désactivé (choix mémorisé) : hors ligne sur Discord, le panneau reste ouvert")

    async def close(self) -> None:
        """Fin du programme : ne change pas le choix mémorisé."""
        await self._leave()
        await self.bot.retire()
        for task in self._chores:
            task.cancel()
        await self.bot.catalog.close()

    # ------------------------------------------------------------ bascule
    async def enable(self) -> None:
        """Revient quand le bot est en ligne. Lève PowerError si Discord ne répond pas ; le bot
        reste alors activé et réessaie."""
        async with self._lock:
            self.bot.store.set("bot_enabled", True)
            if self._task is None or self._task.done():
                log.info("activation du bot")
                self._launch()
            while self.phase == STARTING:
                await asyncio.sleep(0.05)
        if self.phase != ON:
            raise PowerError(f"{self.problem} Le bot reste activé et réessaie tout seul.")

    async def disable(self) -> None:
        async with self._lock:
            self.bot.store.set("bot_enabled", False)
            if self.phase == OFF:
                return
            log.info("désactivation du bot")
            self._set(STOPPING)
            try:
                await self._leave()
                await self._renew()
            finally:
                self._set(OFF)
            log.info("bot désactivé : hors ligne sur Discord, Apple Music continue")

    def _launch(self) -> None:
        self._leaving = False
        self._set(STARTING)
        self._task = asyncio.create_task(self._keep_on())

    async def _leave(self) -> None:
        self._leaving = True
        if self.bot.is_ready():
            await self.bot.retire()  # tant que la connexion vit : Discord confirme le départ du salon
        if self._task is not None:
            self._task.cancel()
            await asyncio.wait({self._task})
            self._task = None
        if self._renewal is not None:  # jamais interrompu à mi-chemin
            await asyncio.wait({self._renewal})

    async def _renew(self) -> None:
        """Ferme le client actuel, puis met à sa place un client neuf, hors ligne."""
        old = self.bot
        await old.retire()
        new = self._make(old.core)
        new.take_over(old)
        await new.idle()
        self.bot = new
        self.on_swap(new)

    async def _keep_on(self) -> None:
        """Garde le bot en ligne : une connexion qui échoue ou se ferme est refaite, avec un client neuf."""
        delay = self._first_retry
        while True:
            if self.phase == RETRY:  # nouvel essai : le panneau garde la cause affichée, et l'interrupteur reste libre
                self._set(RETRY, self.problem, 0)
            ready = asyncio.Event()
            self.bot.when_ready = ready.set
            run = asyncio.create_task(self.bot.start(self._token))
            seen = asyncio.create_task(ready.wait())
            try:
                await asyncio.wait({run, seen}, timeout=SLOW_START, return_when=asyncio.FIRST_COMPLETED)
                if not run.done() and not ready.is_set():
                    self._set(RETRY, "Discord met du temps à répondre.")
                    await asyncio.wait({run, seen}, return_when=asyncio.FIRST_COMPLETED)
                if ready.is_set() and not self._leaving:
                    self._set(ON)
                    delay = self._first_retry
                await asyncio.wait({run})
            finally:
                seen.cancel()
                if not run.done():
                    run.cancel()
                    await asyncio.wait({run})
                error = None if run.cancelled() else run.exception()
            if self._leaving:
                return
            text = explain(error)
            log.warning("bot hors ligne : %s Nouvel essai dans %.0f s", text, delay)
            if text.startswith("Erreur inattendue"):
                log.error("détail", exc_info=error)
            self._set(RETRY, text, delay)
            self._renewal = asyncio.create_task(self._renew())
            await asyncio.shield(self._renewal)
            await asyncio.sleep(max(0.0, (self.retry_at or 0) - time.monotonic()))
            delay = min(MAX_RETRY, delay * 2)
