"""Was ist neu: die Neuerungen je Version, für die Seite `/whatsnew` und das Fenster,
das nach einem Update einmalig aufgeht.

`RELEASES` wird von Hand gepflegt, neueste Version zuerst — ein Eintrag je Version
mit neuen Funktionen (Fehlerkorrekturen brauchen keinen). Die Texte richten sich an
den, der den Hub benutzt: was es jetzt gibt und wo man es findet, nicht wie es gebaut ist.

Was ein Benutzer schon gesehen hat, steht in `users.seen_version`. Das Fenster zeigt
die Versionen danach, höchstens `POPUP_RELEASES`; wer es schließt oder die Seite öffnet,
hat alles bis zur laufenden Version gesehen. Ein frisch angelegter Benutzer bekommt
kein Fenster — für ihn ist alles neu.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from app import models, version

POPUP_RELEASES = 3

# Punkt: (Symbol, Titel, Text, Pfad im Hub oder None)
RELEASES: list[dict] = [
    {"version": "0.57.0", "date": "2026-12-26", "title": "Speichern und abgleichen", "items": [
        ("refresh-cw", "Sofort in Pi-hole und Proxy",
         "Neben „Speichern“ steht bei Diensten und Maschinen „Speichern & abgleichen“: Der Eintrag landet gleich "
         "in Pi-hole und Nginx Proxy Manager, ohne auf den nächsten Abgleich zu warten — nur dieser eine, mit "
         "Fortschritt und einer Meldung je Ziel.", "/list"),
    ]},
    {"version": "0.56.0", "date": "2026-12-26", "title": "MCP-Dienst", "items": [
        ("bot", "Claude und Co. steuern den Hub",
         "Integrationen → MCP-Dienst: Der Hub ist jetzt ein MCP-Server. Claude Desktop, Claude Code und andere "
         "Clients lesen den Zustand des Heimnetzes und steuern Einträge, Proxmox, Container, Ansible, Updates, "
         "Pi-hole, Backups und mehr — über gut 60 Werkzeuge.", "/mcp/settings"),
        ("sliders-horizontal", "Du bestimmst, was erlaubt ist",
         "Je Bereich Lesen und Ändern getrennt, jedes Werkzeug einzeln schaltbar, ab Werk nur Lesen. Spürbare "
         "Änderungen kommen zuerst als Vorschau und laufen erst nach Bestätigung.", "/mcp/settings#werkzeuge"),
        ("key-round", "Tokens je Client",
         "Jeder Client bekommt sein eigenes Token mit eigenen Rechten und Ablaufdatum, jederzeit widerrufbar. "
         "Alle Aufrufe sind auf der Seite und im Protokoll nachvollziehbar.", "/mcp/settings#tokens"),
    ]},
    {"version": "0.55.0", "date": "2026-12-26", "title": "Container-Assistent", "items": [
        ("box", "Neue LXC-Container aus dem Hub",
         "Betrieb → Container anlegen: Knoten, Template, Ressourcen, Netzwerk und Zugang in einem Formular — "
         "der Container wird angelegt, gestartet und als Maschine eingetragen, auf Wunsch mit SSH, Docker, "
         "Dockhand und Uptime-Kuma-Monitor. Jeder Schritt ist im Auftrag mit Protokoll zu sehen.", "/lxc/new"),
        ("bookmark-check", "Vorgemerkte IPs zur Auswahl",
         "Die für Neues vorgemerkten Adressen stehen im Assistenten ganz oben, Präfix, Gateway und VLAN kommen "
         "aus der Kategorie. In der Liste der Vormerkungen führt „als Container“ direkt hinein.", "/ipam#vorgemerkt"),
        ("sliders-horizontal", "Eigene Profile",
         "Kerne, RAM, Swap und Festplatte als Profile speichern und im Assistenten mit einem Klick übernehmen.",
         "/lxc/profiles"),
    ]},
    {"version": "0.54.0", "date": "2026-12-26", "title": "IP-Adressen für Neues vormerken", "items": [
        ("bookmark-plus", "Adressen vormerken",
         "Unter IP-Adressen lassen sich Adressen für eine neue Maschine, einen Dienst oder ein Gerät freihalten — "
         "die nächste freie einer Kategorie mit einem Klick (auch mehrere auf einmal) oder eine bestimmte, "
         "mit „geplant bis“ und Notiz.", "/ipam#vorgemerkt"),
        ("bookmark", "Eigens gekennzeichnet",
         "Vorgemerkte Adressen sind violett markiert: eigene Kennzahl, schraffiert im Auslastungsbalken, "
         "hervorgehobene Zeilen in der Kategorie und eine eigene Liste mit Zustand (offen, eingelöst, überfällig, "
         "im Netz schon benutzt).", "/ipam"),
        ("bookmark-check", "Wird beim Anlegen eingelöst",
         "„Eintrag anlegen“ füllt Adresse und Namen vor, das Formular für neue Einträge schlägt offene "
         "Vormerkungen vor. Ist der Eintrag angelegt, verschwindet die Vormerkung; übrig gebliebene und "
         "überfällige meldet der Handlungsbedarf.", "/ipam#vorgemerkt"),
    ]},
    {"version": "0.53.0", "date": "2026-12-19", "title": "Pi-hole-Updates", "items": [
        ("package-check", "Pi-holes aus dem Hub aktualisieren",
         "Neuer Reiter „Updates“ unter Pi-hole-Sync: Versionsstand aller Pi-holes, und ein Klick aktualisiert sie "
         "nacheinander — Replikas zuerst, der Master zuletzt. Nach jedem prüft der Hub, ob es wieder antwortet; "
         "geht etwas schief, bleiben die übrigen unangetastet.", "/pihole/updates"),
        ("play", "Über Ansible oder Dockhand",
         "Installationen auf Maschine oder LXC per eingebautem Ansible-Playbook (pihole -up, auf Wunsch mit "
         "Proxmox-Snapshot vorher und Gravity danach), Pi-holes in Docker per neuem Image über Dockhand.", "/pihole/updates"),
        ("calendar-clock", "Automatisch nach Zeitplan",
         "Der Stand wird regelmäßig geprüft; eingeschaltet aktualisiert der Hub zum gewählten Zeitpunkt — nur, "
         "wenn ein Update da ist.", "/pihole/updates"),
        ("triangle-alert", "Im Handlungsbedarf und überall sonst",
         "Verfügbare Pi-hole-Updates erscheinen als Kachel mit „Pi-hole aktualisieren“, in Benachrichtigungen, "
         "im Updates-Reiter der Maschine und in der Navigation.", "/attention"),
    ]},
    {"version": "0.52.0", "date": "2026-12-14", "title": "Handlungsbedarf als Kacheln", "items": [
        ("layout-grid", "Kacheln mit Ein-Klick-Lösung",
         "Jeder offene Punkt steht als Kachel mit allen nötigen Angaben und einem Knopf, der ihn direkt löst — "
         "Updates einspielen, Container aktualisieren, Gerät bestätigen, Lauf neu starten, Snapshot anlegen.", "/attention"),
        ("pencil", "Direkt in die Bearbeiten-Ansicht",
         "Der Stift auf jeder Kachel (und in jeder Zeile der Liste) öffnet den betroffenen Eintrag oder Job.", "/attention"),
        ("list", "Liste umschaltbar",
         "Die kompakte Liste gibt es weiter — oben rechts umschalten, die Wahl bleibt gespeichert.", "/attention?ansicht=liste"),
    ]},
    {"version": "0.51.0", "date": "2026-12-12", "title": "Eigenes Logo", "items": [
        ("sparkles", "Logo, Favicon und App-Icon",
         "Homelab Hub hat ein eigenes Logo — im Browser-Tab, in Lesezeichen, als Symbol auf dem Startbildschirm "
         "von Handy und Tablet und als installierbare Web-App.", None),
    ]},
    {"version": "0.50.0", "date": "2026-12-11", "title": "Datei-Backup und Dockhand-Backup", "items": [
        ("folder", "Datei-Backup der Maschinen",
         "Ordner einer Maschine nach Zeitplan auf ein SMB- oder NFS-Share spiegeln — nur Geändertes wird kopiert, "
         "überschriebene und gelöschte Dateien bleiben in Versionsordnern. Gelesen wird per SFTP mit den Ansible-Zugangsdaten.",
         "/backup/files"),
        ("container", "Dockhand-Backups steuern",
         "Sicherungen, Ziele, Wartung, Snapshots und Wiederherstellung von Dockhand aus dem Hub — der Zeitplan liegt im Hub.",
         "/backup/dockhand"),
        ("history", "Backup-Historie mit vollständigem Log",
         "Jeder Lauf mit Live-Log, Abbrechen und Download. Fehlgeschlagene Läufe stehen unter Handlungsbedarf; als Benachrichtigung "
         "„Sicherungslauf fehlgeschlagen“ unter Benachrichtigungen anhaken.", "/backup/history"),
    ]},
    {"version": "0.49.0", "date": "2026-12-01", "title": "Gruppen in der 3D-Übersicht", "items": [
        ("server", "Gestrichelter Rahmen je Art",
         "Plattformen derselben Art – etwa alle Proxmox-Hosts – stehen nebeneinander in einem gestrichelten Rahmen mit Schild.", "/"),
    ]},
    {"version": "0.48.1", "date": "2026-11-29", "title": "Flüssigere 3D-Übersicht", "items": [
        ("scan-search", "Nicht Erfasstes als Platz",
         "Auf der ganzen Karte steht nicht Erfasstes als gestrichelter Platz; die durchsichtigen Kästchen wachsen erst im gewählten Bereich hoch.", "/"),
        ("sparkles", "Weniger Rechenarbeit",
         "Ausgeblendete Bereiche fallen ganz aus der Szene, und beim Drehen, Ziehen und Zoomen stehen die Lichter kurz still.", None),
    ]},
    {"version": "0.48.0", "date": "2026-11-28", "title": "Benachrichtigungen an einer Stelle", "items": [
        ("bell", "Was über welchen Weg gemeldet wird",
         "Unter Betrieb → Benachrichtigungen stehen alle Wege — E-Mail, Pushover, Home Assistant — und für jeden "
         "Anlass ein Haken je Weg.", "/notifications"),
        ("mail", "E-Mail",
         "Neu als dritter Weg: über einen beliebigen SMTP-Server, alles eines Durchgangs in einer Nachricht.",
         "/notifications"),
        ("calendar-clock", "Regelmäßige Statusmeldungen",
         "Frei zusammengestellte Berichte — täglich, an bestimmten Wochentagen, monatlich oder alle paar Stunden. "
         "Inhalte aus allem, was der Hub weiß, auf Bereiche beschränkbar, wahlweise nur bei Handlungsbedarf.",
         "/notifications"),
    ]},
    {"version": "0.47.0", "date": "2026-11-28", "title": "Snapshots", "items": [
        ("camera", "Gibt es regelmäßig Snapshots?",
         "Unter Betrieb → Snapshots steht für jeden Proxmox-Gast der letzte Snapshot und sein Rhythmus. Bleibt ein "
         "gewohnter Snapshot aus, steht das unter „Handlungsbedarf“ und kommt als Benachrichtigung.", "/snapshots"),
        ("calendar-clock", "Zeitpläne",
         "Der Hub legt auf Wunsch selbst regelmäßig Snapshots an — stündlich, täglich oder wöchentlich — und räumt "
         "seine eigenen alten wieder ab.", "/snapshots"),
    ]},
    {"version": "0.46.0", "date": "2026-11-28", "title": "Abhängigkeiten", "items": [
        ("waypoints", "Was braucht was?",
         "Am Eintrag lässt sich hinterlegen, was er braucht (Reiter „Abhängigkeiten“) — etwa die Datenbank und "
         "das NAS. Ein Dienst braucht ohnehin die Maschine, auf der er läuft.", None),
        ("triangle-alert", "Ein Ausfall, eine Meldung",
         "Fällt etwas aus, ist alles, was es braucht, als „betroffen“ markiert. Handlungsbedarf und "
         "Benachrichtigungen nennen die Ursache mit „betrifft auch …“ statt jede Folge einzeln.", "/attention"),
    ]},
    {"version": "0.45.0", "date": "2026-11-28", "title": "Proxmox-Gäste steuern", "items": [
        ("server", "Starten, herunterfahren, neu starten",
         "Der neue Reiter „Proxmox“ an einer Maschine zeigt ihren Gast und steuert ihn — nur auf Klick und nach "
         "Rückfrage. Das API-Token braucht dafür zusätzliche Rechte; der Reiter nennt die Befehle.", None),
        ("archive", "Snapshots",
         "Snapshots lassen sich im Reiter anlegen — und im Reiter „Updates“ automatisch vor einem Paket-Update.", None),
    ]},
    {"version": "0.44.0", "date": "2026-11-28", "title": "Wake-on-LAN", "items": [
        ("power", "Maschinen aufwecken",
         "Schlafende Maschinen lassen sich aus der Übersicht und von ihrer Seite aus starten. Die MAC-Adresse "
         "kommt aus UniFi oder wird an der Maschine eingetragen; der Hub muss im selben Netz stehen.", "/"),
    ]},
    {"version": "0.43.0", "date": "2026-11-28", "title": "Versionshinweise im Hub", "items": [
        ("git-branch", "Was ist neu in der neuen Version?",
         "Der Reiter „GitHub“ eines Dienstes zeigt die Versionshinweise des Projekts gleich mit. Wird der "
         "verknüpfte Container über den Hub aktualisiert, vermerkt der Hub die neue Version selbst als "
         "installiert.", None),
    ]},
    {"version": "0.42.0", "date": "2026-11-28", "title": "Neue Geräte im Netz", "items": [
        ("wifi", "Der Hub merkt sich, was im Netz ist",
         "Jedes Gerät, das UniFi sieht, steht unter „Geräte im Netz“. Taucht ein unbekanntes auf, erscheint es "
         "dort als neu — bis du es abhakst oder als Maschine aufnimmst.", "/devices"),
        ("bell", "Meldung bei neuen Geräten",
         "Neue Geräte stehen unter „Handlungsbedarf“ und kommen auf Wunsch über Pushover und Home Assistant "
         "(dort „Neues Gerät im Netz“ ankreuzen).", "/pushover"),
    ]},
    {"version": "0.41.0", "date": "2026-11-28", "title": "Benachrichtigungen über Pushover", "items": [
        ("bell", "Meldungen direkt aufs Handy",
         "Ausfälle, Entwarnungen, Backup-Probleme, Updates und fehlgeschlagene Läufe kommen auf Wunsch über "
         "Pushover — ohne Home Assistant, mit eigener Auswahl und Testnachricht.", "/pushover"),
    ]},
    {"version": "0.40.0", "date": "2026-11-28", "title": "Was ist neu", "items": [
        ("sparkles", "Neuerungen auf einen Blick",
         "Diese Seite sammelt, was mit jeder Version dazugekommen ist. Nach einem Update zeigt ein Fenster "
         "einmalig, was neu ist.", None),
    ]},
    {"version": "0.39.0", "date": "2026-11-28", "title": "Neue Versionen über GitHub", "items": [
        ("git-branch", "GitHub-Repository am Dienst",
         "Am Dienst lässt sich sein GitHub-Repository hinterlegen (Reiter „GitHub“). Der Hub sieht dort regelmäßig "
         "nach der neuesten Version und meldet sie als Update.", None),
        ("settings", "Intervall und Token",
         "Wie oft geprüft wird, steht unter Einstellungen → „Update-Stand“; ein Token ist nur für private "
         "Repositories nötig.", "/settings"),
    ]},
    {"version": "0.38.0", "date": "2026-11-28", "title": "Übersicht zeigt, was noch fehlt", "items": [
        ("scan-search", "Nicht Erfasstes als durchsichtige Kästchen",
         "Was Proxmox, UniFi und Dockhand kennen, der Hub aber nicht, steht durchsichtig in der 3D-Übersicht. "
         "Ein Klick öffnet das vorbelegte Formular zum Hinzufügen.", "/"),
        ("layout-dashboard", "Rechner-Optik und Kabel",
         "Dienste sind höher und sehen aus wie Einschübe mit Lämpchen; am Boden liegen Kabel, in denen die "
         "Lichter laufen.", "/"),
    ]},
    {"version": "0.37.0", "date": "2026-11-26", "title": "iOS-Widgets", "items": [
        ("smartphone", "Der Stand des Heimnetzes auf dem iPhone",
         "Widgets für Home- und Sperrbildschirm über die App Scriptable, mit Editor, Vorschau und eigenem "
         "Token je Widget.", "/widgets"),
        ("container", "Container-Verknüpfung übersteht Updates",
         "Dienste sind über Umgebung und Namen mit ihrem Container verknüpft; ein Image-Update löst die "
         "Verknüpfung nicht mehr.", None),
    ]},
    {"version": "0.36.0", "date": "2026-11-26", "title": "Fortschritt beim Aktualisieren", "items": [
        ("activity", "Sehen, worauf gewartet wird",
         "Aktualisieren-Knöpfe öffnen ein Feld mit den einzelnen Schritten und der Wartezeit je Gegenstelle.", None),
    ]},
    {"version": "0.33.0", "date": "2026-11-26", "title": "Home Assistant über MQTT", "items": [
        ("house", "Sensoren als Gerät",
         "Die Sensoren lassen sich wahlweise über MQTT-Discovery übertragen und erscheinen in Home Assistant "
         "als ein Gerät.", "/homeassistant"),
    ]},
    {"version": "0.32.0", "date": "2026-11-26", "title": "Updates anstoßen", "items": [
        ("package-check", "Container und Pakete aus dem Hub aktualisieren",
         "Container legt Dockhand mit dem neuen Image neu an, Paket-Updates spielt ein eingebautes Playbook "
         "ein — beides nur auf Klick.", None),
    ]},
    {"version": "0.31.0", "date": "2026-11-26", "title": "Suche und Selbsttest", "items": [
        ("search", "Suche über alles",
         "Strg+K findet Maschinen, Dienste, Container und Seiten.", None),
        ("shield-check", "Selbsttest",
         "Prüft alle Verbindungen lesend gegen die echten Schnittstellen.", "/selftest"),
    ]},
    {"version": "0.30.0", "date": "2026-11-26", "title": "Handlungsbedarf und Sicherung des Hubs", "items": [
        ("triangle-alert", "Alles, was Aufmerksamkeit braucht",
         "Eine Seite sammelt offene Punkte aus Erreichbarkeit, Backup, Updates, Abläufen und Einrichtung; "
         "das Menü zeigt die Anzahl.", "/attention"),
        ("archive", "Sicherung des Hubs",
         "Die Datenbank lässt sich herunterladen und automatisch in einen Ordner kopieren.", "/settings"),
    ]},
    {"version": "0.29.0", "date": "2026-11-26", "title": "Dashy sichern", "items": [
        ("layout-grid", "Konfiguration sichern, vergleichen, zurückspielen",
         "Die ganze Dashy-Konfiguration wird regelmäßig gesichert und lässt sich vergleichen und "
         "zurückspielen.", "/dashy"),
    ]},
    {"version": "0.27.0", "date": "2026-11-26", "title": "Update-Stand im Hintergrund", "items": [
        ("package-check", "Updates ohne Wartezeit",
         "Paket- und Container-Updates werden im Hintergrund geholt; die Seiten laden sofort.", "/list"),
    ]},
    {"version": "0.26.0", "date": "2026-11-24", "title": "Home Assistant", "items": [
        ("house", "Sensoren und Benachrichtigungen",
         "Der Stand des Heimnetzes als Sensoren in Home Assistant, dazu Benachrichtigungen bei Ausfällen "
         "und Fehlern.", "/homeassistant"),
    ]},
    {"version": "0.23.0", "date": "2026-11-24", "title": "Übersicht als 3D-Karte", "items": [
        ("layout-dashboard", "Das Heimnetz als Karte",
         "Bereich → Maschine → Dienst zum Hineinzoomen; die bisherige Übersicht heißt jetzt „Liste“.", "/"),
    ]},
]


def parse(value: Any) -> tuple[int, ...]:
    """Versionsnummer als Zahlen zum Vergleichen (Unlesbares zählt als älteste Version)."""
    return tuple(int(n) for n in re.findall(r"\d+", str(value or ""))[:3])


def _view(release: dict, seen: tuple[int, ...]) -> dict:
    return {"version": release["version"], "date": release["date"], "title": release["title"],
            "new": parse(release["version"]) > seen,
            "items": [{"icon": i[0], "title": i[1], "text": i[2], "href": i[3]} for i in release["items"]]}


def releases(seen_version: Any = None) -> list[dict]:
    """Alle Versionen für die Seite; `new` markiert, was nach `seen_version` kam."""
    if seen_version:
        return [_view(r, parse(seen_version)) for r in RELEASES]
    # Benutzer aus der Zeit vor dieser Seite: neu ist, was auch das Fenster zeigt
    newest = [r["version"] for r in RELEASES[:POPUP_RELEASES]]
    return [{**_view(r, ()), "new": r["version"] in newest} for r in RELEASES]


def popup(user: Optional[dict]) -> Optional[dict]:
    """Was das Fenster nach einem Update zeigt: {"releases", "more"} — `None`, wenn der
    Benutzer schon alles gesehen hat."""
    if not user:
        return None
    seen = parse(user.get("seen_version"))
    current = parse(version.VERSION)
    fresh = [_view(r, seen) for r in RELEASES if seen < parse(r["version"]) <= current]
    if not fresh:
        return None
    return {"releases": fresh[:POPUP_RELEASES], "more": max(0, len(fresh) - POPUP_RELEASES)}


def mark_seen(user: dict) -> None:
    if user.get("seen_version") != version.VERSION:
        models.set_user_seen_version(user["id"], version.VERSION)
