"""Ouvre le panneau dans une fenêtre dédiée (sans barre d'adresse) : python -m bot.panel.window

Utilise Edge, sinon Chrome : c'est une fenêtre de plus, l'onglet de RADIO CREEP n'est pas touché.
Sans aucun des deux, la page s'ouvre dans le navigateur par défaut.

Si le programme est arrêté, il est démarré par sa tâche planifiée. Aucun risque de doublon : la tâche
et le programme refusent tous deux une seconde copie. Un bot désactivé reste désactivé."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

from dotenv import dotenv_values

from ..config import PANEL_PORT, ROOT


BROWSERS = (Path("Microsoft/Edge/Application/msedge.exe"), Path("Google/Chrome/Application/chrome.exe"))


def browser() -> Path | None:
    """Premier navigateur capable d'ouvrir une page dans sa propre fenêtre (option --app)."""
    bases = [os.environ.get(v) for v in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    return next((Path(b, exe) for exe in BROWSERS for b in bases if b and Path(b, exe).is_file()), None)


def open_window(url: str) -> None:
    exe = browser()
    if exe is None:
        webbrowser.open(url)
        return
    subprocess.Popen([str(exe), f"--app={url}", "--window-size=1440,900"], close_fds=True)


def listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


TASK = "RadioCreepBot"  # même nom que dans scripts/install-task.ps1
START_TIMEOUT = 60.0


def start_program() -> bool:
    """Lance la tâche planifiée du bot. Faux si elle n'est pas installée."""
    exe = Path(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "schtasks.exe")
    try:
        done = subprocess.run(
            [str(exe), "/run", "/tn", TASK], capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def wait_for_panel(port: int, seconds: float = START_TIMEOUT) -> bool:
    end = time.monotonic() + seconds
    while not listening(port):
        if time.monotonic() > end:
            return False
        time.sleep(0.5)
    return True


def _tell(text: str) -> None:
    if sys.stdout is not None:
        print(text)
        return
    import ctypes  # lancé par le raccourci (pythonw) : pas de console

    ctypes.windll.user32.MessageBoxW(None, text, "Radio Creep", 0x30)


def main() -> int:
    raw = (dotenv_values(ROOT / ".env").get("PANEL_PORT") or "").strip()  # seule valeur lue
    port = int(raw) if raw.isdigit() and 1024 <= int(raw) <= 65535 else PANEL_PORT
    if not listening(port):
        if not start_program():
            _tell(
                "Le programme de la radio est arrêté, et je n'ai pas pu le démarrer : "
                f"la tâche planifiée « {TASK} » manque ou refuse.\n\n"
                "Pour l'installer :   .\\scripts\\bot.ps1 install"
            )
            return 1
        if not wait_for_panel(port):
            _tell(
                f"Le programme est lancé, mais le panneau ne répond pas (port {port}).\n\n"
                "PANEL vaut-il false dans .env ? Le détail est dans logs\\bot.log."
            )
            return 1
    open_window(f"http://127.0.0.1:{port}/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
