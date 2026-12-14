# Homelab Hub — Implementierungsplan

Zentrale Verwaltung interner Domainnamen. Hält den Sollzustand und
schreibt ihn in alle angebundenen Nginx-Proxy-Manager- und
Pi-hole-Instanzen.

Nachfolger von `npm-sync-plan.md`.

Dieses Dokument ist die Arbeitsgrundlage für Claude Code.

---

## 1. Ausgangslage und Zweck

Ein interner Name braucht heute einen Handgriff je Instanz: Proxy Host
auf jeder NPM-Instanz, gegebenenfalls DNS-Eintrag auf jedem Pi-hole.
Vergisst man einen, funktioniert es genau so lange, bis die betroffene
Instanz gebraucht wird. Mit jeder weiteren Instanz wird es schlimmer.

Homelab Hub macht daraus einen Handgriff: Ein Eintrag wird einmal gepflegt
und in alle Zielsysteme geschrieben.

**Nichts davon steht im Code.** Weder Adressen noch Zonen noch die Zahl
der Instanzen sind fest verdrahtet — alles wird zur Laufzeit in den
Einstellungen gepflegt. Die Anwendung startet ohne jede Vorkonfiguration
und wird über die Oberfläche eingerichtet.

Typischer Bestand:

| System | Rolle | Anzahl |
|---|---|---|
| NPM | Proxy Hosts | beliebig |
| Pi-hole | DNS-Records | beliebig |

Die Zone, unter der die Namen liegen, ist eine Einstellung. Zeigt in
Pi-hole ein Wildcard auf den Reverse Proxy, deckt es alle Dienstnamen
bereits ab — auch das ist keine Annahme der Anwendung, sondern
Umgebung.

---

## 2. Grundsätze

### 2.1 Nichts ist fest verdrahtet

Keine IP, kein Hostname, keine Zone, keine Portnummer und keine Anzahl
von Instanzen steht im Code oder in einer mitgelieferten Datei. Alles
Umgebungsabhängige ist eine Einstellung.

Das gilt auch für Dinge, die man leicht für Konstanten hält:

| Wert | Wo er herkommt |
|---|---|
| Adressen und Zugangsdaten der Ziele | Tabelle `targets` |
| Verwaltete Zone | Einstellung |
| Standardport und -schema für neue Dienste | Einstellung |
| Sync-Intervall, Aufbewahrungsfristen | Einstellung |
| Port und Bindeadresse der Anwendung | Umgebungsvariable |
| Zeitzone, Protokollstufe | Umgebungsvariable |

Beispielwerte gehören in die `.env.example` und in die README, nicht in
den Code. Ein Test darf keine echte Adresse enthalten.

Der Prüfstein: Die Anwendung muss sich in einer fremden Umgebung
einrichten lassen, ohne dass eine Zeile Code angefasst wird.

### 2.2 Homelab Hub hält die Wahrheit

Der Sollzustand liegt in Homelab Hub, nicht in den Zielsystemen. Ein
Abgleichlauf stellt her, was fehlt, und korrigiert, was abweicht. Das
ist der zentrale Unterschied zum Vorgängerentwurf: Es gibt keine
Master-Backup-Asymmetrie mehr und keine Frage, welche Instanz recht hat.

**Preis:** Die NPM-Oberfläche wird zur Anzeige. Wer dort direkt einen
verwalteten Host ändert, findet die Änderung nach dem nächsten Lauf
überschrieben. Das gehört sichtbar in die Oberfläche.

### 2.3 Nur Verwaltetes wird angefasst

Homelab Hub führt Buch darüber, welche Objekte es selbst angelegt hat
(Tabelle `mappings`). Alles andere in NPM oder Pi-hole bleibt unberührt
und wird lediglich als „nicht verwaltet" gemeldet.

Das ist die wichtigste Schutzregel. Weder NPM noch Pi-hole bieten ein
Feld, in dem sich Besitz markieren ließe — ohne eigene Buchführung
müsste Homelab Hub anhand des Namens raten, und beim ersten Irrtum löscht es
etwas, das jemand von Hand angelegt hat.

### 2.4 Idempotenz

Jeder Lauf führt zum selben Ergebnis, egal wie oft er läuft. Ist nichts
zu tun, schreibt er nichts und protokolliert das auch so.

### 2.5 Trockenlauf standardmäßig an

Ein frisch ausgerolltes Werkzeug mit Schreibrechten auf vier Systeme
schreibt beim ersten Start nichts. Der Trockenlauf wird bewusst
abgeschaltet.

### 2.6 Beliebig viele Ziele, Ausschluss statt Auswahl

Die Zahl der NPM- und Pi-hole-Instanzen ist offen. Ziele werden in den
Einstellungen angelegt und stehen danach allen Einträgen zur Verfügung.

Ein Eintrag gilt **standardmäßig für alle** Ziele passenden Typs.
Gespeichert werden nicht die ausgewählten, sondern die **ausgeschlossenen**
Ziele.

Das ist der entscheidende Unterschied: Kommt eine dritte NPM-Instanz
dazu, ist sie sofort für jeden bestehenden Eintrag zuständig, ohne dass
ein einziger Eintrag angefasst werden muss. Bei gespeicherter Auswahl
müsste man alle durchgehen — und würde es vergessen.

Der Ausschluss ist der Sonderfall und soll sich auch so anfühlen: Ein
Eintrag mit Ausschlüssen wird in der Übersicht markiert.

### 2.7 Ziele sind voneinander unabhängig

Ein nicht erreichbares Zielsystem darf die anderen nicht blockieren. Der
Lauf verarbeitet jedes Ziel für sich und endet als `partial`, wenn
mindestens eines scheiterte.

### 2.8 Zertifikate werden nicht verwaltet

Jede NPM-Instanz holt ihr Wildcard selbst per DNS-01. Homelab Hub ordnet
beim Anlegen eines Proxy Hosts nur das passende lokale Zertifikat zu:
auf dem Ziel das Zertifikat mit den passenden `domain_names` suchen,
dessen ID eintragen. Findet sich keines, wird der Host **nicht** angelegt
und der Fall als Warnung protokolliert. Ein Host mit falschem Zertifikat
wäre schlimmer als ein fehlender.

**Automatisch, mit manueller Überschreibung.** Vorgabe bleibt die
automatische Suche (exakter Treffer vor Wildcard). Im Formular eines
`service`-Eintrags lässt sich stattdessen ein bestimmtes Zertifikat fest
wählen — zur Auswahl stehen die über alle aktiven NPM-Ziele hinweg
gefundenen Zertifikate, dedupliziert über ihre `domain_names` (die pro
Instanz unterschiedliche interne `id` taugt dafür nicht, weil jede
Instanz ihr Wildcard unabhängig bezieht). Gespeichert wird deshalb die
Domainnamen-Kennung, nicht eine ID. Fehlt das gewählte Zertifikat auf
einem Ziel, gilt dieselbe Schutzregel wie bei der automatischen Suche:
kein Host, eine Warnung — nie ein falsches Zertifikat.

---

## 3. Datenmodell

### 3.1 Einträge

Zwei Typen, bewusst getrennt:

