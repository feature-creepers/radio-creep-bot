"""Le panneau ne doit obéir qu'à sa propre page, ouverte sur ce PC."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import unittest
from types import SimpleNamespace
from unittest import mock

from aiohttp import ClientSession, CookieJar

from bot.__main__ import start_panel
from bot.panel import server
from bot.panel.artwork import image_type, remote_artwork
from bot.panel.server import FILES, HEADER, STATIC, PanelServer

from .helpers import PanelCase, free_port, logs_on, until


class Access(PanelCase):
    async def test_page_gives_a_protected_cookie(self):
        async with self.http.get(self.base + "/") as r:
            cookie = r.headers["Set-Cookie"]
            body = await r.text()
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn(self.panel._token, body)

    async def test_the_real_page_can_act(self):
        await self.login()
        status, body = await self.do("pause")
        self.assertEqual((status, body["ok"]), (200, True))
        self.assertFalse(self.bot.media.playing)

    async def refused(self, headers: dict, code: str, status: int = 403, **kw) -> None:
        got, body = await self.do("pause", headers=headers, **kw)
        self.assertEqual((got, body["error"]), (status, code))
        self.assertTrue(self.bot.media.playing, "l'action refusée a quand même été exécutée")

    async def test_foreign_host_is_refused_everywhere(self):
        """« DNS rebinding » : un nom de domaine étranger qui pointe vers 127.0.0.1."""
        await self.login()
        for host in ("evil.example", f"evil.example:{self.port}", "127.0.0.1", f"127.0.0.1.evil.example:{self.port}"):
            for path in ("/", "/app.js", "/api/state"):
                async with self.http.get(self.base + path, headers={"Host": host}) as r:
                    self.assertEqual(r.status, 403, (host, path))
                    self.assertNotIn("Set-Cookie", r.headers)
        await self.refused(self.headers(Host="evil.example", Origin="http://evil.example"), "host")

    async def test_foreign_or_missing_origin_is_refused(self):
        await self.login()
        for origin in ("https://evil.example", "null", "http://127.0.0.1:1", f"https://127.0.0.1:{self.port}", None):
            with self.subTest(origin=origin):
                await self.refused(self.headers(Origin=origin), "origin")

    async def test_cross_site_request_is_refused(self):
        await self.login()
        for site in ("cross-site", "same-site", "none"):
            with self.subTest(site=site):
                await self.refused(self.headers(Sec_Fetch_Site=site), "origin")
                async with self.http.get(self.base + "/api/state", headers={"Sec-Fetch-Site": site}) as r:
                    self.assertEqual(r.status, 403)

    async def test_custom_header_and_json_are_required(self):
        await self.login()
        h = self.headers()
        del h[HEADER]
        await self.refused(h, "origin")
        await self.refused(self.headers(), "type", 415, data="{}")
        await self.refused(self.headers(), "type", 415, data={"a": "b"})

    async def test_token_is_required_everywhere(self):
        paths = ["/api/state", "/api/search?q=nuit", "/api/playlists", "/api/favorites", "/api/cover", "/api/art/demo1"]
        for jar in ({}, {self.panel.cookie: "faux"}, {self.panel.cookie: "é"}, {"radio_panel_1": self.panel._token}):
            async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as http:
                head = {"Cookie": "; ".join(f"{k}={v}" for k, v in jar.items())} if jar else {}
                for path in paths:
                    async with http.get(self.base + path, headers=head) as r:
                        self.assertEqual(r.status, 403, (path, jar))
        await self.refused(self.headers(), "session")

    async def test_token_changes_at_each_start(self):
        self.assertNotEqual(self.panel._token, PanelServer(self.bot, self.port)._token)

    async def test_get_never_acts(self):
        await self.login()
        async with self.http.get(self.base + "/api/do/pause") as r:
            self.assertEqual(r.status, 405)
        self.assertTrue(self.bot.media.playing)

    async def test_no_file_outside_the_list(self):
        await self.login()
        for path in ("/../server.py", "/%2e%2e/server.py", "/..%5cserver.py", "/static/app.js", "/.env", "/api/art/..%2f.env"):
            async with self.http.get(self.base + path) as r:
                self.assertEqual(r.status, 404, path)

    async def test_security_headers_even_on_errors(self):
        await self.login()
        for path in ("/", "/api/state", "/nimporte"):
            async with self.http.get(self.base + path) as r:
                csp = r.headers["Content-Security-Policy"]
                self.assertIn("default-src 'none'", csp)
                self.assertNotIn("unsafe", csp)
                self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(r.headers["X-Frame-Options"], "DENY")
                self.assertNotIn("Access-Control-Allow-Origin", r.headers)

    async def test_listens_on_this_pc_only(self):
        self.assertEqual(server.HOST, "127.0.0.1")
        sockets = [s for site in self.panel._runner.sites for s in site._server.sockets]
        self.assertEqual({s.getsockname()[0] for s in sockets}, {"127.0.0.1"})
        lan = {i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)} - {"127.0.0.1"}
        for ip in lan:
            with socket.socket() as s:
                s.settimeout(0.5)
                self.assertNotEqual(s.connect_ex((ip, self.port)), 0, "joignable depuis le réseau")


class Leaks(PanelCase):
    async def test_no_secret_or_discord_id_in_answers_and_logs(self):
        secrets_ = {"token": "jeton-tres-secret", "owner_id": 123456789012345678, "guild_id": 223456789012345678}
        for k, v in secrets_.items():
            object.__setattr__(self.bot.config, k, v)
        self.bot.jukebox.requests[0].requester_id = 323456789012345678
        seen: list[str] = []

        class Spy(logging.Handler):
            def emit(self, record):
                seen.append(record.getMessage())

        spy = Spy()
        root = logging.getLogger()
        level = root.level
        root.addHandler(spy)
        root.setLevel(logging.DEBUG)
        try:
            with logs_on():
                await self.login()
                await self.do("pause")
                await self.do("accept", {"id": self.req("Capricieux").id})
                texts = []
                for path in ("/", "/app.js", "/api/state", "/api/playlists", "/api/favorites", "/api/search?q=nuit"):
                    async with self.http.get(self.base + path) as r:
                        self.assertEqual(r.status, 200)
                        texts.append(await r.text())
        finally:
            root.removeHandler(spy)
            root.setLevel(level)
        self.assertTrue(any("panneau" in x for x in seen))
        everything = "\n".join(texts + seen)
        for hidden in ("jeton-tres-secret", self.panel._token):
            self.assertNotIn(hidden, everything)
        self.assertIsNone(re.search(r"\b\d{17,19}\b", "\n".join(texts)), "identifiant Discord dans une réponse")

    async def test_unexpected_error_does_not_leak_details(self):
        await self.login()
        with mock.patch.object(self.backend, "state", side_effect=RuntimeError("chemin C:/secret")):
            async with self.http.get(self.base + "/api/state") as r:
                body = await r.text()
        self.assertEqual(r.status, 500)
        self.assertNotIn("secret", body)
        async with self.http.get(self.base + "/api/state") as r:
            self.assertEqual(r.status, 200, "le panneau doit survivre à l'erreur")


class BadInput(PanelCase):
    async def test_malformed_requests(self):
        await self.login()
        json_head = self.headers() | {"Content-Type": "application/json"}
        for data in (b"", b"{", b"\xff\xfe", b"[1]", b"null"):
            status, _ = await self.do("pause", headers=json_head, data=data)
            self.assertEqual(status, 400, data)
        status, _ = await self.do("pause", headers=json_head, data=json.dumps({"a": "x" * 20000}))
        self.assertEqual(status, 413)

    async def test_bad_parameters(self):
        await self.login()
        for action, params in [
            ("volume", {"value": 101}), ("volume", {"value": -1}), ("volume", {"value": "50"}), ("volume", {"value": True}),
            ("accept", {}), ("accept", {"id": "1"}), ("accept", {"id": [1]}), ("mode", {"mode": "tout"}),
            ("playlist", {"aid": 3}), ("playlist", {"aid": "x", "shuffle": "oui"}), ("search", {"q": "x" * 500}),
            ("station_auto", {"on": 1}), ("__init__", {}), ("run", {}),
        ]:
            with self.subTest(action=action, params=params):
                status, _ = await self.do(action, params)
                self.assertEqual(status, 400)
        self.assertEqual(self.bot.media.level, 0.62)

    async def test_hostile_titles_stay_plain_text(self):
        """La page reçoit le texte brut en JSON ; elle l'affiche avec textContent (voir StaticFiles)."""
        await self.login()
        async with self.http.get(self.base + "/api/state") as r:
            self.assertEqual(r.content_type, "application/json")
            titles = [q["title"] for q in (await r.json())["queue"]]
        self.assertIn("<img src=x onerror=alert(1)>", titles)


