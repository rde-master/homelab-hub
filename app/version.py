"""Versionsnummer (SemVer) aus `app/VERSION` — die einzige Stelle, an der
sie gepflegt wird. Im Container kommt optional der Git-Stand als
`APP_BUILD` dazu (siehe Dockerfile/CI), nur zur Anzeige.
"""
from __future__ import annotations

import os
from pathlib import Path

VERSION = (Path(__file__).parent / "VERSION").read_text(encoding="utf-8").strip()
BUILD = os.environ.get("APP_BUILD", "").strip()
