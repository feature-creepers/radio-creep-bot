"""Derniers avertissements et erreurs, gardés en mémoire pour le panneau de contrôle.

Le fichier logs/bot.log reste la référence. Ici : une ligne par problème, les répétitions sont
regroupées, et tout ce qui ressemble à un secret ou à un identifiant est masqué."""
from __future__ import annotations

import logging
import re
import threading
from collections import OrderedDict

_MASKS = [
    (re.compile(r"[\w-]{20,}\.[\w-]{5,8}\.[\w-]{20,}"), "[jeton masqué]"),  # jeton Discord
    (re.compile(r"(?i)\b(token|authorization|password|secret|session_id)\b(\s*[=:]\s*)\S+"), r"\1\2[masqué]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[e-mail masqué]"),
    (re.compile(r"<[@#][!&]?\d+>"), "[Discord]"),
    (re.compile(r"\b\d{15,20}\b"), "[id]"),  # identifiant Discord
    (re.compile(r"(?i)[a-z]:[\\/]+users[\\/]+[^\\/\s'\"]+"), "~"),
]
_NUMBERS = re.compile(r"\d+([.,]\d+)?")


def redact(text: str) -> str:
    for pattern, repl in _MASKS:
        text = pattern.sub(repl, text)
    return text


class RecentProblems(logging.Handler):
    def __init__(self, size: int = 20):
        super().__init__(level=logging.WARNING)
        self.size = size
        self._items: OrderedDict[tuple, dict] = OrderedDict()
        self._guard = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = redact(record.getMessage())[:300]
            # même message à des nombres près (« figé 153 ms », « figé 210 ms ») : une seule ligne
            key = (record.name, record.levelno, _NUMBERS.sub("#", text))
            with self._guard:
                count = self._items.pop(key, {}).get("count", 0) + 1
                self._items[key] = {
                    "at": record.created,
                    "level": "error" if record.levelno >= logging.ERROR else "warning",
                    "text": text,
                    "count": count,
                }
                while len(self._items) > self.size:
                    self._items.popitem(last=False)
        except Exception:
            self.handleError(record)

    def latest(self) -> list[dict]:
        """Du plus récent au plus ancien."""
        with self._guard:
            return [dict(x) for x in reversed(self._items.values())]


RECENT = RecentProblems()
