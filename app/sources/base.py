"""Gemeinsame Schnittstelle für Quelladapter (Phase 2, Abschnitt 17 des
Plans). Anders als ein Zieladapter (app/targets/) wird hier gelesen — auf
Anforderung, ohne Zwischenspeicherung und ohne jede Beziehung zum
Abgleichlauf. Einzige Ausnahme: der Proxmox-Adapter kann Gäste auf Klick
steuern (app/proxmox_actions.py).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional


class SourceError(Exception):
    """Quelle war nicht erreichbar oder hat mit einem Fehler geantwortet."""


class SourceAuthError(SourceError):
    """Anmeldung an der Quelle ist fehlgeschlagen."""


@dataclass
class Candidate:
    """Ein Vorschlag aus einer Quelle, bereit zur Übernahme als
    `host`-Eintrag."""

    name: str
    group: str
    status: str
    ip: Optional[str] = None
    mac: Optional[str] = None
    note: str = ""
    # Stabile Kennung innerhalb der Quelle (Proxmox: VM-/CT-ID, UniFi: MAC).
    # Anders als der Name ändert sie sich nicht, wenn jemand umbenennt.
    ref: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)


class SourceAdapter(ABC):
    kind: str

    def __init__(self, source_row: dict):
        self.source_id = source_row["id"]
        self.label = source_row["label"]
        self.url = source_row["url"].rstrip("/")
        self.username = source_row.get("username")
        self.verify_tls = bool(source_row.get("verify_tls"))
        self._secret_encrypted = source_row["secret"]

    @property
    def secret(self) -> str:
        from app import settings
        return settings.decrypt_for(self._secret_encrypted, SourceError, self.label)

    @abstractmethod
    def test_connection(self) -> tuple[bool, str]:
        ...

    @abstractmethod
    def list_candidates(self) -> list[Candidate]:
        ...

    def close(self) -> None:
        """Optionales Aufräumen (offene HTTP-Verbindungen)."""