class StaticFiles(unittest.TestCase):
    def test_page_never_builds_html_from_text(self):
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        for danger in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
            self.assertNotIn(danger, js)

    def test_no_external_resource_nor_inline_script(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        css = (STATIC / "app.css").read_text(encoding="utf-8")
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        for text in (html, css, js):
            urls = set(re.findall(r"https?://[^\"' )]+", text)) - {"http://www.w3.org/2000/svg"}
            self.assertEqual(urls, set())
        self.assertNotIn("@import", css)
        self.assertEqual(re.findall(r"<script(?![^>]*\bsrc=)", html), [])
        self.assertIsNone(re.search(r"\son[a-z]+=|\sstyle=", html))

    def test_every_served_file_exists(self):
        for name, _ in FILES.values():
            self.assertTrue((STATIC / name).is_file(), name)


class Images(unittest.TestCase):
    def test_only_real_images(self):
        self.assertEqual(image_type(b"\x89PNG\r\n\x1a\n...."), "image/png")
        self.assertEqual(image_type(b"\xff\xd8\xff\xe0"), "image/jpeg")
        for bad in (b"", b"<svg onload=alert(1)>", b"<html>", b"RIFF1234WAVE"):
            self.assertIsNone(image_type(bad))

    def test_only_apple_covers(self):
        ok = "https://is1-ssl.mzstatic.com/image/600x600bb.jpg"
        self.assertEqual(remote_artwork(ok), ok.replace("600x600bb", "200x200bb"))
        for bad in (
            "", "http://is1-ssl.mzstatic.com/a.jpg", "https://evil.example/a.jpg", "https://mzstatic.com.evil.example/a",
            "javascript:alert(1)", "https://evilmzstatic.com/a.jpg", "https://[", "file:///C:/a.png",
        ):
            self.assertEqual(remote_artwork(bad), "", bad)


class Failures(PanelCase):
    async def test_port_already_taken(self):
        """Le bot continue, et le panneau revient tout seul quand le port se libère."""
        port = free_port()
        blocker = socket.socket()
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        blocker.bind(("127.0.0.1", port))
        blocker.listen()
        second = PanelServer(self.bot, port, self.backend)
        with mock.patch.object(server, "RETRY_SECONDS", 0.05):
            second.launch()  # ne lève rien
            await asyncio.sleep(0.2)
            self.assertIsNone(second._runner)
            self.assertFalse(second._task.done())
            self.assertTrue((await self.backend.run("pause", {}))["ok"])
            blocker.close()
            self.assertTrue(await until(lambda: second._runner is not None))
        await second.stop()

    async def test_broken_panel_does_not_stop_the_bot(self):
        with mock.patch.object(server, "PanelServer", side_effect=RuntimeError("cassé")):
            self.assertIsNone(start_panel(SimpleNamespace(bot=self.bot), self.bot.config))
        with mock.patch.object(PanelServer, "start", side_effect=RuntimeError("cassé")):
            second = PanelServer(self.bot, free_port(), self.backend)
            second.launch()
            await second._task  # se termine sans lever
        await second.stop()

    async def test_disabled_by_config(self):
        object.__setattr__(self.bot.config, "panel", False)
        self.assertIsNone(start_panel(SimpleNamespace(bot=self.bot), self.bot.config))


if __name__ == "__main__":
    unittest.main()