**`service`** — ein Dienst hinter dem Reverse Proxy.
Wird zu Proxy Hosts auf allen NPM-Zielen.
Felder: Name, Ziel-IP oder -Hostname, Port, Schema (`http`/`https`),
Websockets, Block Exploits, HTTP/2, HSTS, Force SSL, `advanced_config`,
Notiz, aktiv.

**`host`** — eine Maschine im Netz.
Wird zu DNS-Records auf allen Pi-hole-Zielen.
Felder: Name, IP, Notiz, aktiv.

Ein `service` braucht in aller Regel **keinen** DNS-Eintrag, weil das
Wildcard ihn abdeckt. Für Sonderfälle gibt es pro Eintrag den Schalter
`explicit_dns`, der zusätzlich einen Record anlegt.

### 3.2 Tabellen

```sql
CREATE TABLE entries (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL,              -- 'service' | 'host'
    name TEXT NOT NULL UNIQUE,       -- vollqualifiziert
    enabled INTEGER NOT NULL DEFAULT 1,
    explicit_dns INTEGER NOT NULL DEFAULT 0,
    target_address TEXT NOT NULL,    -- IP oder Hostname
    target_port INTEGER,             -- nur 'service'
    scheme TEXT,                     -- nur 'service'
    options TEXT,                    -- JSON, nur 'service'
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE targets (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,              -- 'npm' | 'pihole'
    label TEXT NOT NULL,
    url TEXT NOT NULL,
    username TEXT,                   -- nur npm
    secret TEXT NOT NULL,            -- verschlüsselt
    enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE entry_exclusions (
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    target_id INTEGER NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
    reason TEXT,
    PRIMARY KEY (entry_id, target_id)
);

CREATE TABLE mappings (
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    target_id INTEGER NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
    remote_id TEXT NOT NULL,         -- NPM: Host-ID, Pi-hole: "ip name"
    last_synced_at TEXT,
    PRIMARY KEY (entry_id, target_id)
);
```

Dazu unverändert aus dem Vorgängerplan: `user`, `settings`, `runs`,
`actions`, `audit`.

Die Tabelle `targets` ersetzt die festen Quell- und Zielangaben des
Vorgängers. Vier Einträge sind der aktuelle Bestand, die Zahl ist nach
oben offen.

`entry_exclusions` hält nur die Ausnahmen. Ist für einen Eintrag nichts
eingetragen, gilt er für alle Ziele seines Typs — auch für solche, die
erst später angelegt werden. Beim Löschen eines Ziels verschwinden seine
Ausschlüsse mit, weil sie gegenstandslos werden.

Zwei Arten, ein Ziel zu übergehen, und sie bedeuten Verschiedenes:
`targets.enabled = 0` schaltet ein Ziel für **alle** Einträge ab, etwa
während einer Wartung. Ein Ausschluss betrifft nur den einen Eintrag.
Beides muss in der Oberfläche unterscheidbar sein.

---

## 4. Zieladapter

Eine gemeinsame Schnittstelle, zwei Umsetzungen. Jeder Adapter kann
lesen, anlegen, ändern, löschen — und meldet für den Abgleich einen
normalisierten Zustand zurück.

### 4.1 NPM

Basis `http://<host>:81`.

| Zweck | Aufruf |
|---|---|
| Anmelden | `POST /api/tokens` mit `{"identity","secret"}` |
| Hosts lesen | `GET /api/nginx/proxy-hosts` |
| Anlegen | `POST /api/nginx/proxy-hosts` |
| Ändern | `PUT /api/nginx/proxy-hosts/{id}` |
| Löschen | `DELETE /api/nginx/proxy-hosts/{id}` |
| Zertifikate | `GET /api/nginx/certificates` |

Token gilt 24 Stunden, wird im Speicher gehalten, bei 401 sofort erneuert
und niemals persistiert.

`access_list_id` wird in Version 1 auf `0` gesetzt; hat ein bestehender
Host einen anderen Wert, wird das beim Import protokolliert.

**Vor dem Schreiben von Code:** Einen Proxy Host in der Oberfläche
anlegen, per `GET` abrufen und die echte Objektstruktur als Beispieldatei
ins Repository legen. Die API ist offiziell schlecht dokumentiert; diese
Antwort ist die Referenz, nicht die Vermutung.

### 4.2 Pi-hole v6

Basis `http://<host>`.

| Zweck | Aufruf |
|---|---|
| Anmelden | `POST /api/auth` mit dem Web-Passwort, liefert SID und CSRF |
| Records lesen | `GET /api/config/dns/hosts` |
| Anlegen | `PUT /api/config/dns/hosts/{ip%20name}` |
| Löschen | `DELETE /api/config/dns/hosts/{ip%20name}` |

Der Wert steht URL-kodiert im Pfad, es gibt keinen Body. Die Aufrufe sind
idempotent. SID und CSRF gehen als Header `X-FTL-SID` und `X-FTL-CSRF`
mit.

**Ein Record hat keine ID.** Er *ist* die Zeichenkette `ip name`. Eine
Änderung ist deshalb immer Löschen plus Anlegen — in dieser Reihenfolge,
und beides im selben Schritt protokolliert.

**Das Wildcard bleibt außen vor.** Es steht in `misc.dnsmasq_lines` und
wird von Homelab Hub nicht angefasst. Es ändert sich nie, und ein
versehentliches Überschreiben würde die gesamte interne Namensauflösung
lahmlegen.

---

## 5. Abgleichlauf

```
1. Einträge und Ziele laden
2. Für jedes aktive Ziel:
   a. Ist-Zustand lesen
   b. Sollzustand für dieses Ziel bestimmen
      - NPM      → alle aktiven 'service'-Einträge
      - Pi-hole  → alle aktiven 'host'-Einträge plus 'service' mit
                   explicit_dns
      - abzüglich der Einträge mit Ausschluss für genau dieses Ziel
   c. Bei NPM: Zertifikatszuordnung aufbauen
   d. Abweichungen ermitteln, nur für Objekte aus 'mappings'
   e. Anlegen, ändern, löschen
   f. 'mappings' fortschreiben
   g. Nicht verwaltete Objekte als Hinweis protokollieren
3. Ergebnis je Ziel und gesamt als Lauf ablegen
```

**Was wann passiert:**

| Situation | Reaktion |
|---|---|
| Eintrag aktiv, kein Mapping | anlegen, Mapping schreiben |
| Mapping vorhanden, Objekt fehlt am Ziel | neu anlegen, Mapping ersetzen |
| Objekt vorhanden, weicht ab | ändern |
| Objekt vorhanden, identisch | überspringen |
| Eintrag deaktiviert oder gelöscht | Objekt am Ziel entfernen, Mapping löschen |
| Ausschluss neu gesetzt, Mapping vorhanden | Objekt an diesem Ziel entfernen, Mapping löschen |
| Ausschluss aufgehoben | Objekt anlegen, Mapping schreiben |
| Neues Ziel angelegt | alle nicht ausgeschlossenen Einträge dort anlegen |
| Objekt am Ziel ohne Mapping | unangetastet lassen, melden |

**Schutzmechanismen:**

- Überlappende Läufe werden verhindert
- Ein Lauf, der mehr als einen einstellbaren Anteil aller Mappings
  löschen würde (Vorgabe: die Hälfte), bricht ab und meldet einen Fehler. Das fängt den Fall ab, dass eine
  beschädigte oder frisch aufgesetzte Datenbank die Zielsysteme leerräumt
