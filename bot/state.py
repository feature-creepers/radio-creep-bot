"""Petit stockage JSON persistant (file des demandes, ID du message épinglé, mode...)."""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


class JsonStore:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {}
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("contenu inattendu")
                self.data = data
            except (OSError, ValueError):  # ValueError : JSON ou encodage abîmé (coupure de courant)
                log.exception("state illisible, on repart de zéro (copie en .bak)")
                try:
                    path.replace(path.with_suffix(".bak"))
                except OSError:
                    log.exception("copie de secours impossible")

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        # Sous Windows, une sauvegarde ou un antivirus peut tenir le fichier un court instant
        for attempt in range(4):
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                if attempt == 3:
                    # L'état reste bon en mémoire : la prochaine écriture le reprendra en entier
                    log.error("écriture de %s impossible (fichier occupé)", self.path.name)
                    return
                time.sleep(0.05)
