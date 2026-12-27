"""Chaque bouton du panneau, joué sur la fausse radio."""
from __future__ import annotations

import asyncio
import re
import unittest
from unittest import mock

from bot.applemusic_ui import UIError
from bot.panel.backend import NEEDS_BOT, BadRequest, Busy, operation_key
from bot.panel.server import STATIC

from .helpers import DemoCase, PanelCase, until


class Buttons(DemoCase):
    async def ok(self, action: str, **params) -> dict:
        res = await self.backend.run(action, params)
        self.assertTrue(res["ok"], res["message"])
        return res

    async def fails(self, action: str, text: str = "", **params) -> None:
        res = await self.backend.run(action, params)
        self.assertFalse(res["ok"])
        self.assertIn(text, res["message"])

    async def test_transport(self):
        await self.ok("pause")
        self.assertFalse(self.backend.state()["now"]["playing"])
        self.assertIsNotNone(self.bot.station.dj_paused_at, "une pause ne doit pas lancer la station")
        await self.ok("play")
        self.assertTrue(self.backend.state()["now"]["playing"])
        before = self.bot.media.track
        await self.ok("next")
        self.assertIsNot(self.bot.media.track, before)

    async def test_volume(self):
        self.assertIsNone(self.backend.state()["volume"])  # jamais inventé tant qu'il n'est pas lu
        await self.ok("volume")
        self.assertEqual(self.backend.state()["volume"], 62)
        await self.ok("volume", value=30)
        self.assertEqual(self.bot.media.level, 0.3)

    async def test_search_and_add(self):
        found = (await self.ok("search", q="nuit"))["data"]["tracks"]
        self.assertTrue(any(t["source"] == "catalog" for t in found))
        track = next(t for t in found if t["source"] == "catalog")
        await self.ok("request", id=track["id"])
        self.assertEqual(self.req(track["title"]).status, "queued")
        self.assertEqual(self.bot.media.queue[0].title, track["title"])
        await self.fails("request", "trop ancien", id="ct:inconnu")
        self.assertEqual(self.backend.quick_search("n"), [])

    async def test_accept_reject_remove(self):
        req = self.req("La gardienne du phare")
        await self.ok("accept", id=req.id)
        self.assertEqual(req.status, "queued")
        await self.fails("accept", "déjà été traitée", id=req.id)
        await self.ok("remove", id=req.id)
        self.assertEqual((req.status, req.skip_if_played), ("removed", True))
        other = self.req("Ondes courtes")
        await self.ok("reject", id=other.id)
        self.assertEqual(other.status, "rejected")
        await self.fails("remove", id=9999)

    async def test_failed_add_stays_visible(self):
        req = self.req("Capricieux")
        push = self.bot.ui.push_next
        self.bot.ui.push_next = lambda *a: (0, mock.Mock(side_effect=UIError("menu introuvable")))
        self.bot.ui.push_next.__name__ = "push_next"
        await self.fails("accept", "reste en attente", id=req.id)
        self.assertEqual(req.status, "pending")
        shown = next(q for q in self.backend.state()["queue"] if q["id"] == req.id)
        self.assertIn("menu introuvable", shown["note"])
        self.bot.ui.push_next = push
        await self.ok("done", id=req.id)
        self.assertEqual((req.status, req.pushed), ("queued", False))

    async def test_modes(self):
        for mode in ("auto", "manual", "approve"):
            await self.ok("mode", mode=mode)
            self.assertEqual((self.bot.request_mode, self.bot.store.get("request_mode")), (mode, mode))

    async def test_playlists(self):
        by_name = {p["name"]: p["aid"] for p in self.backend.playlists()}
        await self.ok("playlist", aid=by_name["Rap FR"])
        await self.ok("playlist", aid=by_name["Rap FR"], shuffle=True)
        await self.fails("playlist", "barre latérale", aid=by_name["Playlist en panne"])
        await self.fails("playlist", "introuvable", aid="autre")

    async def test_favorites(self):
        title = self.bot.now.title
        await self.ok("favorite", title=title)
        fav = next(f for f in self.backend.favorites() if f["title"] == title)
        await self.ok("unfavorite", key=fav["key"])
        self.assertFalse(any(f["title"] == title for f in self.backend.favorites()))
        await self.fails("favorite", "vient de changer", title="Un autre")

    async def test_favorite_right_after_next(self):
        """bot.now a jusqu'à 2 s de retard : le clic doit viser le morceau affiché, pas l'ancien."""
        await self.ok("next")
        shown = self.backend.state()["now"]["title"]
        await self.ok("favorite", title=shown)
        self.assertTrue(any(f["title"] == shown for f in self.backend.favorites()))

    async def test_station_and_stream(self):
        await self.ok("station_auto", on=False)
        self.assertFalse(self.bot.station.enabled)
        await self.ok("station_auto", on=True)
        await self.ok("stream_stop")
        self.assertFalse(self.backend.state()["stream"]["active"])
        await self.ok("stream_start")
        self.assertEqual(self.backend.state()["health"]["sound"]["level"], "ok")
        await self.ok("station")

    async def test_queue_and_reload(self):
        self.assertTrue((await self.ok("apple_queue"))["data"])
        await self.ok("reload")

    async def test_unknown_action(self):
        with self.assertRaises(BadRequest):
            await self.backend.run("autre", {})


