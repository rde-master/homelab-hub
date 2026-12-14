from app.targets.base import AdapterError, AuthError, NoCertificateError, RemoteObject, TargetAdapter
from app.targets.npm import NPMAdapter
from app.targets.pihole import PiholeAdapter

_ADAPTERS = {
    "npm": NPMAdapter,
    "pihole": PiholeAdapter,
}


def build_adapter(target_row: dict) -> TargetAdapter:
    cls = _ADAPTERS.get(target_row["kind"])
    if cls is None:
        raise ValueError(f"unbekannte Zielart: {target_row['kind']}")
    return cls(target_row)


__all__ = [
    "AdapterError",
    "AuthError",
    "NoCertificateError",
    "RemoteObject",
    "TargetAdapter",
    "NPMAdapter",
    "PiholeAdapter",
    "build_adapter",
]