- Ein Ziel, das beim Lesen scheitert, wird übersprungen und nicht
  beschrieben

---

## 6. Übernahme bestehender Einträge

Ohne diesen Schritt müsstest du alles abtippen. Ein eigener Ablauf,
getrennt vom normalen Lauf:

1. Eine NPM-Instanz und eine Pi-hole-Instanz lesen
2. Gefundene Objekte als Vorschläge anzeigen, mit erkanntem Typ
3. Auswahl durch den Benutzer, Name und Werte änderbar
4. Übernommene Objekte werden zu Einträgen, und für **alle** Ziele wird
   ein Mapping angelegt, sofern dort ein gleichnamiges Objekt existiert

Punkt 4 ist der heikle: Die Übernahme muss die Entsprechungen auf den
jeweils anderen Instanzen mitfinden, sonst legt der erste Lauf Duplikate
an. Abgleich über den Namen, bei NPM über die sortierten `domain_names`.

Die Übernahme läuft ausdrücklich nur auf Anforderung, nicht automatisch.

**Einstellungen mitlesen und abgleichen.** Bei NPM werden neben Ziel,
Port und Schema auch die Proxy-Host-Einstellungen übernommen (SSL
erzwingen, HSTS, HTTP/2, Exploits blocken, Websockets, erweiterte
Konfiguration; ein Zertifikat nur dann als `certificate_domain`, wenn die
automatische Zuordnung nach Namen ein anderes wählen würde). Für Einträge,
die es hier *und* auf dem Ziel gibt, zeigt die Seite die Abweichungen als
Soll (Homelab Hub) → Ist (Ziel). Angehakte Zeilen übernehmen die Werte des
Ziels in den Eintrag — die Gegenrichtung zum Lauf, ebenfalls nur per
Klick. Das Ziel wird dafür neu gelesen, nicht den Formularwerten
vertraut; fremde Optionen (Kuma-, Docker-Verknüpfungen) bleiben erhalten.

**Prüfung beim Anlegen und auf Anforderung.** Nach dem Anlegen eines
Eintrags und über „Auf Zielen prüfen“ am Eintrag (`/entries/{id}/check`)
wird nur lesend gesucht, ob der Name auf einem aktiven, zuständigen Ziel
schon existiert (NPM: auch zusätzliche Domains eines Proxy Hosts; Pi-hole:
jeder Record mit dem Namen). Gefunden wird angezeigt mit Abweichungen
(Soll → Ist) und ob ein anderer Eintrag das Objekt schon verwaltet. Dann
„Verknüpfen“ (die Werte des Eintrags gelten, der nächste Lauf gleicht das
Ziel an) oder „Werte übernehmen“ (der Eintrag holt die Werte des Ziels).
Objekte, die ein anderer Eintrag verwaltet, lassen sich nicht verknüpfen.

**Fremdbestand („Nicht im Hub“, `/unmanaged`).** Zeigt je Ziel live, was
dort liegt, aber weder in einem Mapping steht noch den Namen eines Eintrags
trägt. Trägt ein unverknüpftes Objekt einen Eintragsnamen, wird es nicht
zum Löschen angeboten, sondern verweist auf die Prüfung am Eintrag. Löschen
nur ausdrücklich (Auswahl + Bestätigung); jedes Objekt wird vor dem Löschen
neu gelesen und übersprungen, wenn es inzwischen verwaltet wird. Das
Protokoll (`fremdobjekt_geloescht`) hält Name und Werte fest. Pi-hole-
Wildcards in `dnsmasq_lines` bleiben wie überall außen vor.

---

## 7. Authentifizierung

Unverändert aus dem Vorgängerplan:

- Genau ein Benutzer, beim Erststart `admin` mit zufälligem Passwort von
  mindestens 24 Zeichen
- Das Passwort geht **einmalig** als abgesetzter Block nach stdout und
  niemals in die Datenbank
- Argon2id über `argon2-cffi`, Mindestlänge 12 Zeichen beim Ändern
- Signiertes Cookie, `HttpOnly`, `SameSite=Lax`, Schlüssel aus
  `SECRET_KEY`, 7 Tage Laufzeit
- Passwortwechsel macht alle Sitzungen ungültig
- Sperre nach fünf Fehlversuchen pro IP für fünf Minuten, gleiche
  Antwortzeit bei falschem Benutzer und falschem Passwort
- `python -m app.reset_password` als Notausgang im Container

Alles außer `/login` und `/healthz` erfordert eine gültige Sitzung.

---

## 8. Weboberfläche

**`/` — Übersicht**
Alle Einträge als Tabelle, nach Typ und Ziel filterbar. Je Eintrag eine
Statusspalte, die zeigt, ob er auf allen zuständigen Zielen vorhanden und
aktuell ist — bei mehreren Zielen als kompakte Punktreihe, eine Position
je Ziel, mit Zustand als Farbe: vorhanden, abweichend, fehlt,
ausgeschlossen. Knopf „Jetzt abgleichen".

**`/entries/new` und `/entries/{id}`**
Formular je nach Typ. Validierung: Der Name muss innerhalb der in den
Einstellungen hinterlegten Zone liegen — ist dort nichts gesetzt, entfällt
die Prüfung. Er darf nicht doppelt vergeben sein, und ein Name kann nicht
gleichzeitig Dienst und Maschine sein.

Darunter der Bereich **Ziele**: eine Liste aller Ziele passenden Typs,
alle angehakt. Abhaken erzeugt einen Ausschluss, optional mit
Begründung. Bei einem neuen Eintrag sind ausnahmslos alle angehakt.

Wird alles abgehakt, erscheint eine Warnung — der Eintrag wäre dann
nirgends wirksam. Gespeichert wird es trotzdem, das kann gewollt sein.

**`/targets`**
Die Zielsysteme mit Typ, Adresse, Zugangsdaten und Erreichbarkeitsprüfung
ohne Speichern. Passwortfelder leer mit Platzhalter, leer heißt
unverändert. Beliebig viele, anlegbar und löschbar.

Je Ziel wird angezeigt, wie viele Einträge dort wirksam sind und wie
viele ausgeschlossen. Beim Anlegen eines Ziels ein deutlicher Hinweis,
dass es beim nächsten Lauf sofort alle nicht ausgeschlossenen Einträge
erhält — mit der Möglichkeit, gleich einen Trockenlauf gegen dieses eine
Ziel zu starten.

Das Löschen eines Ziels entfernt die dort angelegten Objekte **nicht**.
Sie bleiben verwaist zurück. Das gehört deutlich dabeigeschrieben, samt
Empfehlung, das Ziel vorher zu leeren.

**`/runs`**
Historie mit Zeit, Auslöser, Status und Zählern, je Lauf aufklappbar bis
auf die einzelne Aktion. Automatisches Neuladen, solange ein Lauf aktiv
ist.

**`/audit`**
Chronologisches Protokoll, filterbar nach Kategorie und Zeitraum.

**`/settings`**

| Einstellung | Bedeutung |
|---|---|
| Verwaltete Zone | Unter welchem Suffix Namen liegen dürfen. Leer heißt: keine Einschränkung |
| Ebene für Maschinen | Optionales Präfix für Einträge vom Typ `host` |
| Standardschema und -port | Vorbelegung für neue Dienste |
| Sync-Intervall | in Minuten |
| Zeitplan aktiv | |
| Trockenlauf | Vorgabe: an |
| Aufbewahrung Läufe | in Tagen |
| Aufbewahrung Protokoll | in Tagen |
| Abbruchschwelle | Anteil der Mappings, ab dem ein Lauf abbricht |

