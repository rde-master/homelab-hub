"""Gemeinsame Schnittstelle für Zieladapter. Zwei Umsetzungen: NPM und
Pi-hole (siehe npm.py, pihole.py). Ein Adapter kann lesen, anlegen,
ändern, löschen — und meldet für den Abgleich einen normalisierten
Zustand zurück.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional


class AdapterError(Exception):
    """Ziel war nicht erreichbar oder hat mit einem Fehler geantwortet."""


class AuthError(AdapterError):
    """Anmeldung am Ziel ist fehlgeschlagen."""


class NoCertificateError(AdapterError):
    """Kein zum Namen passendes Zertifikat auf dem Ziel gefunden (NPM)."""


@dataclass
class RemoteObject:
    """Normalisierter Ist-Zustand eines einzelnen Objekts auf einem Ziel."""

    remote_id: str
    name: str
    fields: dict[str, Any] = field(default_factory=dict)
    # Weitere Namen desselben Objekts (NPM: zusätzliche Domains eines Proxy
    # Hosts) — nur für die Suche nach einem Namen, nicht für den Abgleich.
    aliases: list[str] = field(default_factory=list)


class TargetAdapter(ABC):
    kind: str

    def __init__(self, target_row: dict):
        self.target_id = target_row["id"]
        self.label = target_row["label"]
        self.url = target_row["url"].rstrip("/")
        self.username = target_row.get("username")
        self._secret_encrypted = target_row["secret"]

    @property
    def secret(self) -> str:
        from app import settings
        return settings.decrypt_for(self._secret_encrypted, AdapterError, self.label)

    @abstractmethod
    def test_connection(self) -> tuple[bool, str]:
        """Erreichbarkeitsprüfung ohne Schreibzugriff."""

    @abstractmethod
    def applies_to(self, entry: dict) -> bool:
        """Ob dieser Eintrag grundsätzlich zum Zieltyp dieses Adapters gehört."""

    @abstractmethod
    def list_state(self) -> list[RemoteObject]:
        """Ist-Zustand aller Objekte auf diesem Ziel, unabhängig davon, ob
        sie von Homelab Hub verwaltet werden."""

    @abstractmethod
    def needs_update(self, entry: dict, current: RemoteObject) -> bool:
        """Ob der Sollzustand von `entry` vom Ist-Zustand `current` abweicht."""

    @abstractmethod
    def create(self, entry: dict) -> str:
        """Legt das Objekt an und liefert die neue `remote_id`."""

    @abstractmethod
    def update(self, entry: dict, remote_id: str) -> str:
        """Ändert das Objekt und liefert seine (ggf. neue) `remote_id`.

        Bei NPM bleibt die numerische ID stabil. Bei Pi-hole *ist* der
        Record die Zeichenkette `ip name` — ändert sich die IP, ändert
        sich auch die `remote_id`, und die Änderung läuft intern als
        Löschen plus Anlegen.
        """

    @abstractmethod
    def delete(self, remote_id: str) -> None:
        ...

    def entry_values(self, obj: RemoteObject) -> dict:
        """Eintragswerte, die sich aus dem Ist-Zustand `obj` ableiten
        lassen (`target_address`, `target_port`, `scheme`, ggf. `options`).
        Nur Schlüssel, die das Ziel tatsächlich kennt — alles andere bleibt
        beim Übernehmen am Eintrag unverändert.
        """
        f = obj.fields
        values = {
            "target_address": f.get("forward_host") or f.get("ip"),
            "target_port": f.get("forward_port"),
            "scheme": f.get("forward_scheme"),
        }
        return {k: v for k, v in values.items() if v is not None}

    def diff(self, entry: dict, current: RemoteObject) -> dict[str, tuple[Any, Any]]:
        """Felder, in denen der Eintrag vom Ziel abweicht: `{feld: (soll, ist)}`.
        Nur Lesen, ändert nichts.
        """
        ist = self.entry_values(current)
        return {
            k: (entry.get(k), v)
            for k, v in ist.items()
            if k != "options" and entry.get(k) != v
        }

    def close(self) -> None:
        """Optionales Aufräumen (offene HTTP-Verbindungen)."""
