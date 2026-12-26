<img src="app/static/icons/logo.svg" alt="" width="72" height="72">

# Homelab Hub

Zentrale Verwaltung des Homelabs: Maschinen und Dienste mit ihren internen
Domainnamen, Update-Stand, Uptime-Kuma-Status, Ansible-Läufe und die
Netzwerk-Topologie samt Switch-Ports aus UniFi. Homelab Hub hält den
Sollzustand der Domainnamen und schreibt ihn in beliebig viele angebundene
Nginx-Proxy-Manager- und Pi-hole-Instanzen. Ein Eintrag wird einmal
gepflegt und in alle Zielsysteme geschrieben — statt in jedem System einzeln.

Ausführlicher Hintergrund und Entwurfsentscheidungen: [homelab-hub-plan.md](homelab-hub-plan.md).

## Grundprinzip

- **Homelab Hub hält die Wahrheit.** Ein Abgleichlauf stellt her, was in den
  Einstellungen hinterlegt ist, und korrigiert Abweichungen. Direkte
  Änderungen in der NPM- oder Pi-hole-Oberfläche werden beim nächsten
  Lauf überschrieben.
- **Nur Verwaltetes wird angefasst.** Homelab Hub führt Buch darüber, was es
  selbst angelegt hat. Alles andere bleibt unberührt und wird nur als
  „nicht verwaltet“ gemeldet.
- **Nichts ist fest verdrahtet.** Keine Adresse, Zone oder Instanzzahl
  steht im Code — alles wird zur Laufzeit über die Oberfläche
  eingerichtet.
- **Trockenlauf ist die Vorgabe.** Ein frisch ausgerolltes Homelab Hub
  schreibt beim ersten Start nichts, bis der Trockenlauf bewusst
  abgeschaltet wird.

## Aufbau

```
app/
├── main.py             FastAPI, Routen, Weboberfläche
├── auth.py             Benutzer, Sitzungen, Sperrlogik
├── audit.py            Protokollierung mit Maskierung
├── models.py           SQLite-Zugriff
├── settings.py         Einstellungen, Ver-/Entschlüsselung
├── scheduler.py        Zeitplan für automatische Läufe
├── reconcile.py         Der Abgleichlauf
├── adopt.py             Übernahme bestehender NPM-/Pi-hole-Einträge
├── targets/                Zieladapter — es wird hineingeschrieben
│   ├── base.py
│   ├── npm.py            Nginx-Proxy-Manager
│   └── pihole.py         Pi-hole v6
├── sources/                Quelladapter (Phase 2) — nur gelesen, kein Abgleich
│   ├── base.py
│   ├── proxmox.py        LXC/VMs mit Name, IP, MAC
│   └── unifi.py          verbundene Clients mit Name, IP, MAC
├── dashboards.py         Linux Update Dashboard (Phase 2) — schreibt, aber nur per Klick
├── main.py               Anwendung, Einträge und ihre Integrationen (Rest wandert schrittweise nach routes/)
├── web.py                gemeinsames Gerüst: Vorlagen, Filter, Anmeldung, render/redirect
├── routes/               Bereiche mit eigenen Routen: ansible, pihole, ipam, homeassistant, backup, settings, adopt, runs, auth, widgets
├── attention.py          Handlungsbedarf — alles Offene an einer Stelle, Zähler für die Seitenleiste
├── kpis.py               Kennzahl-Karten über den Integrationsseiten — aus Datenbank und Zwischenspeichern
├── progress.py           Fortschritt der Aktualisieren-Knöpfe: Schritte je Vorgang, HTTP-Wartezeiten, Middleware
├── widgets.py            iOS-Widgets über Scriptable: Bausteine, Farben, Token und das Skript
├── hub_backup.py         Sicherung des Hubs selbst (Datenbank): Download, automatische Kopien
├── selftest.py           Selbsttest — alle Verbindungen lesend gegen die echten Schnittstellen prüfen
├── mqtt.py               Home Assistant über MQTT-Discovery (Sensoren als Gerät)
├── notify.py             „es hat sich etwas geändert“ → Home Assistant und Pushover sofort bedienen
├── mail.py               E-Mail per SMTP — Benachrichtigungen (alles eines Durchgangs in einer Nachricht) und Statusmeldungen
├── reports.py            Statusmeldungen — regelmäßige, frei zusammengestellte Berichte über E-Mail, Pushover, Home Assistant
├── pushover.py           Benachrichtigungen über Pushover (dieselben Anlässe wie Home Assistant, eigenes Gedächtnis)
├── snapshots.py          Snapshots — gibt es regelmäßig welche, Zeitpläne des Hubs mit Aufbewahrung, Meldungen
├── proxmox_actions.py    Proxmox-Gäste steuern — starten, herunterfahren, neu starten, stoppen, Snapshot (nur auf Klick)
├── dependencies.py       Abhängigkeiten — was ein Eintrag braucht, was bei einem Ausfall mit betroffen ist
├── wol.py                Wake-on-LAN — Maschinen über ihr Netz aufwecken
├── devices.py            Geräte im Netz — merkt sich, was UniFi sieht, markiert und meldet neue Geräte
├── discover.py           Bestandssuche — was Proxmox, UniFi und Dockhand kennen, der Hub aber nicht (Kästchen in der 3D-Übersicht)
├── update_status.py      Update-Stand — Paket-Updates (Update Dashboard) und Container-Updates (Dockhand), Hintergrundabruf
├── github.py             Neue Versionen eines Dienstes über sein GitHub-Repository (Releases bzw. Tags), Hintergrundabruf
├── markdown_lite.py      Sichere Darstellung von Markdown aus fremder Hand (Versionshinweise)
├── whatsnew.py           Was ist neu — Neuerungen je Version für die Seite und das Fenster nach einem Update
├── setup_actions.py      Maschine einrichten — Docker und Hawser per Ansible, Environment in Dockhand anlegen
├── backup.py             Backup-Überwachung — Jobs, Speicher und Sicherungen aus Proxmox, Bewertung je Gast
├── ansible.py            Ansible — Playbooks aus GitLab (lesen und bearbeiten), Inventar aus den Maschinen, Läufe per Klick oder Zeitplan
├── uptimekuma.py         Uptime Kuma — Monitore anlegen (Socket.IO), Status lesen (/metrics)
├── hardware.py           Hardware & Netz je Eintrag (Proxmox, Dockhand, SSH-Fakten, Weg aus UniFi)
├── dashy_backup.py       Dashy — ganze Konfiguration sichern, vergleichen, zurückspielen (ZIP/YAML)
├── dashy.py              Dashy — Dashboard einlesen, Einträge/Sektionen/Seiten anlegen und bearbeiten (REST-API)
├── templates/            Jinja2, serverseitig gerendert (_ui.html/_icons.html: Bausteine, Lucide-Icons)
└── static/               css/app.css (gebaut, eingecheckt), Inter-Schrift, alles lokal, kein CDN
frontend/                 Quelle des Stylesheets: Tailwind CSS v4 + daisyUI 5, build.sh
tests/                    Abgleich, Adapter, Auth, Audit, Seiten-Rauchtest — API-Antworten simuliert
```

## Betrieb

```bash
cp .env.example .env
# SECRET_KEY setzen: openssl rand -hex 32
docker compose up -d
```

Statt selbst zu bauen lässt sich das fertige Image `ghcr.io/rde-master/homelab-hub`
nutzen: [compose.example.yml](compose.example.yml) als `compose.yml`
kopieren und anpassen.

Beim ersten Start wird der Benutzer `admin` mit einem zufälligen
Passwort angelegt. **Das Passwort erscheint genau einmal im Log** und
wird nirgends gespeichert:

```bash
docker compose logs homelab-hub | grep -A2 "Erststart"
```

Danach in der Oberfläche: Ziele unter „Ziele“ anlegen (NPM- und
Pi-hole-Instanzen), Zone unter „Einstellungen“ setzen, Einträge anlegen
oder über „Übernahme“ den bestehenden Bestand einlesen. Solange der
Trockenlauf aktiv ist (Vorgabe), schreibt kein Lauf etwas — erst nach
Prüfung der Ergebnisse unter „Läufe“ abschalten.

Passwort vergessen? Im Container:

```bash
docker compose exec homelab-hub python -m app.reset_password
```

### Seitenleiste

Das Menü ist nach Aufgabe gegliedert, jede Gruppe lässt sich mit einem
Klick auf ihren Titel ein- und ausklappen (der Browser merkt es sich):

- **Heimnetz** — was es gibt: Übersicht, Handlungsbedarf, Liste, Topologie, IP-Adressen, Extern
- **Betrieb** — was laufen muss: Backup, Ansible, Pi-hole-Sync
- **DNS & Proxy** — der Abgleich mit NPM und Pi-hole: Ziele, Läufe, Übernahme, Nicht im Hub
- **Integrationen** — angebundene Systeme, einmal eingerichtet und dann selten
  besucht, deshalb anfangs eingeklappt: Proxmox, UniFi, Dockhand,
  Update-Dashboard, Uptime Kuma, Termix, Dashy, Home Assistant

**Handlungsbedarf** trägt einen Zähler (rot, sobald ein Fehler dabei ist), **Backup** einen
Punkt bei Warnung oder Fehler. Oben rechts öffnet **Suchen** (Strg+K oder `/`) eine Suche über
Seiten, Maschinen, Dienste, Verbindungen und Container.

Die Gruppe der aktuellen Seite ist immer offen. **Protokoll** und
**Einstellungen** stehen fest am unteren Rand; Kopf und Fuß bleiben beim
Scrollen des Menüs stehen. Die Gliederung steht an einer Stelle, oben in
[app/templates/base.html](app/templates/base.html).

### Handlungsbedarf

„Handlungsbedarf“ sammelt alles, was Aufmerksamkeit braucht, und führt mit
einem Klick zur Stelle, an der es sich beheben lässt:

- **Nicht erreichbar** (Uptime Kuma), **Backup** (Proxmox), **Updates**
  (Pakete und Container) je Maschine und Dienst
- **Abläufe:** letzter Abgleich abgebrochen oder mit Fehlern,
  fehlgeschlagene Ansible-Läufe der letzten 24 Stunden
- **Einrichtung:** Update-Quelle nicht abrufbar, Updates ohne Maschine,
  Container-Verknüpfung nicht mehr auffindbar, fehlende Rechte am
  Proxmox-Token

Nichts davon fragt ein fremdes System ab — die Seite liest den Stand, den
der Hub ohnehin hat ([app/attention.py](app/attention.py)).

Standard ist die **Kachelansicht**: je Punkt eine Kachel mit Zustand, Grund und
den Angaben, die man zum Entscheiden braucht (Adresse, Pakete, Container, Ziel,
Zeitpunkt …), dazu ein Knopf, der das Problem mit einem Klick löst, wo der Hub
das kann — Updates einspielen (mit den Zugangsdaten aus den Einstellungen),
Container aktualisieren, Gerät als bekannt vermerken, Backup- oder Ansible-Lauf
neu starten, Snapshot anlegen, Maschine aufwecken, GitHub-Version als
installiert vermerken. Der Stift oben rechts öffnet die Bearbeiten-Ansicht des
Betroffenen (Eintrag, Backup-Job, Dockhand-Konfiguration). Schnelle Aktionen
führen zurück zum Handlungsbedarf, Läufe auf ihr Protokoll. Oben rechts lässt
sich auf die kompakte **Liste** umschalten; die Wahl merkt sich der Browser.

### Kacheln und Tabellen

Wo es nur wenige, gleichartige Dinge mit eigenen Aktionen gibt, stehen
**Kacheln** statt Tabellen: Ziele, Proxmox- und UniFi-Quellen, Dockhand,
Update-Dashboard, Uptime Kuma, Termix, Dashy, bei Ansible die
Playbook-Quellen, Zugangsdaten und Zeitpläne, und die Backup-Jobs. Lange
Listen, die man sortiert, filtert oder Zeile für Zeile vergleicht, bleiben
Tabellen (Liste, Protokoll, Läufe, Gäste im Backup, die Vergleichs- und
Durchsuchen-Seiten, IP-Adressen). Der Baustein ist `ui.tiles` / `ui.tile`
in [app/templates/_ui.html](app/templates/_ui.html).

Alle Karten folgen dem Muster der Übersicht: Fläche mit Rahmen, Symbol in der
Farbe des Zustands, ein Schimmer in derselben Farbe unten rechts, beim
Überfahren hebt sich die Karte an. Dafür gibt es drei Bausteine:

- `ui.kpis` / `ui.kpi` — **Kennzahl**: Symbol, Beschriftung, große Zahl, eine
  Zeile Erklärung, wahlweise als Link. So stehen die Zahlen auf Übersicht,
  Handlungsbedarf, Liste, IP-Adressen, Backup, Pi-hole-Listen, Selbsttest,
  Home Assistant und im Lauf-Detail.
- `ui.tile` — **Kachel** für ein Ding mit Fakten und Aktionen (siehe oben).
- die Klasse `tone-card` mit `data-tone` — für alles andere (Backup-Speicher,
  IP-Kategorien, Gesamtstatus).

Über den Verbindungen der **Integrationsseiten** (Proxmox, UniFi, Dockhand,
Update-Dashboard, Uptime Kuma, Termix, Dashy) steht eine Zeile Kennzahlen:
etwa Umgebungen, Container und offene Updates bei Dockhand, Systeme,
Paket- und Sicherheits-Updates beim Update-Dashboard, Monitore online und
offline bei Uptime Kuma. Gerechnet wird in [app/kpis.py](app/kpis.py) aus der
Datenbank und aus dem, was der Hub ohnehin vorhält (Update-Stand,
Backup-Stand, Uptime-Kuma-Status, UniFi-Schnappschuss); nur die Hostliste von
Termix wird eigens gelesen und fünf Minuten gemerkt. Ist eine Gegenstelle
nicht erreichbar, steht „nicht abrufbar“ in der Karte — die Seite kommt
trotzdem. Ohne Verbindung gibt es keine Karten.

### Fortschritt beim Aktualisieren

Ein Klick auf einen Aktualisieren-Knopf öffnet unten rechts ein Feld, das
Schritt für Schritt zeigt, was der Hub gerade tut: welcher Abschnitt läuft
(„Dockhand „Keller“ · Umgebung „NAS“: Updates und Container lesen“), auf
welche Gegenstelle er wartet und seit wann, welche Antwort kam (Statuscode,
Dauer) und was scheiterte. Der Balken zeigt den Anteil der erledigten
Abschnitte, wo deren Zahl bekannt ist. Nach dem Neuladen der Seite bleibt
das Feld kurz als Zusammenfassung stehen — eingeklappt, wenn alles
geklappt hat, aufgeklappt beim ersten Fehler.

Angeschlossen sind: „Updates aktualisieren“ (Übersicht, Liste, Topologie),
der Backup-Stand, „Hardware auslesen“, „Jetzt abgleichen“, der Selbsttest,
die Übertragung an Home Assistant, das Abrufen der Playbook-Quellen,
„Container aktualisieren“, die Aktualisieren-Links der Durchsuchen- und
Vergleichsseiten (Proxmox, UniFi, Dockhand, Update-Dashboard, Uptime Kuma,
Termix, Dashy), „Neu laden“ in den Reitern eines Eintrags und „Neu
abfragen“ beim Pi-hole-Stand. Gravity und Playbook-Läufe haben ihre eigene
Auftragsseite mit Protokoll.

So funktioniert es ([app/progress.py](app/progress.py),
[app/static/progress.js](app/static/progress.js)): Der Browser schickt
eine selbst gewählte Kennung als `X-Progress-Id` mit und fragt nebenher
`/progress/<Kennung>` ab. Auf dem Server tragen sich die Abläufe mit
`progress.phase(...)`, `progress.step(...)` und `progress.note(...)` ein;
jede HTTP-Anfrage an eine Gegenstelle erscheint von selbst als Schritt
„wartet auf Antwort“ (`progress.http_hooks` an jedem Client), Geheimes in
der Adresse wird unkenntlich gemacht. Läuft die Arbeit im Hintergrund
weiter (Hardware, Container), bleibt das Feld offen, bis sie fertig ist.
Ein neuer Knopf braucht nur `data-progress="Titel"` am Formular oder Link.
Ohne JavaScript und im Zeitplan passiert nichts davon — die Aufrufe sind
dann wirkungslos.

### Übersicht — das Heimnetz als 3D-Karte

Die Startseite zeigt den Bestand als drehbare 3D-Karte zum Durchklicken:

    Bereich (Plattform)  →  Maschine (Turm)  →  Dienst (Stockwerk)

- **Bereiche** sind die Proxmox-Hosts mit ihren Gästen, dazu
  „Eigenständige Geräte“, „Ohne Maschine“ (Dienste, deren Ziel-Adresse
  keiner Maschine gehört) und „Extern“. Kabel auf dem Boden verbinden sie
  mit der Mitte („Heimnetz“).
- **Gruppen:** Plattformen derselben Art (z. B. mehrere Proxmox-Hosts oder
  mehrere Netze) stehen nebeneinander in einem gestrichelten Rahmen mit
  Schild („Proxmox · 2 Hosts“). Einen Rahmen gibt es ab zwei Plattformen;
  beim Hineinfahren blendet er sich aus.
- **Maschinen und Dienste sehen aus wie Rechner:** das Gehäuse der Maschine
  mit Leuchtstreifen im Zustand, Lüftungsschlitzen und blinkendem Lämpchen,
  darauf je Dienst ein Einschub.
- **Durchsichtige Kästchen = nicht erfasst.** Was Proxmox, UniFi und
  Dockhand kennen, der Hub aber nicht, steht gestrichelt und durchsichtig
  dabei — auf der ganzen Karte als gestrichelter Platz, im gewählten Bereich
  als Kästchen (das hält die Karte auch bei über hundert Geräten flüssig):
  Proxmox-Hosts und ihre Gäste auf der Plattform des Hosts,
  Router, Switches, Access Points und verbundene Geräte aus UniFi im
  Bereich „Netzwerk“, Container als Stockwerk auf der Maschine ihrer
  Docker-Umgebung (läuft die Umgebung auf einem Gast, der selbst noch
  fehlt, an dessen Kästchen). Ein Klick zeigt Herkunft und Angaben;
  **„Hinzufügen“** öffnet das Formular vorbelegt — Name, Adresse,
  Verknüpfung mit der Quelle, Proxmox-Host, Docker-Umgebung bzw. beim
  Container Port und Verknüpfung. Gesichert wird erst dort. Der Knopf mit
  dem Sucher über der Karte blendet die Kästchen aus und ein.
- **Farben:** grün = in Ordnung, gelb = Warnung (Updates, Backup-Warnung),
  rot = Fehler (nicht erreichbar, Backup fehlt), blau = nicht überwacht,
  grau = deaktiviert. Türme mit Fehler pulsieren.
- **Klicken fährt hinein** — Heimnetz → Bereich → Maschine → Dienst — und
  blendet alles andere aus. Mit jeder Ebene kommt mehr dazu: im Bereich
  die Namen der Maschinen mit Anzahl der Dienste und die Leiterbahnen zu
  jeder Maschine; an der Maschine geht der Turm auf, neben jedem Stockwerk
  steht der Name des Dienstes mit Port; am Dienst zeigt die Seitenleiste
  Zustand, Adresse, Ziel und „Aufrufen“. Ein Knopf **„Zurück: …“** über
  der Karte (oder `Esc`) geht eine Ebene hinaus.
- **Zeigen** (Maus über Bereich, Turm oder Stockwerk) öffnet eine
  Info-Karte: Zustand mit Grund, Adresse, Dienste, Abzeichen (online,
  Updates, Backup). **Am Handy** zeigt der erste Tipp diese Karte, der
  zweite Tipp auf dasselbe fährt hinein.
- **Datenpakete** wandern über die Leitungen: durch die Kabel zwischen
  Mitte und Bereich, im gewählten Bereich bis zu jeder Maschine, am
  geöffneten Turm hinauf zu den Diensten. Sie zeigen die Wege, keinen
  gemessenen Verkehr; zu deaktivierten oder nicht erreichbaren Zielen
  fließt nichts (deren Leiterbahn ist rot gestrichelt), zu nicht
  Erfasstem auch nicht.
- **Seitenleiste:** dieselben Inhalte als Liste mit Brotkrumen und den
  Wegen weiter — „Maschine öffnen“, „Ansible“, „Dienst“ anlegen, den Dienst
  im Hub öffnen oder direkt aufrufen. Ohne Auswahl steht dort der
  **Handlungsbedarf** (alles mit Fehler oder Warnung).
- **Bedienung:** Ziehen dreht, Umschalt + Ziehen (oder rechte Maustaste)
  verschiebt, Mausrad/Zwei-Finger-Geste zoomt. Oben: Suche (Maschine,
  Dienst, Adresse — alles andere tritt zurück), Zoom, Ansicht zurücksetzen,
  Namen ein/aus, Vollbild. Die Auswahl steht in der Adresse (`#m=…`),
  „Zurück“ im Browser landet also wieder dort. Wer im System „Bewegung
  reduzieren“ eingestellt hat, sieht keine Pakete und keine Kamerafahrten.
- **Kennzahlen** darüber (Maschinen, Dienste, Erreichbar, Updates, Backup)
  führen zur jeweiligen Seite.

Gelesen wird nur aus dem Bestand und den Zwischenspeichern (Hardware,
Backup, Update-Stand, Uptime Kuma, Bestandssuche) — die Seite selbst fragt
weder Proxmox noch UniFi noch Dockhand ab. Technik: reines CSS-3D
(`app/static/home3d.js`, Datenaufbereitung in `app/overview.py`), keine
externe Bibliothek.

**Bestandssuche** (`app/discover.py`): Proxmox und UniFi werden im
Hintergrund gelesen — kurz nach dem Start und danach im Takt des
Update-Stands (Einstellungen → „Update-Stand“, 0 = aus) —, die Container
stammen aus dem Update-Stand. „Neu einlesen“ unter der Karte holt alles
sofort. „Erfasst“ ist eine Maschine, wenn ein Eintrag fest mit dem Fund
verknüpft ist (Quelle + VM-ID bzw. MAC), dieselbe Adresse trägt oder so
heißt; ein Container, wenn ein Dienst mit ihm verknüpft ist. Was zwei
Quellen melden (ein Proxmox-Gast ist auch UniFi-Client), erscheint nur
einmal, bei Proxmox. Kennzahlen, Handlungsbedarf, Home Assistant und die
iOS-Widgets zählen weiterhin nur den Bestand.

Die bisherige Übersicht — die Tabelle aller Dienste und Maschinen mit
Stand auf den Zielsystemen, Filter und „Jetzt abgleichen“ — heißt jetzt
**Liste** (Menü „Liste“, `/list`).

### Eintrag bearbeiten — alle Integrationen an einer Stelle

Die Bearbeiten-Maske eines Eintrags ist in Reiter gegliedert. **Allgemein**,
**Proxy (NPM)**, **DNS (Pi-hole)** und bei Maschinen **Docker & Proxmox**
bilden zusammen ein Formular mit einem Speichern-Knopf. Daneben schreibt
**Speichern & abgleichen** den Eintrag sofort in Pi-hole (DNS) und Nginx Proxy
Manager — nur diesen einen, auch im Probelauf-Modus, ohne Abbruchschwelle;
die Meldung nennt je Ziel, was angelegt, geändert oder entfernt wurde. Ein
deaktivierter Eintrag verschwindet so gleich von den Zielen. Gibt es den
Namen eines neuen Eintrags schon auf einem Ziel, geht es wie gewohnt erst
zur Entscheidung. (Per MCP: `entry_create`/`entry_update` mit `sync: true`.)
Die übrigen Reiter fragen die jeweilige Integration erst beim Öffnen live ab:

- **Sync** — Stand je Ziel (zuständig, verknüpftes Objekt, letzte Aktion),
  Prüfung auf vorhandene Objekte mit Verknüpfen/Werte übernehmen, Abgleich starten
- **Uptime Kuma** — Monitor verknüpfen (mit Vorschlag), neu anlegen, lösen
- **Dashy** — wo der Eintrag auf den Dashboards steht (Seite › Abschnitt), hinzufügen, bearbeiten/verschieben, entfernen
- **Dockhand** (Dienste) — Container verknüpfen oder lösen, Update-Stand
- **GitHub** (Dienste) — Repository hinterlegen, neueste und installierte
  Version, „Jetzt prüfen“, neue Version als installiert bestätigen
- **Termix**, **Updates** (Maschinen) — SSH-Host bzw. System im
  Update-Dashboard anlegen oder von IP auf den Domainnamen umstellen
- **Ansible** (Maschinen) und **Verlauf** — Läufe, Abgleich-Aktionen und
  Audit-Ereignisse des Eintrags

Der aktive Reiter steht im URL-Fragment (z.B. `/entries/12#dashy`).
Aktionen und Speichern führen auf denselben Reiter zurück.