Eigener Bereich „Zugang" für Benutzername und Passwort, beides nur mit
Eingabe des aktuellen Passworts.

Jede Einstellung hat eine sinnvolle Vorgabe. Keine davon muss gesetzt
sein, damit die Anwendung startet — außer den Zielen, ohne die es nichts
zu tun gibt.

Gestaltung schlicht, eine CSS-Datei, dunkles Standardschema, auf dem
Handy lesbar. Kein Frontend-Framework.

Auf der Übersicht steht sichtbar, dass Homelab Hub die Wahrheit hält und
direkte Änderungen in NPM überschrieben werden.

---

## 9. Protokollierung

Jedes Ereignis geht in `audit` **und** nach stdout.

| Kategorie | Ereignisse |
|---|---|
| `auth` | Anmeldung erfolgreich und fehlgeschlagen, Abmeldung, IP gesperrt, Passwort und Benutzername geändert, Passwort zurückgesetzt |
| `entries` | Eintrag angelegt, geändert, gelöscht, aktiviert, deaktiviert, Ausschluss gesetzt oder aufgehoben — jeweils mit altem und neuem Wert |
| `targets` | Ziel angelegt, geändert, gelöscht, aktiviert, deaktiviert, Erreichbarkeitsprüfung |
| `settings` | Jede geänderte Einstellung einzeln |
| `sync` | Lauf gestartet und beendet mit Auslöser und Ergebnis, jede Aktion je Ziel, jeder Abbruch mit Grund, jedes nicht verwaltete Objekt |
| `system` | Start, Erstinitialisierung, Aufräumen, Scheduler-Änderungen |

**Passwörter, Hashes, Tokens, SIDs und der `SECRET_KEY` dürfen an keiner
Stelle auftauchen** — auch nicht als alter Wert bei einer Änderung. Für
solche Felder wird nur festgehalten, *dass* sie geändert wurden. Der
Maskierungsfilter gehört von Anfang an hinein und wird getestet.

Einzige Ausnahme: das Erststart-Passwort auf stdout.

---

## 10. Technische Basis

| Bereich | Wahl |
|---|---|
| Sprache | Python 3.12 |
| Web | FastAPI |
| Templates | Jinja2 |
| Datenhaltung | SQLite unter `/data` |
| Scheduler | APScheduler |
| HTTP-Client | httpx |
| Hashing | argon2-cffi |

---

## 11. Repository

```
homelab-hub/
├── app/
│   ├── main.py             FastAPI, Routen
│   ├── auth.py             Benutzer, Sitzungen, Sperrlogik
│   ├── audit.py            Protokollierung mit Maskierung
│   ├── models.py           SQLite-Zugriff
│   ├── settings.py         Einstellungen, Ver- und Entschlüsselung
│   ├── scheduler.py        Zeitplan
│   ├── reconcile.py        Abgleichlauf
│   ├── adopt.py            Übernahme bestehender Einträge
│   ├── targets/
│   │   ├── base.py         gemeinsame Schnittstelle
│   │   ├── npm.py
│   │   └── pihole.py
│   ├── templates/
│   └── static/
├── tests/
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .gitlab-ci.yml
└── README.md
```

---

## 12. Container

```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ ./app/
RUN useradd -u 1000 -m app && chown -R app:app /app
USER app
VOLUME /data
EXPOSE 8080
HEALTHCHECK CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz')"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
```

```yaml
services:
  homelab-hub:
    image: <registry>/<pfad>/homelab-hub:latest
    restart: unless-stopped
    ports:
      - "${BIND_ADDRESS}:${PORT}:8080"
    volumes:
      - ./data:/data
    environment:
      - TZ=${TZ}
      - SECRET_KEY=${SECRET_KEY}
      - LOG_LEVEL=${LOG_LEVEL}
```

Die zugehörige `.env.example`:

```
# Auf welcher Adresse die Oberfläche erreichbar ist.
# 127.0.0.1 nur lokal, eine konkrete IP im LAN, 0.0.0.0 überall.
BIND_ADDRESS=127.0.0.1
PORT=8080

TZ=UTC
LOG_LEVEL=INFO

# Pflicht. Erzeugen mit: openssl rand -hex 32
SECRET_KEY=
```

Alles Weitere — Ziele, Zugangsdaten, Zone, Intervall — wird nach dem
ersten Start in der Oberfläche eingerichtet, nicht über
Umgebungsvariablen. So gibt es genau einen Ort für Konfiguration und
keine Frage, was gewinnt.

`SECRET_KEY` ist Pflicht: Ohne ihn sind nach einem Neustart alle
Sitzungen ungültig und die verschlüsselten Zugangsdaten unlesbar.

Das `data`-Verzeichnis muss UID 1000 gehören, sonst wiederholt sich das
Rechteproblem aus dem ddns-updater-Aufbau.

Laufort ist offen — anders als der Vorgänger muss Homelab Hub nicht auf einer
bestimmten Instanz liegen. Ein eigener kleiner LXC wäre sauber, weil das
Werkzeug dann nicht ausfällt, wenn eine der Proxy-Maschinen weg ist.

---

## 13. Tests

Der Abgleich ist der Teil, der stillschweigend Schaden anrichten kann.
Er gehört getestet, die Oberfläche nicht zwingend.

- Abgleich: fehlend, abweichend, identisch, gelöscht, deaktiviert
- Ausschluss: gesetzt entfernt am betroffenen Ziel, lässt andere in Ruhe;
  aufgehoben legt wieder an
- Ein neu angelegtes Ziel erhält alle nicht ausgeschlossenen Einträge
- Ein Eintrag ohne Ausschlüsse gilt für alle Ziele passenden Typs,
  unabhängig von deren Anzahl
- Nicht verwaltete Objekte bleiben unangetastet
- Abbruch, wenn mehr als die Hälfte der Mappings gelöscht würde
- Ein nicht erreichbares Ziel blockiert die anderen nicht, Status
  `partial`
- Zertifikatszuordnung: Treffer, kein Treffer, mehrere Kandidaten
- Pi-hole-Änderung als Löschen-plus-Anlegen, Reihenfolge stimmt
- Trockenlauf setzt keinen schreibenden Aufruf ab
- Token- und SID-Erneuerung nach Ablauf
- Erststart erzeugt genau einen Benutzer, zweiter Start keinen weiteren
- Maskierung: kein Geheimnis in `audit` oder stdout
- Übernahme findet Entsprechungen auf allen Zielen und erzeugt keine
  Duplikate
- Ein leerer Start ohne jede Konfiguration führt zu einer bedienbaren
  Oberfläche, nicht zu einem Absturz
- Kein Test und kein Standardwert enthält eine reale Adresse oder Zone

Beide Ziel-APIs werden mit gespeicherten Antworten nachgebildet. Ein
Durchlauf gegen Wegwerf-Instanzen vor dem Echteinsatz bleibt trotzdem
sinnvoll.

---

## 14. Umsetzung in Schritten

