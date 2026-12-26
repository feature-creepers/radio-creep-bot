"""Serveur web du panneau de contrôle.

Protections (un site ouvert dans le navigateur ne doit rien pouvoir lire ni commander) :
- écoute sur 127.0.0.1 uniquement, en dur : il n'y a pas de réglage pour l'ouvrir au réseau ;
- Host vérifié sur chaque requête : bloque le « DNS rebinding » ;
- Origin et Sec-Fetch-Site vérifiés, Origin obligatoire pour toute action ;
- jeton aléatoire, neuf à chaque démarrage, exigé par toute l'API. Il voyage dans un cookie
  HttpOnly + SameSite=Strict : ni la page, ni ses scripts, ni les journaux ne le voient ;
- actions en JSON avec un en-tête à nous : impossible depuis un simple formulaire ;
- CSP stricte : aucun script en ligne, aucune ressource externe sauf les pochettes d'Apple.

Une panne ici (port pris, erreur) est notée dans le log et n'arrête jamais le bot."""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web

from .artwork import image_type
from .backend import Backend, BadRequest, Busy

if TYPE_CHECKING:
    from ..client import RadioBot

log = logging.getLogger(__name__)

HOST = "127.0.0.1"
STATIC = Path(__file__).resolve().parent / "static"
FILES = {
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/icon.png": ("icon.png", "image/png"),
}
HEADER = "X-Radio-Panel"
RETRY_SECONDS = 60.0
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' https://*.mzstatic.com; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cache-Control": "no-store",
    "Server": "radio",
}


def _refuse(status: int, code: str, message: str) -> web.Response:
    return web.json_response({"ok": False, "error": code, "message": message}, status=status)


class PanelServer:
    def __init__(self, bot: RadioBot, port: int, backend: Backend | None = None):
        self.port = port
        self.backend = backend or Backend(bot)
        self._token = secrets.token_urlsafe(32)
        # le port est dans le nom : la démo et le vrai panneau ne se marchent pas dessus
        self.cookie = f"radio_panel_{port}"
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self._runner: web.AppRunner | None = None
        self._task: asyncio.Task | None = None

    @property
    def url(self) -> str:
        return f"http://{HOST}:{self.port}/"

    # ------------------------------------------------------------ vie du serveur
    def launch(self) -> None:
        """Démarre en tâche de fond, et réessaie si le port est pris. Ne lève rien."""
        self._task = asyncio.create_task(self._keep_trying())

    async def _keep_trying(self) -> None:
        warned = False
        while True:
            try:
                await self.start()
                log.info("panneau de contrôle : %s", self.url)
                return
            except OSError as e:
                if not warned:
                    log.warning(
                        "panneau de contrôle : port %d indisponible (%s). Le bot continue sans lui et réessaie "
                        "toutes les minutes (PANEL_PORT dans .env pour en changer)", self.port, type(e).__name__,
                    )
                    warned = True
            except Exception:
                log.exception("panneau de contrôle indisponible, le bot continue sans lui")
                return
            await asyncio.sleep(RETRY_SECONDS)

    async def start(self) -> None:
        runner = web.AppRunner(self.app(), access_log=None, handle_signals=False, shutdown_timeout=2.0)
        await runner.setup()
        try:
            await web.TCPSite(runner, HOST, self.port).start()
        except BaseException:
            await runner.cleanup()
            raise
        self._runner = runner

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._shield], client_max_size=16 * 1024)
        for path in FILES:
            app.router.add_get(path, self._file)
        app.router.add_get("/api/state", self._state)
        app.router.add_get("/api/search", self._quick_search)
        app.router.add_get("/api/playlists", self._playlists)
        app.router.add_get("/api/favorites", self._favorites)
        app.router.add_get("/api/cover", self._cover)
        app.router.add_get("/api/art/{id}", self._art)
        app.router.add_post("/api/do/{action}", self._do)
        return app

    # ------------------------------------------------------------ sécurité
    @web.middleware
    async def _shield(self, request: web.Request, handler) -> web.StreamResponse:
        try:
            resp = self._check(request) or await handler(request)
        except web.HTTPException as e:
            resp = _refuse(e.status, "http", e.reason)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("panneau : erreur interne")
            resp = _refuse(500, "internal", "Erreur interne du panneau, voir logs\\bot.log.")
        for name, value in SECURITY_HEADERS.items():
            resp.headers.setdefault(name, value)
        return resp

    def _check(self, request: web.Request) -> web.Response | None:
        host = request.headers.get("Host", "").lower()
        if host not in self.hosts:
            return _refuse(403, "host", "Adresse refusée.")
        origin = request.headers.get("Origin")
        if origin is not None and origin.lower() != f"http://{host}":
            return _refuse(403, "origin", "Origine refusée.")
        if not request.path.startswith("/api/"):
            return None
        if request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
            return _refuse(403, "origin", "Origine refusée.")
        if request.method != "GET":
            if origin is None or request.headers.get(HEADER) != "1":
                return _refuse(403, "origin", "Origine refusée.")
            if request.content_type != "application/json":
                return _refuse(415, "type", "JSON attendu.")
        given = request.cookies.get(self.cookie, "")
        if not secrets.compare_digest(given.encode(), self._token.encode()):
            return _refuse(403, "session", "Session expirée.")
        return None

    # ------------------------------------------------------------ réponses
    async def _file(self, request: web.Request) -> web.Response:
        name, mime = FILES[request.path]
        body = await asyncio.to_thread((STATIC / name).read_bytes)
        charset = None if mime.startswith("image/") else "utf-8"
        resp = web.Response(body=body, content_type=mime, charset=charset)
        if request.path == "/":
            resp.set_cookie(self.cookie, self._token, httponly=True, samesite="Strict", path="/")
        return resp

    async def _state(self, request: web.Request) -> web.Response:
        return web.json_response(self.backend.state())

    async def _quick_search(self, request: web.Request) -> web.Response:
        return web.json_response({"tracks": self.backend.quick_search(request.query.get("q", ""))})

    async def _playlists(self, request: web.Request) -> web.Response:
        return web.json_response({"playlists": self.backend.playlists()})

    async def _favorites(self, request: web.Request) -> web.Response:
        return web.json_response({"favorites": self.backend.favorites()})

    def _image(self, data: bytes | None) -> web.Response:
        mime = image_type(data) if data else None
        if data is None or mime is None:
            return _refuse(404, "image", "Pas de pochette.")
        return web.Response(body=data, content_type=mime, headers={"Cache-Control": "private, max-age=86400"})

    async def _cover(self, request: web.Request) -> web.Response:
        # l'adresse contient l'empreinte de l'image : si elle vient de changer, la page redemandera
        current = request.query.get("v") == self.backend.cover_id
        return self._image(self.backend.cover if current else None)

    async def _art(self, request: web.Request) -> web.Response:
        # seulement un identifiant connu de la bibliothèque : jamais un chemin de fichier
        track = self.backend.bot.library.by_id.get(request.match_info["id"])
        return self._image(await self.backend.art.get(track) if track else None)

    async def _do(self, request: web.Request) -> web.Response:
        try:
            params = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _refuse(400, "json", "Demande illisible.")
        if not isinstance(params, dict):
            return _refuse(400, "json", "Demande illisible.")
        try:
            return web.json_response(await self.backend.run(request.match_info["action"], params))
        except BadRequest as e:
            return _refuse(400, "params", str(e))
        except Busy as e:
            return _refuse(409, "busy", str(e))
