"""Protokollierung. Jedes Ereignis geht in die Tabelle `audit` und nach
stdout, mit einem Maskierungsfilter, der Geheimnisse an keiner Stelle
durchlässt — auch nicht als alter Wert bei einer Änderung.
"""
from __future__ import annotations

import json
import sys
from typing import Any, Optional

from app import models

# Feldnamen, deren Werte niemals im Klartext protokolliert werden.
SENSITIVE_KEYS = {
    "password", "password_hash", "secret", "token", "hash",
    "sid", "csrf", "secret_key", "x-ftl-sid", "x-ftl-csrf",
    "authorization", "identity_secret",
}

CATEGORIES = {"auth", "entries", "targets", "sources", "dashboards", "termix", "dockhand", "ansible", "uptimekuma", "dashy", "ipam", "backup", "homeassistant", "pihole", "settings", "sync", "system", "widgets", "github", "pushover", "notify", "mcp"}


def _is_sensitive(key: str) -> bool:
    k = key.lower()
    return any(s in k for s in SENSITIVE_KEYS)


def mask(value: Any) -> Any:
    """Rekursiv: Werte sensibler Schlüssel werden durch einen Hinweis
    ersetzt, dass sich der Wert geändert hat, nie durch den Wert selbst.
    """
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if _is_sensitive(str(k)):
                out[k] = "***geändert***" if v not in (None, "") else v
            else:
                out[k] = mask(v)
        return out
    if isinstance(value, list):
        return [mask(v) for v in value]
    return value


def log(category: str, event: str, actor: Optional[str] = None, **detail: Any) -> None:
    if category not in CATEGORIES:
        raise ValueError(f"unbekannte Kategorie: {category}")
    safe_detail = mask(detail)
    models.insert_audit(category, event, actor, safe_detail)
    line = {
        "category": category,
        "event": event,
        "actor": actor,
        "detail": safe_detail,
    }
    print(json.dumps(line, ensure_ascii=False), file=sys.stdout, flush=True)