Ein Farbpunkt an jedem Reiter zeigt den Stand der Verknüpfung (Details als
Tooltip): **grün** verknüpft und in Ordnung, **gelb** verknüpft mit
Handlungsbedarf (z.B. noch nicht übertragen, nur per IP hinterlegt, Updates
offen), **rot** Fehler (Monitor offline, Ziel nicht erreichbar, Verknüpfung
zeigt ins Leere), **grauer Ring** nicht verknüpft. Kein Punkt: Integration
nicht eingerichtet. Externe Integrationen werden nach dem Laden der Seite
parallel abgefragt (`/entries/{id}/links`), solange pulsiert der Punkt.

### Hardware & Netz — was steckt dahinter, wo hängt es

Der Reiter **„Hardware & Netz“** an jedem Eintrag erkennt die Art und holt
die Daten aus der jeweils zuverlässigsten Quelle:

| Art | erkannt an | Daten |
|---|---|---|
| LXC / VM | Proxmox-Gast (VM-ID aus der Übernahme, sonst Name, sonst IP) | zugewiesene Kerne, RAM, Disks, Netzwerkkarten (Bridge, VLAN, MAC), Auslastung, OS — plus der **physische Proxmox-Host**: CPU-Modell, RAM, Festplatten (Modell, Typ, SMART, Verschleiß), Netzwerkports und Bridges |
| Proxmox-Host | IP eines Proxmox-Nodes | wie oben, direkt vom Node |
| Docker | Dienst mit Dockhand-Container | Image, Zustand, Limits, Netzwerke, Ports, Volumes — und die Maschine darunter |
| Server | weder noch | **per SSH** (Ansible-Fakten, auf Klick): Hersteller/Modell, CPU, RAM, Festplatten, Dateisysteme, Netzwerkkarten mit Geschwindigkeit |

Das Auslesen per SSH (Zugangsdaten aus Ansible) geht für jede Maschine:
Hersteller/Modell, **Mainboard**, Gehäuse, BIOS, **RAM-Module** (Typ, Takt,
Hersteller, belegte Steckplätze — `dmidecode`, braucht root/sudo),
**Grafikkarten** (PCI; bei NVIDIA mit Speicher, Treiber, Temperatur),
PCI- und USB-Geräte, Laufwerke mit Anschlussart, Dateisysteme,
**Temperaturen** und Netzwerkkarten. Fehlt ein Werkzeug (z.B. `lspci`),
fehlt nur der Teil bzw. die Gerätenamen. In LXCs sieht SSH CPU, Geräte und
Festplatten des Hosts, das wird so angezeigt. Vom Proxmox-Host kommen
zusätzlich PCI-Geräte mit Namen (Grafik, Netzwerk, Controller), USB-Geräte,
SMART-Werte (Temperatur, Betriebsstunden, geschriebene Daten), der
Boot-Modus und an VMs/LXCs **durchgereichte Geräte** (z.B. eine GPU).

**Alles wird in der Datenbank zwischengespeichert** und nur auf Klick
(„Jetzt auslesen“/„Aktualisieren“, im Hintergrund) neu gelesen — das
Öffnen des Reiters fragt keine externe Quelle ab. Darüber zeigt ein kleines
Diagramm den **Weg im Netz** aus UniFi: Router → Switch(es) mit Ports und
Geschwindigkeit → Proxmox-Host (NIC, Bridge) → VM/LXC (VLAN) →
Container → Dienst.

Rechte für das Proxmox-Token: `Sys.Audit` (Node-Status, Netzwerk,
Festplatten, SMART, PCI/USB), `VM.Audit` (Gäste) und für IP/OS aus VMs zusätzlich
`VM.Monitor` bzw. ab PVE 9 `VM.GuestAgent.Audit`. Fehlt ein Recht, fehlt
nur der betroffene Teil.

### IP-Adressen — Netze, Bereiche, Belegung

Unter „IP-Adressen“ werden Netze als **Kategorien** geführt (Name, Netz in
CIDR, optional ein Bereich daraus, Gateway, VLAN, Farbe). Je Kategorie zeigt
die Übersicht den Bereich von–bis, die Auslastung, wie viele Adressen noch
frei sind und die nächste freie Adresse. Die Detailseite listet jede belegte
Adresse mit Maschine (samt Art aus „Hardware & Netz“, z.B. LXC/VM/Docker),
den Diensten darauf und — mit UniFi — MAC und Switch-Port; dazu die freien
Bereiche und bei Netzen bis 1024 Adressen auf Wunsch die vollständige Liste.

- **Belegt** ist eine Adresse durch eine Maschine oder einen Dienst im Hub
  (Zieladresse als IP; Hostnamen zählen nicht).
- **Reserviert** wird manuell: einzelne Adresse oder Bereich (z.B.
  DHCP-Pool), mit Bezeichnung, optional MAC und Notiz.
- **Für Neues vorgemerkt** werden Adressen für eine Maschine, einen Dienst
  oder ein Gerät, das es noch nicht gibt — mit Bezeichnung, Art, optional
  „geplant bis“ und Notiz. „Nächste freie Adresse vormerken“ nimmt in einer
  Kategorie die nächste(n) freie(n) Adresse(n) (bis zu 32 auf einmal);
  eine bestimmte Adresse lässt sich in der Kategorie bei jeder freien Zeile
  vormerken. Vorgemerkte Adressen sind überall eigens gekennzeichnet
  (violett, schraffiert im Auslastungsbalken, eigene Kennzahl, eigene
  Liste „Für Neues vorgemerkt“) und zählen nicht als frei.
  „Eintrag anlegen“ öffnet das Formular mit Adresse und Namen; das
  Formular für neue Einträge bietet offene Vormerkungen zum Anklicken an.
  Wird der Eintrag im Hub angelegt, ist die Vormerkung eingelöst und
  verschwindet. Bleibt sie stehen (Eintrag auf anderem Weg entstanden)
  oder ist das Datum vorbei, meldet der Handlungsbedarf das mit „Vormerkung
  aufheben“; benutzt ein unbekanntes Gerät im Netz die Adresse, steht
  die Vormerkung als „im Netz schon benutzt“ in der Liste.
- **Nur im Netz** sind Adressen, die UniFi kennt, der Hub aber nicht.
- Liegt eine Kategorie in einer anderen (z.B. „Server“ .10–.49 im
  „Heimnetz“ /24), zählen deren Adressen nur dort.
- Netz- und Broadcast-Adresse gelten nie als frei, das Gateway als belegt.
- Mehrere Maschinen (oder MACs) auf einer IP werden als **Konflikt** markiert.
- Belegte Adressen ohne Kategorie stehen gesammelt in der Übersicht, mit
  Vorschlag für ein passendes /24-Netz.
- **Bereich für virtuelle Server** (Häkchen in der Kategorie): die Tabelle
  bekommt die Spalte „Proxmox-Host“ mit Host, VMID, NIC → Bridge →
  physischer Port und VLAN, dazu eine Übersicht der Gäste je Host. Quelle
  ist der Hardware-Stand der Maschine (im Eintrag manuell aktualisieren).

### Dienste einer Maschine

Jede Maschine zeigt oberhalb der Reiter eine **Übersicht der Dienste**
darauf (Name, Port, aktiv/deaktiviert, je ein Link) und hat den Reiter
**„Dienste“** (Farbpunkt: gibt es schon
Dienste darauf) und in der Kopfzeile **„Dienst anlegen“**. Der Reiter
zeigt alle Dienste mit der Zieladresse der Maschine; „Neuen Dienst auf
dieser Maschine“ öffnet das Formular mit vorbelegter Adresse. Ist die
Maschine mit einem Dockhand-Environment verknüpft, stehen darunter dessen
Container mit Image und veröffentlichtem Port — „als Dienst anlegen“
belegt Name, Adresse, Port und die Dockhand-Verknüpfung vor; schon
übernommene Container sind markiert. Dieselbe Liste erscheint auch im Formular
„Dienst anlegen“, wenn es von der Maschine aus geöffnet wird.

### Backup — laufen die Sicherungen?

„Backup“ im Menü zeigt den **Gesamtstatus** aller Proxmox-Sicherungen,
gelesen über die vorhandenen Proxmox-Quellen. **Rechte des API-Tokens:**
Jobs, Speicher und Tasks sieht schon `PVEAuditor` auf `/`. Die Sicherungen
selbst listet Proxmox aber nur mit `Datastore.AllocateSpace` auf dem
Speicher **und** `VM.Backup` auf dem Gast — sonst filtert es sie still
heraus. Beispiel (auf dem Proxmox-Host, Token `homelabhub@pam!homelabhub`):

```
pveum role add HubBackupRead --privs "Datastore.Audit Datastore.AllocateSpace VM.Audit VM.Backup"
pveum acl modify / --tokens 'homelabhub@pam!homelabhub' --users 'homelabhub@pam' --roles PVEAuditor,HubBackupRead
```

`PVEAuditor` steht mit dabei, weil eine eigene Berechtigung auf `/` das
ersetzt, was Benutzer oder Token dort bisher über eine Gruppe geerbt
haben — nur `HubBackupRead` zu vergeben nähme `Sys.Audit` weg (dann 403
auf die Backup-Jobs). Token *und* Benutzer, weil bei „Privilege
Separation“ die Schnittmenge beider gilt.

Die Befehle stehen auch in der Oberfläche, mit der Token-ID der jeweiligen
Quelle eingesetzt und einem Knopf „kopieren“: auf der Backup-Seite unten
unter **„Rechte für das API-Token“** und im Formular der Proxmox-Quelle
(„Befehle für die Rechte“). Ist ein Backup-Speicher belegt (oder liefen
Backup-Tasks OK), aber keine Sicherung sichtbar, oder lehnt Proxmox
Abfragen mit 403 ab, zeigt das Dashboard sie zusätzlich oben als Hinweis.

- **Kennzahlen:** Gäste gesichert / mit Warnung / mit Fehler / ohne Job,
  letzte und älteste Sicherung, Anzahl und Größe aller Sicherungen,
  Backup-Tasks der letzten 24 Stunden.
- **Handlungsbedarf:** alle Gäste mit Fehler oder Warnung samt Grund.
- **Backup-Speicher:** Proxmox Backup Server (Server, Datastore,
  Namespace) und andere Speicher mit Inhalt „Backup“ — Belegung, Anzahl,
  neueste/älteste Sicherung.
- **Backup-Jobs** aus *Rechenzentrum → Backup*: Zeitplan, nächster Lauf,
  Ziel, Auswahl (alle/VM-IDs/Pool, Ausnahmen, Node), Aufbewahrung, Gäste
  und deren Zustand.
- **Gäste:** letzte Sicherung (Alter, Größe, Speicher, Verifizierung),
  Leiste der letzten 14 Tage, Anzahl, Zustand.
- **Letzte Backup-Tasks** je Node; bei fehlgeschlagenen Tasks wird das Log
  gelesen, welche Gäste gescheitert sind.

Bewertung je Gast: **gesichert**, wenn die letzte Sicherung jünger ist als
der Abstand des Jobs (aus dem Proxmox-Zeitplan, z.B. `daily` = 24 Std,
`sat 02:00` = 7 Tage, `mon..fri 21:00` = 3 Tage) plus Karenz (Standard
6 Std); **Fehler**, wenn zu alt, nie gesichert oder zuletzt
fehlgeschlagen; **Warnung** bei fehlgeschlagener Verifizierung oder wenn
kein aktiver Job mehr den Gast erfasst. Vorlagen zählen nicht.

Jede **Maschine** hat den Reiter **„Backup“** mit Farbpunkt: als Gast
deren Stand, Jobs, alle vorhandenen Sicherungen und Tasks; als
Proxmox-Host die Gäste auf dem Host, Jobs, Speicher und Tasks. Zugeordnet
wird über die VM-ID (Übernahme bzw. Hardware-Stand), sonst über den Namen.
Der Stand wird zwischengespeichert und alle 30 Minuten abgerufen
(einstellbar, 0 = aus), dazu „Jetzt aktualisieren“.

### Pi-hole-Sync — Blocklisten und Einstellungen vom Master

