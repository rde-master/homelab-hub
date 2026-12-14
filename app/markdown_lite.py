"""Kleine, sichere Darstellung von Markdown — für Texte aus fremder Hand (Versionshinweise
von GitHub). Alles wird zuerst maskiert; danach entstehen nur die Elemente, die hier
ausdrücklich gebaut werden: Überschriften, Listen, Absätze, Code, fett/kursiv und Links
auf http(s)-Adressen. HTML im Text bleibt als Text sichtbar, Bilder werden zu Links
(der Browser lädt nichts von fremden Servern nach).
"""
from __future__ import annotations

import re
from typing import Optional

from markupsafe import Markup, escape

_COMMENT = re.compile(r"<!--.*?-->", re.S)
_CODE = re.compile(r"`([^`\n]+)`")
_IMAGE = re.compile(r"!\[([^\]\n]*)\]\((https?://[^\s)]+)\)")
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
_BARE = re.compile(r"(?<![\"'>=/\w])(https?://[^\s<)]+[^\s<).,;:!?])")
_BOLD = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
_ITALIC = re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])")
_ISSUE = re.compile(r"(?<![\w&/])#(\d{1,7})\b")
_GITHUB_REF = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/(?:pull|issues)/(\d+)")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_NUMBER = re.compile(r"^(\s*)\d{1,3}[.)]\s+(.*)$")
_RULE = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")


def _link(url: str, text: str) -> str:
    return f'<a href="{url}" target="_blank" rel="noopener noreferrer" class="link">{text}</a>'


def _short(url: str) -> str:
    """Adressen von Pull Requests und Issues auf GitHub kurz zeigen (#123), wie GitHub selbst."""
    found = _GITHUB_REF.fullmatch(url)
    return f"#{found.group(1)}" if found else url


def _inline(text: str, repo: Optional[str]) -> str:
    """Eine Zeile: maskieren, dann Code, Links, Hervorhebungen. Code bleibt unangetastet."""
    safe = str(escape(text))
    kept: list[str] = []

    def keep(html: str) -> str:
        kept.append(html)
        return f"\x00{len(kept) - 1}\x00"

    safe = _CODE.sub(lambda m: keep(f"<code>{m.group(1)}</code>"), safe)
    safe = _IMAGE.sub(lambda m: keep(_link(m.group(2), "Bild" + (f": {m.group(1)}" if m.group(1) else ""))), safe)
    safe = _LINK.sub(lambda m: keep(_link(m.group(2), m.group(1))), safe)
    safe = _BARE.sub(lambda m: keep(_link(m.group(1), _short(m.group(1)))), safe)
    if repo:
        safe = _ISSUE.sub(lambda m: keep(_link(f"https://github.com/{repo}/issues/{m.group(1)}", f"#{m.group(1)}")), safe)
    safe = _BOLD.sub(r"<strong>\2</strong>", safe)
    safe = _ITALIC.sub(r"<em>\1</em>", safe)
    return re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], safe)


def render(text: Optional[str], repo: Optional[str] = None) -> Markup:
    """Markdown als HTML. `repo` („besitzer/name“) macht aus „#123“ einen Link auf GitHub."""
    lines = _COMMENT.sub("", str(text or "").replace("\r\n", "\n").replace("\x00", "")).split("\n")
    out: list[str] = []
    paragraph: list[str] = []
    list_tag: Optional[str] = None
    fence: Optional[list[str]] = None

    def close_paragraph() -> None:
        if paragraph:
            out.append("<p>" + "<br>".join(paragraph) + "</p>")
            paragraph.clear()

    def close_list() -> None:
        nonlocal list_tag
        if list_tag:
            out.append(f"</{list_tag}>")
            list_tag = None

    for line in lines:
        if fence is not None:
            if line.strip().startswith("```"):
                out.append("<pre><code>" + str(escape("\n".join(fence))) + "</code></pre>")
                fence = None
            else:
                fence.append(line)
            continue
        if line.strip().startswith("```"):
            close_paragraph()
            close_list()
            fence = []
            continue
        if not line.strip():
            close_paragraph()
            close_list()
            continue
        heading, bullet, number = _HEADING.match(line), _BULLET.match(line), _NUMBER.match(line)
        if heading:
            close_paragraph()
            close_list()
            level = min(6, len(heading.group(1)) + 2)   # „#“ im Text ist höchstens eine Zwischenüberschrift der Seite
            out.append(f"<h{level}>{_inline(heading.group(2), repo)}</h{level}>")
        elif _RULE.match(line):
            close_paragraph()
            close_list()
            out.append("<hr>")
        elif bullet or number:
            close_paragraph()
            tag = "ul" if bullet else "ol"
            if list_tag != tag:
                close_list()
                out.append(f"<{tag}>")
                list_tag = tag
            found = bullet or number
            nested = ' class="md-nested"' if len(found.group(1)) >= 2 else ""
            out.append(f"<li{nested}>{_inline(found.group(2), repo)}</li>")
        elif list_tag and line.startswith((" ", "\t")) and out and out[-1].endswith("</li>"):
            out[-1] = out[-1][:-5] + " " + _inline(line.strip(), repo) + "</li>"   # Fortsetzung des Listenpunkts
        else:
            close_list()
            paragraph.append(_inline(line.strip(), repo))
    if fence is not None:
        out.append("<pre><code>" + str(escape("\n".join(fence))) + "</code></pre>")
    close_paragraph()
    close_list()
    return Markup("\n".join(out))