class OneAtATime(DemoCase):
    speed = 0.05

    async def test_double_click(self):
        rid = self.req("Ondes courtes").id
        first = asyncio.create_task(self.backend.run("accept", {"id": rid}))
        await asyncio.sleep(0.02)
        with self.assertRaises(Busy):
            await self.backend.run("accept", {"id": rid})
        self.assertTrue((await first)["ok"])
        self.assertEqual([t.title for t in self.bot.media.queue].count("Ondes courtes"), 1)

    async def test_panel_and_discord_never_overlap_in_the_app(self):
        """Les deux passent par ui_call, donc par le même verrou."""
        inside = most = 0
        run = self.bot.ui.run

        async def watched(fn, *args):
            nonlocal inside, most
            inside += 1
            most = max(most, inside)
            try:
                return await run(fn, *args)
            finally:
                inside -= 1

        self.bot.ui.run = watched
        await asyncio.gather(
            self.backend.run("volume", {"value": 40}),
            self.backend.run("apple_queue", {}),
            self.backend.run("search", {"q": "nuit"}),
            self.bot.ui_call(self.bot.ui.list_playlists, idle_wait=0),  # comme une commande Discord
        )
        self.assertEqual(most, 1)
        self.assertIsNone(self.bot.ui_busy)


class ClosedWindow(PanelCase):
    speed = 0.05

    async def test_action_survives_a_closed_page(self):
        await self.login()
        req = self.req("Ondes courtes")
        call = asyncio.create_task(self.do("accept", {"id": req.id}))
        await until(lambda: self.bot.pushing is req)
        call.cancel()
        self.assertTrue(await until(lambda: req.status == "queued"))

    async def test_double_click_over_http(self):
        await self.login()
        body = {"id": self.req("Ondes courtes").id}
        codes = await asyncio.gather(self.do("accept", body), self.do("accept", body))
        self.assertEqual(sorted(c for c, _ in codes), [200, 409])


class Health(DemoCase):
    fault = "apple"

    async def test_apple_music_closed(self):
        s = self.backend.state()
        self.assertIsNone(s["now"])
        self.assertEqual(s["health"]["apple"]["level"], "bad")
        res = await self.backend.run("play", {})
        self.assertFalse(res["ok"])


class HealthDiscord(DemoCase):
    fault = "discord"

    async def test_discord_lost(self):
        s = self.backend.state()
        self.assertEqual(s["health"]["discord"]["level"], "bad")
        self.assertEqual(s["health"]["sound"]["level"], "bad")
        self.assertIsNone(s["listeners"])
        self.assertIsNotNone(s["now"], "Apple Music reste pilotable")


class HealthSound(DemoCase):
    fault = "son"

    async def test_silence_is_reported(self):
        h = self.backend.state()["health"]["sound"]
        self.assertEqual((h["level"], h["text"]), ("bad", "silence"))

    async def test_silence_is_reported_before_anyone_comes(self):
        """Seul dans le salon, le bot n'est pas chiffré : le silence passait inaperçu."""
        self.bot.streamer.e2ee_ok = lambda vc: False
        self.bot.listeners = lambda: []
        self.assertEqual(self.backend.state()["health"]["sound"]["text"], "silence")


class PageAndServerAgree(DemoCase):
    async def test_page_greys_what_the_server_refuses(self):
        js = (STATIC / "app.js").read_text("utf-8")
        listed = re.search(r"const NEEDS_BOT = new Set\(\[(.*?)\]\)", js).group(1)
        self.assertEqual(set(re.findall(r'"(\w+)"', listed)), set(NEEDS_BOT))

    async def test_every_button_has_an_action(self):
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        used = set(re.findall(r'data-act="(\w+)"', html)) | set(re.findall(r'\b(?:button|act)\("(\w+)"', js))
        self.assertGreater(len(used), 12)
        self.assertEqual(used - set(self.backend.actions), set())

    def test_same_width_for_three_columns(self):
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        css = (STATIC / "app.css").read_text(encoding="utf-8")
        width = re.search(r'wide = matchMedia\("(.+?)"\)', js).group(1)
        self.assertIn(f"@media {width} {{\n  main {{", css.replace("\r\n", "\n"))

    def test_operation_keys(self):
        """Mêmes exemples que keyOf() dans app.js."""
        self.assertEqual(operation_key("next", {}), "next:")
        self.assertEqual(operation_key("accept", {"id": 3}), "accept:3")
        self.assertEqual(operation_key("playlist", {"aid": "x", "shuffle": True}), "playlist:x:s")
        self.assertEqual(operation_key("request", {"key": "ab"}), "request:ab")


if __name__ == "__main__":
    unittest.main()