Unter „Pi-hole-Sync“ wird genau eines der Pi-hole-Ziele zum **Master** bestimmt
(nach dem Vorbild von [nebula-sync](https://github.com/lovelaze/nebula-sync),
selektiver Modus). Alle anderen aktiven Pi-hole-Ziele sind Replikas und
spiegeln ihn — wählbar sind Gruppen, Blocklisten (Adlists), Domains
(Allow/Deny, exakt und Regex), Clients sowie Bereiche der Konfiguration
(DNS, DHCP, NTP, Resolver, Datenbank, Sonstiges). Gruppen werden über ihren
Namen zugeordnet, weil jede Instanz eigene IDs vergibt.

- **Nie übertragen:** die lokalen DNS-Einträge (`dns.hosts`, schreibt der
  normale Abgleich je Ziel) und die Teleporter-Vollsicherung (Passwörter, Webserver).
- **Probelauf** zeigt vorher je Replika, was angelegt, geändert und gelöscht würde.
- Nach geänderten Blocklisten läuft auf der Replika Gravity (abschaltbar);
  automatischer Sync per Intervall möglich.
- **Stand je Pi-hole:** Version (Core/Web/FTL bzw. Docker-Image) gegen die
  neueste, Alter der Gravity-Datenbank, beim letzten Laden nicht erreichbare
  Listen, Abweichungen vom Master.
- **Gravity aktualisieren** lädt die Blocklisten neu (API).

#### Pi-hole-Updates

Der Reiter „Updates“ unter Pi-hole-Sync aktualisiert die Pi-holes selbst —
**nacheinander, die Replikas zuerst, der Master zuletzt**. Nach jedem Pi-hole
wartet der Hub, bis es über die API wieder antwortet, und prüft die neue
Version. Schlägt eines fehl (oder antwortet danach nicht mehr), bricht der
Rollout ab und die übrigen bleiben unangetastet — so beantwortet immer
mindestens ein Pi-hole DNS.

- **Weg je Pi-hole:** Installation auf der Maschine bzw. im LXC über das
  eingebaute Ansible-Playbook `app/playbooks/pihole_update.yml` (`pihole -up`,
  wartet auf Port 53 und `pihole status`, auf Wunsch danach Gravity) auf der
  zugeordneten Maschine mit den gewählten SSH-Zugangsdaten (sonst den
  Standard-Zugangsdaten). Pi-holes im Docker-Container aktualisiert Dockhand
  über ein neues Image. Fehlt ein Weg, sagt die Karte, was zu tun ist.
- **Optionen:** nur Pi-holes mit verfügbarem Update, vorher ein
  Proxmox-Snapshot, danach Gravity.
- **Automatisch:** der Versionsstand wird regelmäßig geprüft (Standard alle
  6 Stunden); auf Wunsch aktualisiert der Hub nach Zeitplan (Cron), aber nur,
  wenn ein Pi-hole ein Update hat.
- **Überall eingebunden:** Handlungsbedarf (Kachel „Pi-hole aktualisieren“,
  gescheiterter Rollout mit „Übrige aktualisieren“), Benachrichtigungen und
  Home Assistant (Art „updates“), Badge in der Navigation, der Updates-Reiter
  der Maschine, die Pi-hole-Übersicht und die Ansible-Läufe
  („Pi-hole-Update“). Jeder Rollout hat eine eigene Seite mit Schritten,
  Versionen vorher/nachher, Links zu den Ansible-Läufen und Protokoll.

Mit einem App-Passwort braucht Pi-hole für schreibende Zugriffe
`webserver.api.app_sudo = true`.

Zwei weitere Reiter zeigen den Inhalt des Masters (oder eines gewählten
Pi-holes); Änderungen am Master gehen per Sync automatisch an die Replikas:

- **Blocklisten:** Kennzahlen (gesperrte Domains, aktive Listen, Alter der
  Gravity-Datenbank, Probleme), Verteilung nach Schutzziel (Werbung, Tracking,
  Schadsoftware …), je Liste Name und Beschreibung (bekannte Listen wie
  StevenBlack, HaGeZi, OISD, Firebog werden erkannt), Domains, Stand des
  letzten Downloads und ob die Replikas sie haben. Hinzufügen (mit
  Empfehlungen per Klick), aktivieren/deaktivieren, entfernen.
- **Allow- & Denylist:** alle einzeln erlaubten bzw. gesperrten Domains mit
  Erklärung in einfacher Sprache — zu welchem Anbieter die Domain gehört,
  wofür sie da ist und warum sie typischerweise auf der Liste steht
  (eingebaute Wissensbasis in `app/domain_info.py`, ohne externen Dienst).
  Hinzufügen als genaue Domain, mit allen Subdomains oder als Suchmuster,
  mit Vorschau der Erklärung; die Erklärung lässt sich als Kommentar in
  Pi-hole übernehmen.

### Phase 2 — Bestand aus Proxmox/UniFi übernehmen

Unter „Quellen“ lassen sich beliebig viele Proxmox- und UniFi-Instanzen
anlegen (Proxmox: API-Token, UniFi: API-Key der offiziellen, lokalen
Network-Integration-API). Anders als bei NPM/Pi-hole gibt es dafür
**keinen automatischen Abgleich** — nur eine Übersicht, die bei jedem
Aufruf live neu abfragt, mit einem „Übernehmen“-Link je Zeile, der zum
vorausgefüllten Eintrags-Formular führt (angelegt wird erst beim
Speichern dort). Details: Abschnitt 17 in [homelab-hub-plan.md](homelab-hub-plan.md).

### Phase 2 — Linux Update Dashboard

Unter „Update-Dashboard“ lässt sich eine Verbindung zum
[Linux Update Dashboard](https://github.com/TheDuffman85/linux-update-dashboard)
anlegen. Empfohlen ist ein **API-Token** (dort unter Einstellungen →
API-Tokens, read-only genügt): Damit liest Homelab Hub Systeme und
Update-Stände ohne Anmeldung. Das Dashboard erlaubt nur 5 Anmeldungen pro
Minute — ohne Token kam es deshalb zu „too many requests“.
**Benutzername/Passwort** (Konto ohne TOTP) sind optional und nur für
„Anlegen“ und „Auf Domainnamen umstellen“ nötig, weil API-Tokens dort keine
Systeme anlegen/ändern und keine SSH-Zugangsdaten lesen dürfen; die
Sitzung wird wiederverwendet statt bei jeder Aktion neu angemeldet.
Die Vergleichsseite zeigt für jeden eigenen
Maschinen-Eintrag, ob er dort schon existiert — per Domainname, per IP,
oder gar nicht — und bietet „Anlegen“ (mit Auswahl einer dort bereits
hinterlegten SSH-Zugangsdaten-Referenz) bzw. „Auf Domainnamen umstellen“
an. Auch hier kein automatischer Abgleich. Details: Abschnitt 18 in
[homelab-hub-plan.md](homelab-hub-plan.md).

### Updates — Pakete und Container

Übersicht, Liste, Topologie und Home Assistant zeigen zwei Arten von
Updates (dazu am Dienst neue Versionen von GitHub, siehe unten):

- **Paket-Updates je Maschine** aus dem Update Dashboard (Anzahl, davon
  sicherheitsrelevant, „Neustart nötig“). Zugeordnet wird über den
  Hostnamen des Systems im Dashboard: Er muss dem Namen oder der Adresse
  der Maschine entsprechen (Groß-/Kleinschreibung egal).
- **Image-Updates der Docker-Container** aus Dockhand — an der Maschine,
  auf der sie laufen (alle Container ihrer Dockhand-Umgebung, mit Namen),
  und am Dienst, der mit einem Container verknüpft ist. Die Umgebung einer
  Maschine ergibt sich aus „Läuft Docker“ (Reiter „Docker & Proxmox“),
  sonst aus der Adresse der Umgebung in Dockhand, wenn sie eindeutig zur
  Maschine passt.

Der Stand wird **im Hintergrund** geholt: kurz nach dem Start und danach
alle 15 Minuten (Einstellungen → „Update-Stand“, 0 = aus), außerdem über
„Updates aktualisieren“ auf Übersicht und Liste. Die Zeile „Update-Stand“
nennt Alter und Umfang und klappt auf, welche Systeme oder
Docker-Umgebungen Updates haben, aber keiner Maschine im Hub zugeordnet
sind. Ist eine Quelle nicht abrufbar, bleibt ihr letzter Stand stehen und
die Seite sagt es; eine einzelne ausgefallene Docker-Umgebung blendet die
anderen nicht aus.

**Ein Dienst ist über Umgebung und Namen mit seinem Container
verknüpft**, nicht über die Container-ID: Docker vergibt bei jedem
Neuanlegen — also bei jedem Image-Update — eine neue ID, der Name bleibt
(Dockhand selbst findet den neuen Container so wieder). Die ID führt der
Hub nur mit (Protokoll: „verknuepfung_nachgezogen“); sie zählt
ersatzweise, wenn ein Container umbenannt wurde, und für alte
Verknüpfungen, die noch keinen Namen kennen. Diese werden beim nächsten
Abruf ergänzt — ist ihre ID schon verschwunden, nur bei eindeutigem
Treffer: über den Container-Namen (= erster Teil des Dienstnamens), sonst
über den veröffentlichten Port auf der Maschine des Dienstes, wenn der
Name dazu passt. Alles andere bleibt unangetastet und muss im Reiter
„Dockhand“ neu verknüpft werden.

Nach einem Update über die Schnittstelle lässt Dockhand die Meldung
„Update verfügbar“ unter der alten Container-ID stehen, bis es selbst
wieder prüft. Der Hub wertet Meldungen deshalb nur für Container aus, die
es noch gibt — sonst gälte die alte Meldung dem gleichnamigen neuen
Container.

Dockhand selbst prüft die Images nach seinem eigenen Zeitplan; der Hub
liest nur dessen Ergebnis (`/api/containers/pending-updates`).

**Zuordnung:** Systeme und Docker-Umgebungen, die zu keiner Maschine
gehören, stehen unter „Zuordnung“ (Link in der Zeile „Update-Stand“ und
im Handlungsbedarf). Dort lassen sie sich mit einer vorhandenen Maschine
verknüpfen — mit Vorschlag über den Namen — oder als neue Maschine
anlegen. Eine von Hand gesetzte Verknüpfung zu einem System geht dem
Abgleich über den Hostnamen vor.

**Updates anstoßen** (Reiter „Updates“ der Maschine bzw. „Dockhand“ des
Dienstes), immer nur auf Klick und nach Rückfrage:

- *Container:* Dockhand zieht das neue Image und legt den Container mit
  denselben Einstellungen neu an (`POST /api/containers/batch-update`,
  das Token braucht dort das Recht „create“). Läuft im Hintergrund;
  danach wird der Stand aufgefrischt. Angestoßen wird über den Namen:
  der Hub fragt vorher, unter welcher ID Dockhand den Container gerade führt.
- *Pakete:* das eingebaute Playbook `system_update.yml` über Ansible
  (`apt upgrade` bzw. `dnf upgrade`, kein automatischer Neustart).
  Proxmox-Hosts überspringt es bewusst.

### Geräte im Netz — neue Geräte melden

Unter **Heimnetz → Geräte im Netz** steht alles, was UniFi je im Netz
gesehen hat (Schlüssel ist die MAC-Adresse), mit Adresse, Art und „zuletzt
gesehen“. Gelesen wird mit der Bestandssuche, also im Takt des
Update-Stands; „Neu einlesen“ holt den Stand sofort.

- **Erstes Einlesen** einer UniFi-Quelle: alles Vorhandene gilt als
  bekannt. Danach ist jedes Gerät mit unbekannter MAC-Adresse **neu**.
- **Neu** bleibt es, bis man „Kenne ich“ klickt oder es als Maschine
  aufnimmt („Als Maschine“ belegt Name, Adresse und Verknüpfung vor). Was
  als Maschine im Hub steht, zählt nie als neu.
- **Gemeldet** wird unter „Handlungsbedarf“ (mit Zähler am Menüpunkt) und —
  wenn dort „Neues Gerät im Netz“ gewählt ist — über Pushover und Home
  Assistant; mehr als drei auf einmal ergeben eine Sammelmeldung.
- **Private WLAN-Adressen:** Handys melden sich je WLAN mit einer
  zufälligen MAC-Adresse an (gekennzeichnet als „private Adresse“). Sie
  bleibt je Netz normalerweise gleich; wechselt ein Gerät sie, erscheint es
  erneut als neu.
- „Vergessen“ nimmt ein Gerät aus der Liste; taucht es wieder auf, gilt es
  als neu. Der Schalter „Neue Geräte melden“ stellt das Markieren ab —
  gemerkt wird dann weiter, nur still.

### Abhängigkeiten — was braucht was

Im Reiter **Abhängigkeiten** eines Dienstes oder einer Maschine steht, was
der Eintrag **braucht**, um zu funktionieren (die Fotosammlung ihre
Datenbank und das NAS, alles den DNS-Server), und wer ihn braucht —
unmittelbar und, gestrichelt, über andere. Ein Dienst braucht immer die
Maschine, auf der er läuft; das muss niemand eintragen. Ein Kreis lässt
sich nicht eintragen.

Fällt etwas aus (nicht erreichbar laut Uptime Kuma), wertet die Übersicht
das aus:

- Alles, was den ausgefallenen Eintrag braucht — auch über mehrere Stufen —
  bekommt das Abzeichen **betroffen** und zählt als Warnung, auch wenn es
  selbst gar nicht überwacht wird.
- Ist das Betroffene selbst nicht erreichbar, gilt der Ausfall dessen, was
  es braucht, als **Ursache**.
- **Handlungsbedarf und Benachrichtigungen** (Home Assistant, Pushover)
  nennen den Ausfall einmal bei der Ursache — „nas ist nicht erreichbar —
  betrifft auch: db, fotos, wiki“ — statt für jede Folge einzeln. Wer
  daneben ein eigenes Anliegen hat (ein Update, ein Backup-Problem), bleibt
  damit aufgeführt.
- Ist die Ursache behoben und etwas davon Abhängiges weiterhin aus, wird es
  dann eigens gemeldet. Entwarnungen kommen nur für das, was auch gemeldet
  wurde.

Die 3D-Übersicht zeigt am gewählten Dienst und an der Maschine „Braucht“
und „Gebraucht von“.

### Snapshots — regelmäßig, automatisch, gemeldet

Unter **Betrieb → Snapshots** steht, im Aufbau wie die Backup-Seite, für
jeden Proxmox-Gast der neueste Snapshot, die Snapshots der letzten 14 Tage,
ihr Rhythmus und ein Zustand. Gelesen wird im Hintergrund (Vorgabe alle 30
Minuten) und über „Jetzt aktualisieren“.

- **Von einem Zeitplan des Hubs erfasst:** Der neueste Snapshot muss jünger
  sein als der Rhythmus plus Karenz (Vorgabe 1 Stunde), sonst — oder wenn
  der letzte geplante Snapshot fehlschlug — **Fehler**.
- **Ohne Zeitplan** erkennt der Hub den Rhythmus aus den vorhandenen
  Snapshots (ab drei, z.B. von cv4pve-autosnap). Bleibt der nächste länger
  aus als der doppelte Abstand plus Karenz, ist das eine **Warnung**.
  Gestoppte Gäste und Gäste ohne Rhythmus werden nicht bewertet.
- Jeder Snapshot zählt, egal wer ihn angelegt hat.

**Zeitpläne:** „Zeitplan“ legt fest, für welche Gäste (alle, mit Ausnahmen,
oder ausgewählte; wahlweise nur laufende, eine oder alle Quellen) der Hub
in welchem Rhythmus (stündlich bis wöchentlich) einen Snapshot anlegt. Sie
heißen `hubauto<Nr>-JJJJMMTT-HHMM`. „Behalten“ räumt danach die ältesten
**eigenen** Snapshots dieses Zeitplans ab — fremde nie. Geprüft wird alle
fünf Minuten; „jetzt ausführen“ startet einen Lauf sofort. Das API-Token
braucht `VM.Snapshot` (Befehle auf der Seite).

**Meldungen:** Fehler und Warnungen stehen unter „Handlungsbedarf“ (mit
Punkt am Menüpunkt) und kommen als Benachrichtigung „Snapshot ausgeblieben
oder fehlgeschlagen“ samt Entwarnung, wenn es wieder läuft — über Home
Assistant, Pushover und E-Mail, wo diese Art gewählt ist.

### Datei-Backup — Ordner der Maschinen auf ein Netzwerk-Share

Unter **Betrieb → Datei-Backup** spiegelt ein **Job** Ordner einer Maschine
nach Zeitplan (Cron) auf ein **Netzwerk-Share**. Dafür läuft
[rclone](https://rclone.org) im Container des Hubs (im Image enthalten):

- **Quelle:** rclone liest per **SFTP** von der Maschine, angemeldet mit
  den Ansible-Zugangsdaten (Passwort oder SSH-Schlüssel). Auf der Maschine
  wird nichts installiert. Mit „Als root lesen“ startet rclone den
  SFTP-Server über `sudo -n` (braucht sudo ohne Passwort).
- **Ziel SMB:** rclone schreibt direkt auf die Freigabe, ohne Einhängen.
- **Ziel NFS:** rclone kennt kein NFS. Docker hängt das Share als Volume in
  den Container (keine Sonderrechte nötig); die Ergänzung für
  `docker-compose.yml` zeigt das Share-Formular nach dem Speichern, etwa:

  ```yaml
  services:
    homelab-hub:
      volumes:
        - backup_nas:/mnt/backup
  volumes:
    backup_nas:
      driver: local
      driver_opts:
        type: nfs
        o: "addr=nas.int.example,rw,nfsvers=4.1"
        device: ":/volume1/backup"
  ```

**Nur Geändertes wird kopiert:** `rclone sync` vergleicht Größe und
Änderungszeit. Auf dem Share liegt je Job

    <Basisordner>/<Zielordner>/current/<Pfad>                ← aktueller Stand
    <Basisordner>/<Zielordner>/versions/<JJJJ-MM-TT_HHMMSS>/  ← was ein Lauf überschrieb oder löschte

Versionsordner älter als „Versionen behalten“ (Vorgabe 30 Tage) räumt der
Lauf ab. „Probelauf“ zeigt, was kopiert und gelöscht würde, ohne zu
schreiben; „Quelle testen“ und „testen“ am Share prüfen die Verbindungen.

**Log:** Jede kopierte, ersetzte, in Versionen verschobene und gelöschte
Datei steht im Log des Laufs (`rclone --use-json-log -v`, lesbar
aufbereitet), live während des Laufs und zum Herunterladen. Die Logs liegen
als Dateien unter `backup-logs/` neben der Datenbank.

Am Reiter **Backup** einer Maschine stehen ihre Jobs mit dem letzten Lauf.

### Dockhand-Backup — Volumes und Stacks sichern und wiederherstellen

Unter **Betrieb → Dockhand-Backup** steuert der Hub die Backup-Funktion von
[Dockhand](https://dockhand.pro/manual) (Beta ab 1.0.38, in Dockhand mit
`FEAT_BACKUPS_ENABLED=true` einschalten; das API-Token braucht
`backups:view` und `backups:manage`):

- **Sicherungen** (Konfigurationen) je Container oder Stack anlegen,
  ändern, löschen (wahlweise samt Snapshots): Ziel, Volumes, Container
  vorher stoppen, Aufbewahrung (letzte/täglich/wöchentlich/monatlich/jährlich).
- **Ziele** (restic-Repositories: lokal, SFTP, S3, B2, Azure, GCS, REST)
  anlegen, testen, initialisieren; **Wartung** check, prune, unlock, stats,
  repair und Datenprüfung (verify).
- **Snapshots** je Sicherung oder Ziel: durchsuchen, zwei vergleichen,
  löschen.
- **Wiederherstellen** mit Vorschau — in eine Umgebung (neue Volumes oder
  Pfade) oder die laufenden Daten überschreiben (mit Bestätigung), danach
  starten bzw. neu anlegen.

**Der Zeitplan liegt im Hub**, nicht in Dockhand: Dockhands API liefert
keine Lauf-Historie. Der Hub löst jede Sicherung selbst aus, liest den
Fortschritt live mit und legt ihn als Lauf mit Log ab. Hat eine
Konfiguration in Dockhand noch einen eigenen Cron, bietet die Seite
„in den Hub übernehmen“ an (Dockhand bekommt dann keinen mehr, sonst liefe
sie doppelt).

### Backup-Historie

**Betrieb → Backup-Historie** listet jeden Lauf beider Arten — Datei-Backup
und alles, was der Hub in Dockhand auslöst (Sicherung, Wiederherstellung,
Prüfung, Wartung, Snapshots löschen) — mit Auslöser, Dauer, Ergebnis und
vollständigem Log; filterbar nach Art und Status, laufende Läufe lassen
sich abbrechen. Aufbewahrt wird so lange wie die Abgleich-Läufe; der letzte
Lauf je Job bleibt immer. Fehlgeschlagene Läufe stehen unter
„Handlungsbedarf“ und kommen als Benachrichtigung „Sicherungslauf
fehlgeschlagen“, wo diese Art gewählt ist.

### Proxmox-Gäste steuern

Läuft eine Maschine als LXC-Container oder VM in Proxmox, zeigt ihr Reiter
**Proxmox** den Gast (Zustand, Laufzeit, Snapshots) und steuert ihn:
**Starten**, **Herunterfahren**, **Neu starten**, **Hart stoppen** und
**Snapshot anlegen**. Angeboten wird, was zum Zustand passt; jede Aktion
fragt nach. Neben dem Container-Assistenten (unten) ist das die einzige
Stelle, an der der Hub in Proxmox schreibt — nie von selbst, nur auf Klick. Proxmox-Hosts selbst lassen sich von hier
nicht steuern; Snapshots zurückspielen oder löschen bleibt der Oberfläche
von Proxmox überlassen.

- **Welcher Gast:** wie im Reiter „Hardware & Netz“ — die VM-ID aus der
  Übernahme, sonst der Name, sonst die Adresse.
- **Rechte:** `VM.PowerMgmt` zum Steuern, `VM.Snapshot` für Snapshots. Die
  Leserechte der Backup-Überwachung reichen nicht; fehlt etwas, sind die
  Knöpfe gesperrt und der Reiter nennt die Befehle für den Proxmox-Host
  (eigene Rolle `HubGuestControl` auf `/vms`, zusammen mit `PVEAuditor` —
  eine Berechtigung auf `/vms` ersetzt dort das von „/“ Geerbte, die Rolle
  bringt deshalb auch die Leserechte der Backup-Überwachung mit).
- **Ablauf:** Proxmox erledigt jede Aktion als Aufgabe. Der Hub wartet bis
  zu 20 Sekunden auf ihr Ende und meldet sonst „läuft noch“.
- **Snapshot vor dem Update:** Im Reiter „Updates“ einer Maschine legt der
  Haken „vorher Snapshot“ einen Snapshot an, bevor die Paket-Updates
  starten. Scheitert er oder wird er nicht rechtzeitig fertig, startet das
  Update nicht.

### Container anlegen — neuer LXC-Container in einem Durchgang

**Betrieb → Container anlegen** (`/lxc/new`) legt einen LXC-Container auf
Proxmox an und richtet ihn gleich ein. Der Assistent fragt in fünf
Abschnitten, rechts steht laufend die Zusammenfassung:

1. **Ziel** — Proxmox-Quelle und Knoten; die VM-ID ist leer die nächste
   freie. Fehlen dem Token Rechte, nennt der Assistent die Befehle.
2. **System** — Hostname (daraus der Name des Eintrags, mit Präfix und
   Zone wie im Eintragsformular) und ein Template. Angeboten werden nur
   Templates, die auf einem Storage des Knotens schon liegen (in Proxmox
   unter Storage → CT-Templates laden).
3. **Ressourcen** — ein Profil wählen und bei Bedarf anpassen, dazu der
   Storage für die Festplatte. Profile (Kerne, RAM, Swap, Disk, Notiz) sind
   frei anlegbar unter **Container anlegen → Profile** (`/lxc/profiles`);
   „Klein“, „Mittel“ und „Groß“ sind vorbereitet.
4. **Netzwerk** — zuerst die **vorgemerkten Adressen** der IP-Verwaltung,
   darunter je Kategorie die ersten freien, eine eigene Adresse oder DHCP.
   Präfix, Gateway und VLAN kommen aus der Kategorie der Adresse. Eine
   vorgemerkte Adresse ist mit dem Eintrag eingelöst; in der Liste der
   Vormerkungen führt **als Container** direkt mit Adresse und Namen in den
   Assistenten.
5. **Zugang und Einrichtung** — root-Zugang aus den Ansible-Zugangsdaten
   (Benutzer `root`): ein SSH-Schlüssel wird im Container hinterlegt, ein
   Passwort als root-Passwort gesetzt. Danach wahlweise:
   - **starten und als Maschine anlegen** (mit dem Gast verknüpft; DNS
     folgt mit dem nächsten Abgleich),
   - **SSH prüfen und Python installieren** (für Ansible; mit Passwort
     schaltet der Hub vorher root-SSH über `pct exec` auf dem Knoten frei —
     dafür Zugangsdaten des Knotens wählen),
   - **Docker installieren und mit Dockhand verbinden** (setzt „nesting“
     im Container, Hawser im Standard-Modus),
   - **Ping-Monitor in Uptime Kuma**.

Der Container ist unprivilegiert und trägt das Tag `homelab-hub`. Der
Auftrag läuft im Hintergrund; seine Seite zeigt jeden Schritt mit Zustand,
Meldung, Ansible-Lauf und Protokoll. Schlägt ein Schritt fehl, bleiben die
übrigen aus — der Container wird **nie** automatisch gelöscht; der
Handlungsbedarf meldet den Abbruch.

- **Rechte:** zusätzlich zu den Leserechten `VM.Allocate`, `VM.Config.*`
  und `VM.PowerMgmt` auf `/vms`, `Datastore.AllocateSpace` auf dem Storage
  und ab Proxmox VE 8 `PVESDNUser` auf `/sdn/zones` für die Bridge. Der
  Assistent prüft das beim Wählen des Knotens und zeigt die `pveum`-Befehle
  (Rollen `HubGuestCreate` und `HubStorageUse`).
- **DHCP** geht nur ohne die Schritte danach — der Hub kennt die Adresse
  sonst nicht.

### Wake-on-LAN — Maschinen aufwecken

Eine schlafende Maschine lässt sich über **Aufwecken** starten: auf ihrer
Seite (oben neben „Playbook starten“) und in der 3D-Übersicht an der
gewählten Maschine. Der Knopf erscheint, sobald der Hub ihre MAC-Adresse
kennt — in dieser Reihenfolge: an der Maschine eingetragen (Reiter
„Allgemein“), aus der Verknüpfung mit einem UniFi-Gerät, oder das, was
UniFi zuletzt unter ihrer Adresse gesehen hat („Geräte im Netz“).

Gesendet wird das übliche Magic Packet per UDP an Port 9, je dreimal an
die Broadcast-Adresse des Netzes der Maschine (aus der IP-Verwaltung,
sonst /24) und an 255.255.255.255.

**Voraussetzungen:** Das Paket bleibt im eigenen Netzsegment — der Hub
muss im selben Netz stehen wie die Maschine. Im Docker-Container geht das
nur mit `network_mode: host`; mit dem üblichen Bridge-Netz (wie in der
mitgelieferten `docker-compose.yml`) kommt das Paket nicht im Heimnetz an,
und der Hub sagt das nach dem Senden dazu. Die Maschine selbst muss
Wake-on-LAN eingeschaltet haben (BIOS, Netzwerkkarte). Ob sie aufwacht,
kann der Hub nicht bestätigen — das zeigt danach die Erreichbarkeit.

### Benachrichtigungen — Wege, Anlässe, Statusmeldungen

**Betrieb → Benachrichtigungen** bündelt alles, was der Hub meldet:

- **Wege:** E-Mail, Pushover und Home Assistant mit Zustand, letztem Lauf
  und Testnachricht. E-Mail wird hier eingerichtet (SMTP-Server, STARTTLS
  oder SSL/TLS, Port, Anmeldung — das Passwort verschlüsselt —, Absender,
  mehrere Empfänger), Pushover und Home Assistant auf ihren eigenen Seiten.
- **Was über welchen Weg:** eine Tabelle aller Anlässe (nicht erreichbar,
  Entwarnung, Backup, Snapshot, Updates, Abgleich, Ansible, neues Gerät) mit
  einem Haken je Weg. Jeder Weg führt sein eigenes Gedächtnis und meldet nur,
  was sich seit seinem letzten Durchgang geändert hat; per E-Mail kommt
  alles eines Durchgangs in einer Nachricht.
- **Regelmäßige Statusmeldungen:** frei benannt, mit Zeitplan (täglich um,
  an bestimmten Wochentagen um, am N. des Monats um, alle N Stunden), Wegen
  und Inhalten — Überblick, Handlungsbedarf, Erreichbarkeit (mit Ursache und
  Betroffenem), Updates, neue Versionen auf GitHub, Backup, Snapshots, neue
  Geräte, Abläufe (Abgleich, Ansible, Pi-hole-Sync), alle Maschinen, alle
  Dienste, Bereiche, IP-Adressen und der Hub selbst (Version, Sicherung,
  Alter der Stände, Selbsttest). Die Abschnitte über Maschinen und Dienste
  lassen sich auf Bereiche beschränken; „nur bei Handlungsbedarf“ schickt
  nichts, solange in den gewählten Inhalten nichts zu tun ist. Die Vorschau
  zeigt den Text mit dem aktuellen Stand, „jetzt senden“ schickt sofort.
  Pushover nimmt höchstens 1024 Zeichen — dort wird gekürzt.
- Darunter die letzten gesendeten Meldungen mit Fehlern.

### Pushover — Benachrichtigungen ohne Home Assistant

Unter **Integrationen → Pushover** lassen sich dieselben Meldungen wie
über Home Assistant direkt aufs Handy schicken: nicht erreichbar,
Entwarnung, Backup, Updates, fehlgeschlagene Abgleich- und Ansible-Läufe.
Nötig sind das Token einer eigenen Pushover-Anwendung und der Benutzer-
oder Gruppenschlüssel (beides verschlüsselt abgelegt), wahlweise ein
einzelnes Gerät. Welche Anlässe gemeldet werden, wählt man dort; Ausfälle
und fehlgeschlagene Läufe können mit hoher Priorität kommen (durchbricht
die Ruhezeiten). Ist die Adresse des Hubs hinterlegt, führt die Nachricht
beim Antippen zur passenden Seite.

Der Hub sieht alle drei Minuten und sofort nach jeder Änderung des Stands
nach. Gemeldet wird nur, was sich seit dem letzten Mal geändert hat — beim
Einschalten merkt er sich den Stand, Bestehendes kommt nicht noch einmal.
Pushover und Home Assistant führen je ein eigenes Gedächtnis und arbeiten
unabhängig voneinander. „Zugang prüfen“ fragt Pushover, ob Token und
Schlüssel gelten, ohne etwas zu senden; „Testnachricht“ schickt eine.

### MCP-Dienst — Claude & Co. steuern den Hub

Unter **Integrationen → MCP-Dienst** (`/mcp/settings`) wird der Hub zum
MCP-Server (Model Context Protocol): Claude Desktop, Claude Code und andere
MCP-Clients lesen und steuern das Heimnetz über gut 60 Werkzeuge — Einträge,
DNS & Proxy, IP-Adressen, Proxmox, Container-Assistent, Ansible, Updates,
Pi-hole, Backup, Geräte/Wake-on-LAN und Uptime Kuma.

- **Endpunkt:** `POST /mcp` (Streamable HTTP, zustandslos, JSON-Antworten),
  Anmeldung mit `Authorization: Bearer hhmcp_…`. Claude Code:
  `claude mcp add --transport http homelab-hub https://hub.example/mcp --header "Authorization: Bearer <TOKEN>"`;
  Claude Desktop über `npx mcp-remote` (die Seite zeigt die fertige
  Konfiguration).
- **Freigabe in drei Stufen**, alle müssen zustimmen: der Dienst selbst
  (ab Werk aus), je Bereich ein Schalter für Lesen und einer für Ändern
  (ab Werk: Lesen an, Ändern aus) plus jedes Werkzeug einzeln, und das Token
  mit eigenen Rechten je Bereich (nichts, lesen, ändern).
- **Tokens:** je Client eines, mit Ablaufdatum, zuletzt benutzt (Zeit, IP),
  jederzeit widerrufbar. Gespeichert wird nur ein Hash — der Klartext steht
  einmal nach dem Anlegen da. Zehn falsche Tokens von einer IP in zehn
  Minuten sperren sie vorübergehend.
- **Vorschau:** Werkzeuge, die spürbar etwas ändern (Eintrag löschen oder
  abschalten, Gast stoppen, Container anlegen, Ansible-Läufe, Pi-hole-Updates,
  echter Abgleich …), antworten zuerst mit einer Vorschau und führen erst mit
  `confirm: true` aus.
- **Grenzen:** über MCP nie Einstellungen oder Verbindungen ändern, Benutzer
  oder Tokens verwalten oder Geheimnisse lesen — Passwörter, Tokens und
  Schlüssel werden aus jeder Antwort gefiltert.
- **Nachvollziehbar:** die letzten Aufrufe stehen auf der Seite; jede
  ausgeführte Änderung zusätzlich im Protokoll (Kategorie `mcp`), und in allen
  Protokollen steht „mcp:<Token>“ als Auslöser.
- Von außerhalb des Heimnetzes nur über HTTPS (Reverse Proxy) oder VPN
  erreichbar machen.

### Was ist neu

Unter **Was ist neu** (unten im Menü) steht, was mit jeder Version
dazugekommen ist, die neueste zuerst. Nach einem Update geht beim ersten
Seitenaufruf einmalig ein Fenster mit den Neuerungen seit dem letzten
Stand auf (höchstens drei Versionen, der Rest steht auf der Seite). Was
ein Benutzer gesehen hat, merkt sich der Hub am Benutzer — das Fenster
kommt also auch in einem anderen Browser nicht noch einmal. Beim
Erststart gibt es kein Fenster.

Gepflegt wird die Liste von Hand in `app/whatsnew.py`; ein Test erinnert
daran, wenn zu einer neuen Version der Eintrag fehlt.

### Neue Versionen über GitHub

Liegt der Quelltext eines Dienstes auf GitHub, lässt sich das Repository
am Dienst hinterlegen: beim Anlegen im Feld „GitHub-Repository“, später im
Reiter **GitHub** (Adresse der Projektseite oder kurz `besitzer/name`).
Der Hub sieht dort regelmäßig nach der neuesten Version und meldet am
Dienst ein Update, sobald sie neuer ist als die installierte — auf
Übersicht, Liste, Topologie, unter „Handlungsbedarf“, in Home Assistant
und in den Widgets, neben einem etwaigen Image-Update aus Dockhand.

- **Neueste Version** ist das neueste Release, so wie GitHub es als
  „Latest“ führt (ohne Entwürfe und Vorabversionen). Veröffentlicht ein
  Projekt keine Releases, zählt der höchste Tag; Vorabversionen (rc, beta …)
  nur, wenn es keinen anderen gibt.
- **Installierte Version:** Der Hub kann nicht nachsehen, was läuft. Beim
  ersten Prüfen gilt deshalb die dann neueste Version als installiert;
  läuft tatsächlich eine ältere, trägt man sie im Reiter ein. Nach einem
  Update bestätigt der Knopf „… ist installiert“ die neue Version, die
  Meldung verschwindet. Verglichen werden die Zahlen (`v1.10` ist neuer als
  `v1.9`, ein vorangestelltes „v“ zählt nicht).
- **Versionshinweise:** Den Text, den das Projekt zum Release schreibt,
  zeigt der Reiter gleich mit (aufgeklappt, solange ein Update ansteht).
  Der Text stammt aus fremder Hand: dargestellt werden nur Überschriften,
  Listen, Code und Links, HTML darin bleibt Text, Bilder werden zu Links.
- **Nach einem Image-Update über den Hub** vermerkt der Hub die neueste
  Version selbst als installiert — wenn das Image des verknüpften
  Containers einem wandernden Tag folgt (`latest`, `release` …). Bei einem
  Tag mit Versionsnummer ändert ein neues Image die Version nicht; dort
  bleibt die Meldung stehen.
- **Abruf:** stündlich im Hintergrund, je Repository aber nur, wenn sein
  Stand älter ist als das Intervall unter Einstellungen → „Update-Stand“
  (Vorgabe 6 Stunden, 0 = aus) — ein Neustart löst keine Abfragewelle aus.
  Dienste mit demselben Repository kosten eine Abfrage, unveränderte
  Stände eine bedingte. „Jetzt prüfen“ im Reiter fragt sofort.
- **Limit und Token:** Ohne Anmeldung erlaubt GitHub 60 Abfragen je Stunde
  und Adresse. Ist das Limit erreicht, bricht der Lauf ab und setzt später
  fort; der Reiter sagt, ab wann. Ein Token (Einstellungen, verschlüsselt
  abgelegt) hebt das Limit auf 5000 und ist für private Repositories nötig —
  für öffentliche genügt eines ohne jede Berechtigung.
- **Fehler:** Ist GitHub nicht erreichbar, bleibt die zuletzt gelesene
  Version stehen und der nächste Lauf versucht es wieder. Ein Repository,
  das es nicht (mehr) gibt, steht unter „Handlungsbedarf → Einrichtung“.

An GitHub geht dabei nichts außer dem Namen des Repositorys. Der gelesene
Stand liegt in der Datenbank (`github_repos`) und übersteht Neustarts.

### Uptime Kuma — Monitore anlegen und Status anzeigen

Unter „Uptime Kuma“ lässt sich eine Instanz anbinden (Stand: Version 2.x).
Die Vergleichsseite stellt Homelab Hubs aktive Einträge den Monitoren
gegenüber:

- **Verknüpfen:** Treffer per Domainname, IP und Port werden
  vorgeschlagen, einzeln oder alle auf einmal verknüpfbar.
- **Anlegen:** Für Einträge ohne Monitor einzeln (Art, URL/Host, Port,
  Intervall, Gruppe wählbar) oder als Sammelaktion — Dienste als
  HTTP-Monitor, Maschinen als Ping auf den Domainnamen, mit den in Uptime
  Kuma als Standard markierten Benachrichtigungen.
- **Einlesen:** Monitore ohne Homelab-Hub-Eintrag lassen sich als Dienst
  bzw. Maschine übernehmen (vorausgefülltes Formular, verknüpft).

Der Status erscheint in der Übersicht (Farbe der Türme, Kachel
„Erreichbar“), in der Liste (Spalte „Erreichbar“, Kachel „Offline“,
Warnung bei bald ablaufendem TLS-Zertifikat), in der
Topologie (farbiger Umriss) und am Eintrag selbst. Er wird über
`/metrics` gelesen, höchstens einmal je Minute.

Uptime Kuma hat keine REST-API zum Verwalten von Monitoren; Liste und
Anlegen laufen deshalb wie in dessen Weboberfläche über Socket.IO mit
Benutzername/Passwort (Konto ohne Zwei-Faktor-Anmeldung). Sobald in
Uptime Kuma API-Keys existieren, liest `/metrics` nur noch mit API-Key —
dann in der Verbindung zusätzlich einen hinterlegen.

### Home Assistant — Sensoren und Benachrichtigungen

„Home Assistant“ im Menü verbindet den Hub mit Home Assistant: Adresse
und ein **Langzeit-Zugriffstoken** (in Home Assistant: eigener Name →
Sicherheit → „Langlebige Zugriffstoken“) genügen — kein MQTT-Broker, keine
Zusatz-Integration. Das Token liegt verschlüsselt in der Datenbank.

- **Sensoren:** Der Hub überträgt seinen Stand im eingestellten Abstand
  (Vorgabe 5 Minuten) als Entitäten `sensor.homelab_hub_…` (Präfix
  einstellbar):
  - Gesamtstatus (`ok` / `warnung` / `fehler`, mit der Liste dessen, was
    ansteht) und `binary_sensor.…_problem`,
  - Kennzahlen: Maschinen, Dienste, Handlungsbedarf, Offline, Updates,
  - Backup: Status mit Zählern, Anzahl Fehler, letzte Sicherung
    (Zeitstempel), Belegung je Backup-Speicher in Prozent,
  - letzter Abgleich, je Bereich ein Sensor,
  - auf Wunsch je Maschine (Vorgabe: an) und je Dienst (Vorgabe: aus) ein
    Sensor mit Zustand, Adresse, Erreichbarkeit, Updates, Backup, Diensten.
  Die Seite zeigt alle Sensoren als Vorschau. Gesendet wird nur, was sich
  geändert hat; nach einem Neustart von Home Assistant alles neu.
- **Benachrichtigungen** über die Benachrichtigungsdienste von Home
  Assistant (Handy-App, Gruppen …) und/oder die Glocke dort. Wählbar:
  nicht erreichbar, Entwarnung, Backup-Problem, Updates, fehlgeschlagener
  Abgleich, fehlgeschlagener Ansible-Lauf. Gemeldet wird, was sich seit der
  letzten Übertragung geändert hat (die erste merkt sich nur den Stand);
  mehr als drei gleichartige Meldungen auf einmal werden zu einer
  zusammengefasst. Mit eingetragener Adresse des Hubs führt das Antippen
  zur passenden Seite. „Testnachricht senden“ prüft den Weg.
- **Ereignis `homelab_hub_event`:** Jede Änderung geht zusätzlich als
  Ereignis an Home Assistant (`type`, `kind`, `name`, `reason`, `title`,
  `url`) — für eigene Automationen. Die Seite hat dafür und für eine
  Dashboard-Karte Beispiele zum Kopieren.

Eigenheit der REST-Schnittstelle: So angelegte Sensoren lassen sich in
Home Assistant nicht umbenennen und sind nach dessen Neustart kurz weg,
bis der Hub wieder überträgt. Die Meldungen hängen am Abstand der
Übertragung — ein Ausfall wird also höchstens so viele Minuten später
gemeldet. Ist Uptime Kuma selbst nicht abrufbar, gibt es keine falsche
Entwarnung.

**Sofort statt im Takt:** Nach jedem Update-Abruf, Backup-Abruf, beendeten
Abgleich oder Ansible-Lauf überträgt der Hub gleich (zehn Sekunden später,
mehrere Auslöser ergeben einen Lauf), statt auf den nächsten Takt zu warten.

**Sensoren über MQTT:** Wahlweise meldet der Hub die Sensoren per
MQTT-Discovery als **Gerät „Homelab Hub“** an (Home Assistant → Abschnitt
„Sensoren übertragen über“: Broker, Port, Benutzer). Dann lassen sie sich
in Home Assistant umbenennen, einem Bereich zuordnen und sind nach dessen
Neustart sofort wieder da; schweigt der Hub drei Takte lang, werden sie
„nicht verfügbar“. Benachrichtigungen und Ereignisse laufen weiter über
REST (Adresse und Token) — ohne diese gibt es über MQTT nur die Sensoren.
Beim Wechsel räumt der Hub die Sensoren des alten Wegs ab.

### iOS-Widgets — der Stand des Heimnetzes auf dem iPhone

„iOS-Widgets“ im Menü bringt den Stand des Hubs auf Home- und
Sperrbildschirm, über die kostenlose App
[Scriptable](https://scriptable.app). Ein Widget wird im Browser gestaltet
und als fertiges Skript kopiert. Das Skript ist allgemein gehalten und lädt
Layout und Daten vom Hub — spätere Änderungen im Editor kommen deshalb ohne
erneutes Kopieren an.

- **Editor:** Größe (Klein, Mittel, Groß; für den Sperrbildschirm
  rechteckig, rund und als Zeile über der Uhr), Bereiche, Bausteine, Farben,
  Schriftgröße, hell oder dunkel — mit Live-Vorschau des aktuellen Stands.
  Die Vorschau zeichnet genau die Antwort, die auch das iPhone bekommt.
- **Bausteine:** Überschrift, Gesamtstatus („3 offen“ / „Alles ok“),
  Fortschrittsbalken (Anteil der Maschinen und Dienste, bei denen nichts
  offen ist), Erreichbarkeit, Updates, Backup, Maschinen und Dienste,
  dringendster Punkt, offene Punkte als Liste, Bereiche je Zeile, letzter
  Abgleich, Abstand. Was nicht in die gewählte Größe passt, fällt unten weg.
- **Musterseite:** fertige Vorlagen „Status auf einen Blick“,
  „Handlungsbedarf“ und „Alle Bereiche“, jede mit Knopf zum Anlegen und
  einer Anleitung in drei Schritten.
- **Bereiche:** Ohne Auswahl zählt das Widget alles, samt Abläufen und
  Einrichtung — dieselbe Zahl wie unter „Handlungsbedarf“. Mit Auswahl
  (z.B. ein Proxmox-Host) zählen nur dessen Maschinen und Dienste, und nur
  sie stehen in der Antwort.
- **Zugriff:** je Widget ein eigenes Token, nur lesend, einzeln
  widerrufbar. Das Token steht nur im Skript, in der Datenbank liegt sein
  Hash; das Skript wird einmal angezeigt, „Neues Skript“ stellt ein neues
  aus und entwertet das alte. `GET /api/widget` ist der einzige Abruf ohne
  Anmeldung — er verlangt das Token und liefert nichts außer den Blöcken
  dieses einen Widgets.
- **Unterwegs ohne VPN:** Das Widget zeigt die zuletzt geladenen Werte mit
  Zeitstempel und „offline“. Nach einem Widerruf vergisst es sie.

Im Skript steht die Adresse, unter der der Browser den Hub beim Anlegen
erreicht hat; unter ihr muss ihn auch das iPhone erreichen (bei
Adresswechsel: „Neues Skript“). Antippen des Widgets öffnet den Hub. Wie
oft ein Widget aktualisiert, bestimmt iOS. Fehler stehen immer rot,
Warnungen orange; die Akzentfarbe — auf Wunsch „nach Zustand“ — gilt,
solange nichts offen ist. Auf dem Sperrbildschirm färbt iOS selbst.

Logik in [app/widgets.py](app/widgets.py), Routen in
[app/routes/widgets.py](app/routes/widgets.py), Vorschau und Editor in
[app/static/widgets.js](app/static/widgets.js).

### Externe Dienste und Maschinen

Unter „Extern“ lassen sich Dienste und Maschinen außerhalb der eigenen
Zone anlegen — Cloud-Dienste, VPS, fremde Websites. Sie werden **nie in
NPM oder Pi-hole** geschrieben (auch nicht, wenn ein interner Eintrag
nachträglich extern wird — dann entfernt ihn der nächste Lauf dort),
stehen aber allen anderen Integrationen zur Verfügung: Uptime Kuma, Dashy,
Termix, Update-Dashboard und die Topologie (eigene Farbe).
Name: beliebiger Hostname; Port und „läuft auf“-Adresse sind optional.

### Ansible — Playbooks aus GitLab auf den eigenen Maschinen

Unter „Ansible“ lassen sich Playbooks aus der eigenen GitLab-Instanz
direkt aus Homelab Hub starten. Fünf Reiter:

- **Playbook-Quellen:** GitLab-Adresse, Projektpfad, Branch und optional
  ein Access-Token (Leserecht auf das Repository, verschlüsselt
  gespeichert). Homelab Hub hält einen Checkout unter `/data/ansible/` und
  holt vor jedem Lauf den aktuellen Stand des Branches. Als Playbook gilt
  jede YAML-Datei, die eine Liste von Plays enthält (`roles/`,
  `group_vars/` u. ä. werden übersprungen).
- **Playbooks:** alle Playbooks je Quelle mit ihren Plays (Name, Hosts,
  Rollen/Tasks) und dem letzten Lauf, dazu die eingebauten (nur lesbar).
  Neue Playbooks anlegen und bestehende bearbeiten geht direkt im Editor;
  „In GitLab speichern“ committet auf den Branch der Quelle und pusht
  sofort — dafür braucht der Token `write_repository` (Rolle mindestens
  Developer, Branch nicht geschützt). Vor dem Speichern wird der aktuelle
  Stand geholt; wurde die Datei in GitLab seit dem Öffnen geändert, wird
  nicht überschrieben. YAML wird vorher geprüft, „Syntax prüfen“ führt
  `ansible-playbook --syntax-check` aus, ohne zu speichern. Commits tragen
  den Hub-Benutzer mit dem Zusatz „(Homelab Hub)“. Löschen ebenfalls als
  Commit (nicht, solange ein Zeitplan das Playbook nutzt).
- **Einrichtungs-Playbooks** (oben auf „Playbooks“): welches Playbook
  für „Docker installieren“ und „Hawser installieren“ läuft — eingebaut
  (`docker_install.yml`, `hawser_install.yml`) oder eines aus einer Quelle,
  dazu vorgeschlagene Zugangsdaten. Die eingebauten lassen sich per Klick
  als Vorlage in eine Quelle kopieren (Commit nach GitLab) und dann im
  Editor anpassen.
- **Zugangsdaten:** zwei Arten — *Benutzer / Passwort* oder
  *SSH-Schlüssel* (Ed25519 erzeugen oder privaten Schlüssel ohne
  Passphrase einfügen; der öffentliche wird angezeigt). Become über
  `sudo` oder `su` (root-Passwort als Become-Passwort, für Debian ohne
  sudo). Geheimnisse sind mit `SECRET_KEY` verschlüsselt, werden nie
  wieder angezeigt und in Ausgaben geschwärzt; ein Schlüssel liegt nur
  während des Laufs als 0600-Datei vor.
- **Läufe:** Start per Klick (Übersicht/Liste → „Ansible“ an der Maschine, oder
  „Playbook starten“ mit Mehrfachauswahl), wahlweise im Prüfmodus
  (`--check --diff`). Die Ausgabe erscheint live und bleibt gespeichert.
- **Zeitpläne:** Playbook für eine oder mehrere Maschinen automatisch nach
  Cron-Ausdruck (Minute Stunde Tag Monat Wochentag) ausführen, mit
  „jetzt ausführen“. Läuft der vorige Lauf desselben Zeitplans noch,
  wird übersprungen.

**Zugang einrichten** (Reiter „Ansible“ einer Maschine) — Debian erlaubt
root per SSH standardmäßig nur mit Schlüssel (`PermitRootLogin
prohibit-password`). Drei Wege:

1. **Normaler Benutzer + Become „su“** in den Zugangsdaten — geht sofort.
   „sudo installieren“ richtet danach sudo ein (optional ohne Passwort).
2. **SSH-Schlüssel hinterlegen:** trägt den öffentlichen Schlüssel einer
   Schlüssel-Zugangsdaten in `authorized_keys` ein (angemeldet z.B. über
   Weg 1); steht `PermitRootLogin` auf `no`, wird es auf
   `prohibit-password` gesetzt. Danach meldet sich der Hub als root per
   Schlüssel an.
3. **Root-SSH freischalten (nur LXC):** läuft auf dem Proxmox-Host und
   setzt im Container per `pct exec` `PermitRootLogin yes`
   (`/etc/ssh/sshd_config.d/10-homelab-hub-root.conf`), ohne Login im
   Container; „Zurücknehmen“ stellt `prohibit-password` wieder her. Den
   Container findet der Hub über die Proxmox-Quellen, angemeldet wird mit
   Zugangsdaten für den Proxmox-Host.

Alle drei Playbooks (`sudo_install.yml`, `ssh_key_deploy.yml`,
`root_ssh_lxc.yml`) sind wie die übrigen Einrichtungs-Playbooks unter
„Ansible → Playbooks“ austauschbar.

**Maschine einrichten** (Reiter „Docker & Proxmox“ einer Maschine):

- **Docker installieren:** Docker Engine mit Compose-Plugin aus dem
  offiziellen Repository (Debian/Ubuntu/Raspberry Pi OS, sonst
  get.docker.com); in LXC-Containern muss „nesting“ aktiv sein.
- **Hawser installieren & in Dockhand anlegen:** legt über die Dockhand-API
  ein Environment an (oder übernimmt das gleichnamige), verknüpft die
  Maschine damit und installiert [Hawser](https://github.com/Finsys/hawser)
  als Container. *Standard-Modus:* Homelab Hub erzeugt das Token, Hawser
  lauscht auf Port 2376, Dockhand verbindet sich zur Maschine.
  *Edge-Modus:* Dockhand erzeugt das Token, Hawser verbindet sich per
  `wss://<dockhand>/api/hawser/connect`. Läuft Hawser schon, lässt sich
  nur das Environment anlegen (mit dessen Token). Danach „Verbindung in
  Dockhand prüfen“. Das Token liegt verschlüsselt im Lauf, wird in der
  Ausgabe geschwärzt und steht auf der Maschine in
  `/etc/hawser/hawser.env` (0600). Der Dockhand-Token braucht Schreibrechte
  auf Environments.

Das **Inventar** erzeugt Homelab Hub je Lauf aus den gewählten
Maschinen-Einträgen (`ansible_host` = Adresse bzw. Domainname) mit den
Gruppen `homelab_hub` (alle; Alias `domainhub` für ältere Playbooks), `docker` und `proxmox_<node>`. Es enthält
**nur die gewählten Maschinen** — ein Playbook mit `hosts: all` erreicht
nichts anderes. Passwörter gehen in eine 0600-Datei (`--extra-vars @…`),
die nach dem Lauf gelöscht wird, nie in die Kommandozeile; in der
gespeicherten Ausgabe werden sie geschwärzt. SSH-Host-Keys werden nicht
geprüft (`ANSIBLE_HOST_KEY_CHECKING=False`). Läufe, die beim Neustart von
Homelab Hub noch aktiv waren, gelten als fehlgeschlagen. Das Image bringt
`ansible-core`, `git` und `sshpass` mit.

### Dashy — Dashboard befüllen und Konfiguration einlesen

Unter „Dashy“ lässt sich ein [Dashy](https://dashy.to) ab Version 4.x
anbinden. Voraussetzung: in Dashy `ENABLE_API=true` und ein `API_TOKEN`
gesetzt (alternativ Dashys Basic Auth mit Admin-Konto).

- **Einlesen:** Startseite und alle Seiten (`pages:`) mit Sektionen und
  Einträgen. Einträge werden Homelab Hub über die URL zugeordnet (Domainname,
  IP + Port) — Dashy verwirft beim Speichern eigene IDs, die URL bleibt.
- **Hinzufügen:** einzeln (Titel, URL, Icon, Beschreibung, Status-Check)
  oder als Sammelaktion — in eine bestehende Sektion, eine neue Sektion
  oder auf eine **neue Seite** (legt die Datei an und trägt sie in
  `pages:` ein). Je Aktion genau ein Schreibzugriff.
- **Entfernen** vom Dashboard, **Übernehmen** unbekannter Einträge als
  Dienst (eigene Zone/IP) oder als externer Dienst.
- **Bearbeiten** eines Eintrags (Titel, URL, Beschreibung, Icon, Öffnen-in,
  Status-Check) und **Verschieben** in einen anderen Abschnitt, auch auf eine
  andere Seite oder in einen neuen Abschnitt. Unbekannte Felder des Eintrags
  (z.B. `tags`) bleiben erhalten.
- **IP-Adresse als Beschreibung:** beim Hinzufügen automatisch (Dienste mit
  Port, z.B. `10.1.2.5:3000`); für vorhandene Einträge ohne Beschreibung per
  Sammelaktion „IP als Beschreibung ergänzen“.
- **Abschnitte** je Seite: umbenennen, Icon, eingeklappt anzeigen, nach
  oben/unten verschieben, löschen, neu anlegen. Vor jedem Schreiben wird
  geprüft, dass der Abschnitt in Dashy noch so heißt — sonst Abbruch statt
  Überschreiben.

Dashy sichert vor jedem Schreiben seine Konfiguration
(`user-data/config-backups/`); YAML-Kommentare gehen dabei verloren.

### Dashy — Konfiguration sichern und zurückspielen

Unter Dashy → „Sicherungen“ (je Verbindung) lässt sich die **ganze
Konfiguration** sichern: `conf.yml` und alle Unterseiten mit Sektionen,
Einträgen, `appConfig` und `pageInfo` — alles, was Dashys REST-API
ausliefert. Nicht dabei sind hochgeladene Icons und eigene CSS-Dateien.

- **Sichern:** von Hand (mit Notiz) oder automatisch — Vorgabe alle 24
  Stunden, gespeichert wird nur, wenn sich etwas geändert hat; von den
  automatischen bleiben die letzten 30, von Hand angelegte bleiben, bis
  man sie löscht. Beides ist auf der Seite einstellbar (0 Stunden = aus).
- **Ablage:** in der Datenbank des Hubs, der Inhalt verschlüsselt mit dem
  `SECRET_KEY`. **Herunterladen** liefert ein ZIP mit den YAML-Dateien, so
  wie sie in Dashys Datenverzeichnis gehören, plus einer Beschreibung zum
  verlustfreien Wiedereinlesen.
- **Zurückspielen:** zeigt zuerst je Datei, was geschähe (unverändert,
  wird überschrieben, wird neu angelegt, nur in Dashy). Geschrieben werden
  nur abweichende Dateien, die Unterseiten zuerst und `conf.yml` zuletzt.
  Der Stand davor wird automatisch als eigene Sicherung festgehalten, das
  Zurückspielen lässt sich also selbst zurücknehmen. Dateien, die es nur
  in Dashy gibt, bleiben liegen — die API kann keine Dateien löschen.
- **Hochladen:** das ZIP aus „Herunterladen“, ein ZIP mit YAML-Dateien aus
  Dashys Datenverzeichnis oder eine einzelne YAML-Datei; danach kommt
  zuerst der Vergleich, geschrieben wird erst auf Knopfdruck. So lässt
  sich eine Konfiguration auch auf ein anderes Dashy übertragen.
- Sicherungen überleben das Löschen ihrer Verbindung und lassen sich dann
  in eine andere zurückspielen.

Dashy selbst prüft `conf.yml` beim Schreiben gegen sein Schema und legt
vor jedem Schreibzugriff eine eigene Kopie unter `config-backups/` an.
Code: [app/dashy_backup.py](app/dashy_backup.py).

### Sicherung des Hubs

Einstellungen → „Sicherung des Hubs“: Die Datenbank enthält alles
(Einträge, Verbindungen, Einstellungen, Verlauf, Dashy-Sicherungen).
„Jetzt herunterladen“ liefert einen stimmigen Abzug; automatisch landet
alle 24 Stunden eine Kopie im Ordner `backups/` neben der Datenbank
(einstellbar — sinnvoll ist ein Ordner auf einem anderen Gerät), die
letzten 14 bleiben. **Der `SECRET_KEY` gehört getrennt dazu:** ohne ihn
lassen sich die Zugangsdaten einer zurückgespielten Datenbank nicht mehr
lesen. Zurückgespielt wird von Hand bei gestopptem Hub (Datei an die
Stelle von `domainhub.db` legen, mit demselben Schlüssel starten).

### Selbsttest

Einstellungen → „Selbsttest“ prüft alle aktiven Verbindungen einmal
lesend gegen die echten Systeme: erreichbar, Anmeldung in Ordnung — und
liefert die Schnittstelle noch die Felder, auf die sich der Hub verlässt?
Die automatischen Tests laufen gegen nachgebaute Antworten; ändert ein
Projekt seine Schnittstelle, fällt das hier auf („Feld … fehlt in der
Antwort“). Bei Proxmox nennt er zusätzlich fehlende Rechte des Tokens —
dasselbe prüfen „Verbindung testen“ und das Speichern einer Quelle.

## Versionierung

Semantische Versionierung (`MAJOR.MINOR.PATCH`). Die Nummer steht an genau
einer Stelle: [app/VERSION](app/VERSION). Sie erscheint in der Seitenleiste
(unter „Homelab Hub“; der Git-Stand des Builds als Tooltip) und als
Image-Tag in der Registry (`:latest`, `:<version>`, `:<commit>`). Das Image baut
[GitHub Actions](.github/workflows/ci.yml) nach grünen Tests bei jedem Push auf `main`.
Zu jeder neuen Version legt derselbe Workflow ein GitHub-Release an; die
Release-Notes erzeugt [tools/release_notes.py](tools/release_notes.py) aus den
„Was ist neu“-Texten in `app/whatsnew.py`, den Commits seit der vorigen Version
und dem Pull-Befehl für das Image.

Neue Version veröffentlichen: `app/VERSION` ändern, committen und taggen
(`git tag v$(cat app/VERSION)`).

## Einschränkungen (Version 1)

- Kein Redirection/Stream/404-Host, keine Access Lists in NPM
- Keine CNAME-Records in Pi-hole, das DNS-Wildcard bleibt unangetastet
- Zertifikate werden nur zugeordnet, nicht ausgestellt (DNS-01 bleibt
  Sache der jeweiligen NPM-Instanz)
- Genau ein Benutzer, keine Rollen, keine Zwei-Faktor-Anmeldung
- Keine Benachrichtigungen bei Fehlern — `/runs` und `/audit` prüfen

## Oberfläche anpassen

Die Oberfläche nutzt [Tailwind CSS](https://tailwindcss.com) v4 mit
[daisyUI](https://daisyui.com) 5 (helles und dunkles Theme, folgt ohne
eigene Wahl der Systemeinstellung). Das fertige `app/static/css/app.css`
ist eingecheckt — Betrieb und Docker-Image brauchen weder Node noch
einen Build-Schritt. Nach Änderungen an Templates oder
`frontend/app.css` neu bauen:

```bash
frontend/build.sh           # einmal (lädt beim ersten Aufruf die Tailwind-Binary)
frontend/build.sh --watch   # während der Entwicklung
```

Tailwind erzeugt nur Klassen, die es im Template-Quelltext findet.
Dynamisch zusammengesetzte Klassen (z.B. `badge-{{ variant }}`) stehen
deshalb in `frontend/app.css` unter `@source inline(...)`, neu genutzte
daisyUI-Komponenten in der `include`-Liste dort.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

Beide Ziel-APIs werden dabei mit aufgezeichneten Antworten nachgebildet,
nicht gegen echte Instanzen getestet.

Das Scriptable-Skript der iOS-Widgets läuft in den Tests gegen eine
Nachbildung von Scriptable ([tests/fixtures/scriptable_mock.js](tests/fixtures/scriptable_mock.js));
dafür braucht es `node`, ohne werden diese Tests übersprungen.

## Lizenz

[MIT](LICENSE)
