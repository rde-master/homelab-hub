from app.sources.base import Candidate, SourceAdapter, SourceAuthError, SourceError
from app.sources.proxmox import ProxmoxAdapter
from app.sources.unifi import UnifiAdapter

_ADAPTERS = {
    "proxmox": ProxmoxAdapter,
    "unifi": UnifiAdapter,
}


def build_source_adapter(source_row: dict) -> SourceAdapter:
    cls = _ADAPTERS.get(source_row["kind"])
    if cls is None:
        raise ValueError(f"unbekannte Quellart: {source_row['kind']}")
    return cls(source_row)


__all__ = [
    "Candidate",
    "SourceAdapter",
    "SourceAuthError",
    "SourceError",
    "ProxmoxAdapter",
    "UnifiAdapter",
    "build_source_adapter",
]