**Schritt 1 — APIs erkunden**
Objektstruktur eines Proxy Hosts, eines Zertifikats und der
Pi-hole-Records aus den laufenden Instanzen holen, als Beispieldateien
ablegen.
in der Datei findings npm api ist die API für NPM beschreiben aus einem vorherigen projekt.
*Fertig, wenn:* Die Pflichtfelder für `POST` bei NPM sind bekannt und die
Pi-hole-Anmeldung ist nachvollzogen.


**Schritt 2 — Adapter**
Gemeinsame Schnittstelle, NPM- und Pi-hole-Umsetzung, Sitzungsverwaltung,
Zeitüberschreitungen, verständliche Fehler.
*Fertig, wenn:* Ein Skript listet den Ist-Zustand aller vier Ziele auf.

**Schritt 3 — Datenmodell und Abgleich**
Einträge, Ziele, Ausschlüsse, Mappings, Abgleichlogik,
Schutzmechanismen, Trockenlauf. Ohne Web. Die Logik wird von Anfang an
für N Ziele geschrieben, nicht für zwei plus zwei.
*Fertig, wenn:* Die Tests aus Abschnitt 13 laufen durch.

**Schritt 4 — Persistenz und Protokoll**
SQLite, Verschlüsselung der Zugangsdaten, Läufe, Aktionen, `audit` mit
Maskierung, Aufräumen.
*Fertig, wenn:* Ein Lauf über die Kommandozeile landet vollständig in der
Datenbank.

**Schritt 5 — Authentifizierung**
Benutzertabelle, Erststart mit Zufallspasswort, Argon2id, Sitzungen,
Sperrlogik.
*Fertig, wenn:* Der erste Start gibt ein Passwort aus, ein zweiter
erzeugt keinen neuen Benutzer.

**Schritt 6 — Weboberfläche**
Die Seiten aus Abschnitt 8 hinter der Anmeldung.
*Fertig, wenn:* Ein Eintrag lässt sich anlegen und abgleichen, jede
Änderung steht im Protokoll.

**Schritt 7 — Übernahme**
Der Ablauf aus Abschnitt 6 mit Auswahlmaske.
*Fertig, wenn:* Der bestehende Bestand ist übernommen und ein
anschließender Lauf meldet keine Änderungen.

**Schritt 8 — Zeitplan**
Intervall zur Laufzeit änderbar, Schutz gegen Überlappung.
*Fertig, wenn:* Eine Intervalländerung greift ohne Neustart.

**Schritt 9 — Container und CI**
Dockerfile, Compose, GitLab-Pipeline mit Test- und Build-Stufe, Push in
die Registry.
*Fertig, wenn:* Ein Push auf `main` erzeugt ein lauffähiges Image.

**Schritt 10 — Erstbetrieb**
Ausrollen, Zone und Ziele in der Oberfläche eintragen, Bestand
übernehmen, im Trockenlauf beobachten, Ergebnis mit den Oberflächen der
Zielsysteme abgleichen, erst dann scharf schalten.

Dieser Schritt ist zugleich die Probe auf Abschnitt 2.1: Wenn dabei
irgendwo eine Adresse im Code geändert werden muss, ist etwas
fest verdrahtet geblieben.

Die Schritte 7 und 10 hängen zusammen: Ohne saubere Übernahme legt der
erste echte Lauf Duplikate an. Dieser Punkt verdient beim Testen die
meiste Aufmerksamkeit.

---

## 15. Ausdrücklich nicht in Version 1

- Redirection Hosts, Streams, 404 Hosts
- Access Lists
- CNAME-Records in Pi-hole
- Verwaltung des Wildcards
- Mehrere Benutzer, Rollen, Zwei-Faktor-Anmeldung
- Öffentliche DNS-Einträge bei Cloudflare
- Benachrichtigungen bei Fehlern

Der letzte Punkt ist der erste Kandidat für Version 2. Eine Fehlermeldung,
die niemand sieht, hilft am Tag des Ausfalls nicht.

Der vorletzte ist der interessanteste Ausbauschritt: Dieselbe Architektur
mit einem dritten Adapter würde auch die öffentlichen Namen abdecken.

---

## 16. Veröffentlichung

**Zuerst intern** im GitLab, Image in der dortigen Registry.

**Später auf GitHub.** Vorher:

- Den gesamten Git-Verlauf auf Adressen, Zugangsdaten und Schlüssel
  prüfen, nicht nur den aktuellen Stand. Bei konsequenter Umsetzung von
  Abschnitt 2.1 sollte dabei nichts zu finden sein — genau deshalb lohnt
  der Blick
- README mit Zweck, Aufbau, Einschränkungen und dem Hinweis auf das
  Erststart-Passwort im Log
- Lizenz festlegen
- GitHub Actions statt GitLab CI, Image nach ghcr.io

---

## 17. Phase 2 — Bestandsübernahme aus Proxmox und UniFi

### 17.1 Zweck und Abgrenzung

Zwei weitere APIs liefern Namensvorschläge für neue Einträge — anders als
NPM und Pi-hole aber nicht als Ziel, in das geschrieben wird, sondern als
**Quelle**, aus der gelesen wird:

- **Proxmox VE**: beliebig viele Proxmox-Hosts, je mit ihren LXC-Containern
  und VMs.
- **UniFi**: eine oder mehrere Controller-Instanzen mit ihren verbundenen
  Clients.

Für beide gilt ausdrücklich: **kein automatischer Abgleich.** Es gibt
keinen wiederkehrenden Lauf, kein Mapping, keine Abweichungserkennung.
Nur eine Liste, ein „Aktualisieren“-Knopf, der live neu abfragt, und ein
Übernehmen-Knopf je Zeile, der aus einem Vorschlag einen normalen
`host`-Eintrag macht. Ab dem Zeitpunkt der Übernahme läuft der Eintrag
wie jeder andere durch den normalen Abgleich (Abschnitt 5) — die Quelle
weiß danach nichts mehr davon.

Weil das eine grundlegend andere Rolle ist als die Zieladapter aus
Abschnitt 4, bekommen Quellen eine **eigene Tabelle** (`sources`, nicht
`targets`) und eine **eigene, einfachere Schnittstelle**
(`SourceAdapter`, nur lesend). Eine Quelle taucht im Abgleichlauf an
keiner Stelle auf — Verwechslungsgefahr mit den Schreibzielen ist damit
architektonisch ausgeschlossen, nicht nur durch Disziplin im Code.

### 17.2 Datenmodell

```sql
CREATE TABLE sources (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,              -- 'proxmox' | 'unifi'
    label TEXT NOT NULL,
    url TEXT NOT NULL,
    username TEXT,
    secret TEXT NOT NULL,            -- verschlüsselt, wie bei targets
    verify_tls INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
```

`verify_tls` existiert bei `targets` nicht und wäre dort auch fehl am
Platz — NPM und Pi-hole laufen üblicherweise über gültige oder gar keine
TLS-Verbindung. Proxmox- und UniFi-Oberflächen laufen in der Praxis fast
immer mit selbstsigniertem Zertifikat auf der eigenen Management-IP.
Vorgabe ist deshalb bewusst **aus** (Zertifikat wird nicht geprüft) —
mit der Möglichkeit, es pro Quelle einzuschalten, wenn doch ein gültiges
Zertifikat vorliegt.

