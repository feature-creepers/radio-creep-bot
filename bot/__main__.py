"""Point d'entrée : python -m bot   (ou pythonw -m bot, sans console)."""
from __future__ import annotations

import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler
from typing import TYPE_CHECKING

from .config import LOG_DIR, Config, load_config
from .journal import RECENT

if TYPE_CHECKING:
    from .panel.server import PanelServer
    from .power import Power


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = RotatingFileHandler(LOG_DIR / "bot.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if sys.stdout is not None:  # pythonw n'a pas de console
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except Exception:
            pass
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)
    logging.getLogger("discord.gateway").setLevel(logging.WARNING)
    logging.getLogger("comtypes").setLevel(logging.WARNING)
    root.addHandler(RECENT)  # derniers avertissements, affichés par le panneau de contrôle


_MUTEX = None  # gardé ouvert tant que le processus vit


def already_running() -> bool:
    """Une seule instance à la fois : deux bots se disputeraient la connexion vocale (son
    haché) et les commandes. Mutex Windows nommé, libéré automatiquement à la sortie."""
    global _MUTEX
    if sys.platform != "win32":
        return False
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    _MUTEX = k32.CreateMutexW(None, False, "Global\\RadioCreepBot")
    return ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS


def start_panel(power: Power, config: Config) -> PanelServer | None:
    """Panneau de contrôle local, servi que le bot soit activé ou non. Quoi qu'il lui arrive, la radio continue."""
    log = logging.getLogger("bot")
    if not config.panel:
        log.info("panneau de contrôle désactivé (PANEL=false)")
        return None
    try:
        from .panel.backend import Backend
        from .panel.server import PanelServer

        panel = PanelServer(power.bot, config.panel_port, Backend(power.bot, power))
        panel.launch()
        return panel
    except Exception:
        log.exception("panneau de contrôle indisponible, le bot continue sans lui")
        return None


async def run(config: Config) -> None:
    from .client import RadioBot
    from .power import Power

    power = Power(lambda core: RadioBot(config, core=core), config.token)
    ui = power.bot.ui
    await ui.prepare()  # avant tout le reste, voir sa note
    try:
        ui.clear_noactivate()  # au cas où un arrêt brutal l'aurait laissé
    except Exception:
        logging.getLogger("bot").debug("nettoyage de la fenêtre Apple Music impossible", exc_info=True)
    panel = start_panel(power, config)
    try:
        await power.open(force=panel is None)
        await asyncio.Event().wait()
    finally:
        if panel is not None:
            await panel.stop()
        await power.close()


def main() -> None:
    setup_logging()
    if already_running():
        logging.getLogger("bot").warning("une autre instance du bot tourne déjà : arrêt de celle-ci")
        return  # code 0 : le planificateur ne relance pas en boucle
    try:
        asyncio.run(run(load_config()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
