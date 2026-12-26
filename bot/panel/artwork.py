"""Pochettes : type d'image et lecture dans les fichiers audio de la bibliothèque."""
from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from typing import Callable
from urllib.parse import urlparse

from ..library import Track

log = logging.getLogger(__name__)

MAX_BYTES = 6_000_000
CACHE_SIZE = 80


def image_type(data: bytes) -> str | None:
    """Type MIME d'après le contenu. Tout le reste est refusé (jamais de SVG ni de HTML)."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:2] == b"BM":
        return "image/bmp"
    return None


def remote_artwork(url: str) -> str:
    """Pochette hébergée par Apple, en petit. Toute autre adresse est ignorée."""
    try:
        u = urlparse(url or "")
    except ValueError:
        return ""
    if u.scheme != "https" or not (u.hostname or "").endswith(".mzstatic.com"):
        return ""
    return url.replace("600x600bb", "200x200bb")


def embedded_artwork(track: Track) -> bytes | None:
    """Pochette incluse dans le fichier (bloquant : à appeler dans un thread)."""
    import mutagen

    if not track.path:
        return None
    try:
        f = mutagen.File(track.path)
    except Exception:
        return None
    if f is None:
        return None
    for pic in getattr(f, "pictures", None) or []:  # FLAC
        return bytes(pic.data)
    tags = f.tags or {}
    try:
        for key in tags.keys():
            if key.startswith("APIC"):  # MP3
                return bytes(tags[key].data)
            if key == "covr" and tags[key]:  # M4A
                return bytes(tags[key][0])
    except Exception:
        log.debug("pochette illisible", exc_info=True)
    return None


class ArtCache:
    """Pochettes des fichiers, lues une à la fois hors de la boucle du bot."""

    def __init__(self, reader: Callable[[Track], bytes | None] = embedded_artwork):
        self.reader = reader
        self._cache: OrderedDict[str, bytes | None] = OrderedDict()
        self._lock = asyncio.Lock()

    async def get(self, track: Track) -> bytes | None:
        async with self._lock:
            if track.id not in self._cache:
                data = await asyncio.to_thread(self.reader, track)
                if data is not None and (len(data) > MAX_BYTES or image_type(data) is None):
                    data = None
                self._cache[track.id] = data
                while len(self._cache) > CACHE_SIZE:
                    self._cache.popitem(last=False)
            self._cache.move_to_end(track.id)
            return self._cache[track.id]