### 17.3 Zieladapter für Quellen

```
app/sources/
├── base.py     SourceAdapter: test_connection(), list_candidates()
├── proxmox.py
└── unifi.py
```

`list_candidates()` liefert je Quelle eine flache Liste normalisierter
Vorschläge:

```python
{
    "name": str,            # vorgeschlagener Name, unqualifiziert
    "ip": str | None,       # leer, wenn nicht ermittelbar
    "mac": str | None,
    "note": str,            # Herkunft, für die Notiz des Eintrags
    "group": str,           # Node (Proxmox) bzw. Site (UniFi), für die Gliederung
    "status": str,          # z.B. "running"/"stopped", "kabelgebunden"/"WLAN"
}
```

**Proxmox** (API-Token-Authentifizierung, `Authorization: PVEAPIToken=user@realm!tokenid=secret`
— keine Ticket-/CSRF-Logik nötig, weil nur gelesen wird):

| Zweck | Aufruf |
|---|---|
| Erreichbarkeit | `GET /api2/json/version` |
| Nodes | `GET /api2/json/nodes` |
| LXC je Node | `GET /api2/json/nodes/{node}/lxc` |
| LXC-Netzwerk (läuft) | `GET /api2/json/nodes/{node}/lxc/{vmid}/interfaces` |
| LXC-Netzwerk (Fallback) | `GET /api2/json/nodes/{node}/lxc/{vmid}/config`, Feld `net0` parsen |
| VMs je Node | `GET /api2/json/nodes/{node}/qemu` |
| VM-Netzwerk | `GET /api2/json/nodes/{node}/qemu/{vmid}/agent/network-get-interfaces` |

Bei VMs liefert nur der QEMU-Guest-Agent eine IP — ist er nicht
installiert oder nicht gestartet, bleibt `ip` leer und die IP muss von
Hand nachgetragen werden. Das ist kein Fehler, sondern der erwartete
Fall bei vielen VMs, deshalb kein Abbruch, keine Fehlermeldung, nur ein
leeres Feld. Bei LXC ist die IP dagegen fast immer ermittelbar (laufend
über `interfaces`, gestoppt über die statische Konfiguration in
`net0`).

**UniFi** — bewusst die **offizielle, lokale Network-Integration-API**
(`/proxy/network/integration/v1/...`), nicht die interne, undokumentierte
Session-API der Web-Oberfläche (`/api/auth/login` + Cookie), die zuerst
implementiert und über Nutzer-Feedback korrigiert wurde. Authentifizierung
über einen API-Key im Header `X-API-KEY` — kein Login, kein Cookie, kein
CSRF, und kein Ubiquiti-Cloud-Konto nötig (passt zu Homelab Hub, das ohne
Internetzugriff funktionieren muss). Voraussetzung: ein UniFi-OS-Gerät
(UDM, UDM Pro, Cloud Gateway, …) mit Network-Anwendung ab Version 8, Key
erzeugt unter Einstellungen → Control-Plane → Integrationen.

| Zweck | Aufruf |
|---|---|
| Sites ermitteln | `GET /proxy/network/integration/v1/sites` |
| Clients je Site | `GET /proxy/network/integration/v1/sites/{id}/clients` |

Beide Aufrufe sind paginiert (`offset`/`limit`, Antwort mit `data` und
`totalCount`) und werden vollständig durchlaufen.

**Ausdrücklich unverifiziert:** Anders als bei NPM (siehe
`findings npm api.md`, gegen eine echte Instanz geprüft) lag für UniFi
keine Probe-Instanz vor. Die Feldnamen der Client-Objekte
(`macAddress`/`ipAddress`/`name` u.ä.) sind nach bestem Wissen benannt,
die Auslese ist deshalb bewusst tolerant gegenüber Namensvarianten.
Weicht die tatsächliche Antwort ab, genügt ein kurzer Blick in die
echte JSON-Antwort von `/sites/{id}/clients`, um es gezielt zu
korrigieren — wie schon beim Proxmox-Rechteproblem.

Gelesen werden alle von der API gelieferten Clients der jeweiligen
Site — die Integration-API führt ohnehin nur aktuell verbundene bzw.
ihr bekannte Geräte, nicht die undokumentierte volle Historie der
internen API.

**Erkennung „bereits übernommen“.** Nicht über den Namen — der ändert sich.
Beim Übernehmen speichert der Host-Eintrag in `entries.options` die Quelle
(`source_id`) und eine stabile Kennung innerhalb dieser Quelle
(`source_ref`): bei Proxmox die VM-/CT-ID, bei UniFi die MAC. Die Liste
erkennt Einträge an diesem Paar, auch nach Umbenennung auf einer Seite.
Der Name gilt nur ersatzweise für ältere Einträge ohne Verknüpfung; wird ein
solcher gefunden, trägt die Liste die Kennung nach (Protokoll
`eintrag_mit_quelle_verknuepft`). Einträge, die schon einer Quelle
zugeordnet sind, werden nie über den Namen zugeordnet.

### 17.4 Weboberfläche

**`/sources/proxmox`** und **`/sources/unifi`** — getrennte Listen statt
einer gemeinsamen, über ein eigenes Untermenü erreichbar (Navigation
„Quellen“ → Proxmox / UniFi). Je Liste: Bezeichnung, Adresse, aktiv,
TLS-Prüfung, Anlegen (mit fest vorgegebener Art), Bearbeiten, Löschen,
Erreichbarkeitsprüfung. `/sources` allein leitet auf `/sources/proxmox`
weiter.

**`/sources/{id}/browse`** — die eigentliche Durchsuchen-Seite. Fragt
bei jedem Aufruf live bei der Quelle an (kein Zwischenspeichern, kein
Hintergrund-Abgleich) und zeigt das Ergebnis gruppiert nach Node bzw.
Site. Je Vorschlag eine Zeile mit Name, IP, MAC, Status.

**Übernahme ist zweistufig, kein Ein-Klick-Anlegen:** Der „Übernehmen“-
Knopf legt nichts an, sondern führt zum vorausgefüllten
Eintrags-Formular (Name inklusive verwalteter Zone und Ebene für
Maschinen aus den Einstellungen, IP, Notiz mit Herkunft) — angelegt wird
erst, wenn dort tatsächlich „Speichern“ gedrückt wird. So bleibt Raum,
Namen oder Adresse vor dem Anlegen noch zu korrigieren, und ein
versehentlicher Klick erzeugt nichts.

**Bereits übernommene Objekte werden erkannt und ausgeblendet:** Existiert
bereits ein Eintrag mit dem (aus Vorschlag, Zone und Ebene
zusammengesetzten) Namen, erscheint statt „Übernehmen“ ein Verweis
„bereits übernommen“ auf den bestehenden Eintrag — der Vorschlag lässt
sich dann nicht ein zweites Mal übernehmen. Die Prüfung läuft bei jedem
Aufruf neu gegen die Datenbank, nicht gegen einen zwischengespeicherten
Stand.

Ein „Aktualisieren“-Knopf lädt die Seite (und damit die Live-Abfrage) neu.

### 17.5 Protokollierung

Neue Kategorie `sources`: Quelle angelegt/geändert/gelöscht,
Erreichbarkeitsprüfung, Übernahme (mit Herkunft: Quelle, Node/Site).

