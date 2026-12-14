"""Brücke zwischen den Modulen, die den Stand ändern (Update-Abruf, Backup-Abruf,
Abgleich, Ansible), und dem Zeitplan: `changed()` stößt die Übertragung an Home
Assistant an, ohne dass diese Module den Scheduler kennen müssen (der importiert
sie selbst — ein direkter Import wäre ein Kreis)."""
from __future__ import annotations


def changed() -> None:
    try:
        from app import attention
        attention.reset()   # die Zähler in der Seitenleiste gleich neu rechnen
    except Exception:  # noqa: BLE001
        pass
    try:
        from app import scheduler
        scheduler.push_homeassistant_soon()
    except Exception:  # noqa: BLE001 - eine Benachrichtigung darf den eigentlichen Vorgang nie stören
        pass
