"""Release-Notes für ein GitHub-Release als Markdown.

    python tools/release_notes.py 0.51.3 [--previous 0.51.2] > notes.md

Inhalt:
- „Neu“: die Einträge aus `app/whatsnew.py` aller Versionen nach der vorigen bis
  einschließlich dieser (dieselben Texte wie im Fenster „Was ist neu“),
- „Änderungen“: die Commit-Betreffe seit dem Tag der vorigen Version,
- „Docker-Image“: der Pull-Befehl für genau diese Version.

`whatsnew.py` wird nur gelesen (ast), nicht importiert — das Skript braucht weder
Abhängigkeiten noch `SECRET_KEY`. Ohne `--previous` gilt das nächstältere Tag
`v*` vor dieser Version als vorige Version.
"""
from __future__ import annotations

import argparse
import ast
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "ghcr.io/rde-master/homelab-hub"


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", version)[:3])


def load_releases(path: Path = ROOT / "app" / "whatsnew.py") -> list[dict]:
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        target = node.target if isinstance(node, ast.AnnAssign) else (node.targets[0] if isinstance(node, ast.Assign) else None)
        if getattr(target, "id", None) == "RELEASES":
            return ast.literal_eval(node.value)
    return []


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False).stdout.strip()


def previous_version(version: str) -> str | None:
    """Höchstes Tag `vX.Y.Z` unterhalb von `version`."""
    older = [t[1:] for t in _git("tag", "--list", "v*").split() if re.fullmatch(r"v\d+\.\d+\.\d+", t)
             and _key(t[1:]) < _key(version)]
    return max(older, key=_key) if older else None


def commit_subjects(version: str, previous: str | None) -> list[str]:
    """Commit-Betreffe von der vorigen Version bis zu dieser (Tag oder, falls noch
    nicht getaggt, HEAD). Ohne vorige Version oder ohne deren Tag: nur der
    Commit dieser Version."""
    end = f"v{version}" if _git("tag", "--list", f"v{version}") else "HEAD"
    known = previous and _git("tag", "--list", f"v{previous}")
    span = f"v{previous}..{end}" if known else f"-1 {end}"
    return [s for s in _git("log", "--format=%s", *span.split()).splitlines() if s]


def render(version: str, previous: str | None, releases: list[dict], subjects: list[str]) -> str:
    lower = _key(previous) if previous else _key(version)
    news = [r for r in releases if lower < _key(r["version"]) <= _key(version)
            or (not previous and r["version"] == version)]
    out: list[str] = []
    for rel in sorted(news, key=lambda r: _key(r["version"]), reverse=True):
        out.append(f"## Neu in {rel['version']}: {rel['title']}\n")
        for _icon, title, text, _path in rel["items"]:
            out.append(f"- **{title}** — {text}")
        out.append("")
    if subjects:
        out.append("## Änderungen\n")
        out.extend(f"- {s}" for s in subjects)
        out.append("")
    if not previous:
        out.append("Erste Veröffentlichung auf GitHub. Den Funktionsumfang beschreibt die README.\n")
    out.append("## Docker-Image\n")
    out.append(f"```bash\ndocker pull {IMAGE}:{version}\n```")
    return "\n".join(out) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("version")
    parser.add_argument("--previous", help="vorige Version (ohne v); Vorgabe: nächstältes Tag")
    args = parser.parse_args()
    previous = args.previous or previous_version(args.version)
    print(render(args.version, previous, load_releases(), commit_subjects(args.version, previous)), end="")


if __name__ == "__main__":
    main()