### 17.6 Ausdrücklich nicht in Phase 2

- Kein automatischer Abgleich, keine Abweichungserkennung, kein Mapping
- Kein Schreibzugriff auf Proxmox oder UniFi
- Keine Übernahme als `service`-Eintrag (Proxmox-Gäste und
  UniFi-Clients sind Maschinen, keine Dienste hinter dem Reverse Proxy —
  wer daraus einen Dienst machen will, legt danach von Hand einen
  zweiten, `service`-Eintrag an)

---

## 18. Phase 2 — Linux Update Dashboard

### 18.1 Zweck und Abgrenzung

Eine dritte Rolle, neben Zieladapter (Abschnitt 4, automatischer
Abgleich) und Quelladapter (Abschnitt 17, reine Anzeige): die Integration
mit dem [Linux Update Dashboard](https://github.com/TheDuffman85/linux-update-dashboard)
**schreibt** dorthin, aber nur auf Anforderung, nie automatisch. Für
jeden eigenen `host`-Eintrag prüft Homelab Hub bei Aufruf der
Vergleichsseite, ob dort bereits ein System unter dem Hostnamen oder der
IP-Adresse existiert:

| Zustand im Dashboard | Angebot |
|---|---|
| Weder Domainname noch IP angelegt | „Anlegen“ |
| Bereits mit der IP angelegt | „Auf Domainnamen umstellen“ |
| Bereits mit dem Domainnamen angelegt | nichts — schon im Zielzustand |

Es gibt keinen Hintergrundlauf, kein Mapping, keine Speicherung — die
Prüfung läuft bei jedem Aufruf neu gegen die aktuelle Liste der dortigen
Systeme.

### 18.2 Datenmodell

```sql
CREATE TABLE dashboards (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,              -- 'linux_update_dashboard'
    label TEXT NOT NULL,
    url TEXT NOT NULL,
    username TEXT NOT NULL,
    secret TEXT NOT NULL,            -- Passwort, verschlüsselt
    verify_tls INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
```

Eigene Tabelle statt Wiederverwendung von `targets` oder `sources`, aus
demselben Grund wie bei Quellen: Diese Rolle darf architektonisch nicht
in den Abgleichlauf geraten können.

### 18.3 Authentifizierung — zwingend per Sitzung, nicht per API-Token

Nach Prüfung des Quellcodes des Projekts (`server/routes/systems.ts`,
`server/routes/auth.ts`, `server/middleware/csrf.ts`,
`server/services/system-service.ts` — nicht nur der API.md-Tabelle):

- `POST /api/systems` und `PUT /api/systems/:id` lehnen Bearer-Token-
  Anfragen ausdrücklich mit 403 ab (`"API tokens cannot configure SSH
  connections"`). Anlegen und Ändern eines Systems ist nur mit einer per
  Sitzungscookie angemeldeten Anfrage möglich.
- Die Anmeldung (`POST /api/auth/login`) verlangt zusätzlich ein
  Double-Submit-CSRF-Token: Cookie `ludash_csrf`, das zunächst per GET
  (z. B. `/api/health`) geholt werden muss, im Header `X-CSRF-Token`
  gespiegelt an jeden schreibenden Aufruf.
- Hat das verwendete Konto TOTP aktiviert, schlägt die Anmeldung fehl
  (`"Authenticator code required"`) — kein automatisierter zweiter
  Faktor möglich. Für Homelab Hub ist ein Konto ohne TOTP vorgesehen.

### 18.4 Anlegen und Umstellen

`POST /api/systems` und `PUT /api/systems/:id` verlangen zwingend `name`,
`hostname` und `credentialId` — letztere ist eine im Dashboard bereits
hinterlegte SSH-Zugangsdaten-Referenz (`GET /api/credentials`).
Homelab Hub verwaltet keine SSH-Zugangsdaten und kann nicht wissen, welche
zu welcher Maschine passt — deshalb ist „Anlegen“ zweistufig: ein Klick
öffnet eine Auswahl der dort hinterlegten Referenzen plus Port (Vorgabe
22), erst danach wird tatsächlich angelegt.

„Auf Domainnamen umstellen“ dagegen ist ein einzelner Klick: Name, Port,
Credential und Host-Key-Prüfung des bestehenden Systems werden dafür
zuerst per `GET /api/systems/:id` gelesen und unverändert zusammen mit
dem neuen Hostnamen zurückgeschickt — laut Quellcode werden fehlende
optionale Felder bei einer Änderung nicht zurückgesetzt, `port` bekommt
ohne Angabe aber den Standardwert 22, deshalb wird er hier immer
explizit mitgeschickt.

### 18.5 Ausdrücklich unverifiziert

Anders als bei NPM (siehe `findings npm api.md`) lag für dieses Projekt
keine Probe-Instanz vor — die Umsetzung beruht auf einer Prüfung des
tatsächlichen Server-Quellcodes (Stand zum Zeitpunkt der Umsetzung), nicht
auf einem eigenen Test dagegen. Sollte sich das Format seither geändert
haben, genügt ein kurzer Hinweis mit der tatsächlichen Fehlermeldung.

### 18.6 Protokollierung

Neue Kategorie `dashboards`: Verbindung angelegt/geändert/gelöscht,
Erreichbarkeitsprüfung, System angelegt, Hostname umgestellt.

---

## 19. Phase 2 — Termix

Dieselbe dritte Rolle wie beim Linux Update Dashboard (Abschnitt 18):
[Termix](https://github.com/Termix-SSH/Termix), ein selbst gehosteter
SSH-Verbindungsmanager, bekommt eine eigene, unabhängige Integration mit
identischem Ablauf — Vergleichsseite je eigenem `host`-Eintrag, „Anlegen“
mit Auswahl einer dort hinterlegten Zugangsdaten-Referenz, „Auf
Domainnamen umstellen“ per einzelnem Klick. Kein automatischer Abgleich,
keine Speicherung einer Zuordnung.

### 19.1 Datenmodell

```sql
CREATE TABLE termix_connections (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    url TEXT NOT NULL,
    secret TEXT NOT NULL,            -- API-Key, verschlüsselt
    verify_tls INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
```

Kein `username` nötig — anders als beim Update Dashboard reicht ein
einzelner API-Key.

### 19.2 Authentifizierung — per API-Key, nicht per Sitzung

Nach Prüfung des Quellcodes (`server/routes/host.ts`,
`server/utils/auth-manager.ts`, `server/routes/user-api-key-routes.ts`):
anders als beim Update Dashboard lehnt Termix Bearer-Token-Anfragen für
Anlegen/Ändern von Hosts **nicht** ab. Ein Key wird unter Settings → API
Keys erzeugt (`tmx_...`), geht als `Authorization: Bearer tmx_...` mit —
die Middleware erkennt das Präfix und prüft den Token direkt gegen die
gespeicherten (bcrypt-gehashten) Schlüssel, ohne Sitzung oder CSRF. Der
Key ist an einen Benutzer gebunden, der die Rechte `hosts.view`,
`hosts.create`, `hosts.edit` und `credentials.view` braucht.

### 19.3 Zugangsdaten per Referenz — aus demselben Grund wie beim Update Dashboard

`POST /host/db/host` akzeptiert zwar auch inline `username`/`password`,
aber der Quellcode zeigt eine pro Benutzer abgeleitete Verschlüsselung
(`DataCrypto.getUserDataKey`), die beim bloßen Auflisten vorhandener
Hosts leise **leer** bleibt, wenn dieser Schlüssel im Server-Prozess
nicht vorliegt — was nach einer reinen API-Key-Anmeldung ohne je
erfolgtes Passwort-Login der Fall sein kann. Um darauf nicht angewiesen
zu sein, verweist Homelab Hub beim Anlegen ausschließlich auf eine in
Termix bereits existierende Zugangsdaten-Referenz (`credentialId`, über
`GET /credentials` gelesen) statt selbst ein Passwort einzutragen.

Beim Anlegen wird als Adresse (`ip`-Feld) bewusst der **Domainname**
verwendet, nicht die rohe IP — das Feld akzeptiert beides, und der
Domainname übersteht eine spätere IP-Änderung, ohne dass der Termix-Host
angepasst werden müsste.

### 19.4 Ausdrücklich unverifiziert

Wie bei UniFi und dem Update Dashboard: beruht auf einer Prüfung des
tatsächlichen Server-Quellcodes, nicht auf einem Test gegen eine echte
Instanz. Liefert `GET /host/db/host` oder `GET /credentials` trotz
vorhandener Daten eine leere Liste, spricht das laut obigem
Verschlüsselungsmechanismus dafür, dass sich der verwendete Termix-
Benutzer seit dem letzten Server-Neustart noch nicht per Passwort
angemeldet hat — kein Homelab-Hub-Fehler, sondern (mutmaßlich) eine
Eigenschaft von Termix' Verschlüsselung. In diesem Fall kurz Bescheid
geben, dann lässt sich das gezielt nachprüfen.

### 19.5 Protokollierung

Neue Kategorie `termix`: Verbindung angelegt/geändert/gelöscht,
Erreichbarkeitsprüfung, Host angelegt, IP umgestellt.

---

## 20. Phase 2 — Dockhand, Update-Anzeige, Direktlink

Drei zusammenhängende Ergänzungen: eine weitere Integration
([Dockhand](https://github.com/Finsys/dockhand), ein selbst gehosteter
Docker-Manager für beliebig viele Docker-Hosts), sichtbare
Update-Hinweise auf Übersicht und Topologie (aus Dockhand für Dienste,
aus dem Update Dashboard für Maschinen), und ein Direktlink, um einen
Dienst aus der Übersicht heraus zu öffnen.

### 20.1 Dockhand — Rolle und Abgrenzung

Anders als Proxmox/UniFi (Abschnitt 17, reine Anzeige für `host`-Einträge)
liefert Dockhand Container, die als **`service`-Einträge** übernommen
werden — ein Container ist ein Dienst, keine Maschine. Dockhand selbst
verwaltet beliebig viele Docker-„Environments“ (eigene Docker-Hosts);
eine Homelab-Hub-Verbindung deckt damit potenziell mehrere Maschinen ab,
genau wie eine einzelne Proxmox-Verbindung mehrere Nodes.

**Warum eine eigene, manuell gesetzte Verknüpfung statt Namens-/IP-
Abgleich:** Ein Dockhand-„Environment“ trägt laut API zwar `host` und
`publicIp`, beide sind aber optional und bei Socket-basierten
Verbindungen (der Normalfall für den lokalen Docker-Host) schlicht
`null`. Ein automatischer Abgleich wie bei Proxmox/UniFi/Update-Dashboard
liefe damit oft ins Leere. Ein `host`-Eintrag bekommt deshalb ein
explizites Feld „Läuft Docker“ mit Auswahl von Dockhand-Verbindung **und**
Environment (gespeichert in `entries.options`, bisher nur für `service`
genutzt — wird dafür geöffnet). Container-zu-Dienst-Verknüpfungen
entstehen dagegen automatisch bei der Übernahme (Abschnitt 20.2) und
werden nicht nachträglich manuell an bestehende Dienste angeheftet — wer
das braucht, übernimmt neu.

### 20.2 API und Übernahme

Authentifizierung per Bearer-Token (`dh_...`, erzeugt in Dockhand unter
Settings → API Tokens — die Erzeugung selbst braucht eine Sitzung, die
Nutzung des fertigen Tokens nicht). Referenz ist die generierte
OpenAPI-Spezifikation des Projekts (`src/lib/openapi.generated.json`,
zur Build-Zeit erzeugt und mit committet — Stand zum Zeitpunkt der
Umsetzung), nicht eine echte Instanz.

| Zweck | Aufruf |
|---|---|
| Environments (Docker-Hosts) | `GET /api/environments` |
| Container je Environment | `GET /api/containers?env={id}&all=true` |
| Container-Details (Ports) | `GET /api/containers/{id}/inspect` (Standard-Docker-Inspect-Format, `NetworkSettings.Ports`) |
| Ausstehende Updates je Environment | `GET /api/containers/pending-updates?env={id}` |

Beim Durchsuchen wird für jeden Container das erste veröffentlichte
Portmapping aus `inspect` gelesen; fehlt eines, muss der Port beim
Übernehmen nachgetragen werden (wie schon bei Proxmox-VMs ohne
Guest-Agent). Die Übernahme legt einen `service`-Eintrag an und speichert
Dockhand-Verbindung, Environment- und Container-ID in `entries.options`
— das ist die Verknüpfung, über die später der Update-Status (20.3)
gefunden wird.

### 20.3 Update-Anzeige auf Übersicht und Topologie

Für jeden `service`-Eintrag mit Dockhand-Verknüpfung und jeden
`host`-Eintrag mit Update-Dashboard-Verknüpfung wird ein „Update
verfügbar“-Hinweis eingeblendet — auf der Übersicht als Badge in der
Tabelle, in der Topologie als zusätzlicher Ring/Marker am Knoten.

Für Dockhand kommt das aus `GET /api/containers/pending-updates`
(`hasImageUpdate` je Container), für das Update Dashboard bereits aus dem
ohnehin für den Vergleich gelesenen `GET /api/systems` (Feld
`updateCount`, laut Quellcode Teil der Standardantwort — kein
zusätzlicher Aufruf nötig).

**Bewusst zwischengespeichert, nicht live bei jedem Seitenaufruf:** Die
Übersicht ist die meistbesuchte Seite. Ein Live-Aufruf aller verknüpften
externen Systeme bei jedem Laden wäre langsam und bei einem
nicht erreichbaren System unzuverlässig. Der Update-Status wird deshalb
in einem kurzlebigen Zwischenspeicher (Prozessspeicher, einige Minuten)
gehalten und über einen Knopf „Updates aktualisieren“ auf der Übersicht
gezielt neu geladen — kein Hintergrundlauf, sondern eine bewusste
Aktion, die danach für alle Seiten gilt, bis sie erneut ausgelöst oder
der Zwischenspeicher alt wird.

### 20.4 Direktlink aus der Übersicht

Jeder `service`-Eintrag bekommt in der Übersicht einen Link „Öffnen“, der
`{scheme}://{name}` in einem neuen Tab aufruft — der schnelle Weg vom
Verwalten zum tatsächlich laufenden Dienst.

### 20.5 Protokollierung

Neue Kategorie `dockhand`: Verbindung angelegt/geändert/gelöscht,
Erreichbarkeitsprüfung, Übernahme.
