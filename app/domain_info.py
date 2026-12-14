"""Erklärungen für Domains und Blocklisten in verständlicher Sprache.

Für Menschen ohne Technik-Hintergrund: Zu einer Domain auf der Allow- oder
Denylist wird ermittelt, zu welchem Anbieter/Dienst sie gehört und warum sie
dort typischerweise steht. Zu einer Blockliste, wer sie pflegt und was sie
sperrt. Alles lokal aus einer eingebauten Wissensbasis — kein externer
Dienst, keine Abfrage pro Domain.

Reihenfolge der Erkennung: exakt bekannte Domain → bekannter Anbieter (über
das Domain-Ende, längste Übereinstimmung gewinnt) → Hinweise im Namen
(„cdn“, „telemetry“ …) → unbekannt.
"""
from __future__ import annotations

import re
from typing import Optional

# Kategorie → (Bezeichnung, Farbe für badge-…)
CATEGORIES: dict[str, tuple[str, str]] = {
    "system": ("Betriebssystem & Netzwerk", "info"),
    "updates": ("Updates & Downloads", "info"),
    "login": ("Anmeldung & Konto", "primary"),
    "cdn": ("Inhalte-Auslieferung (CDN)", "neutral"),
    "streaming": ("Streaming & Medien", "primary"),
    "social": ("Soziale Netzwerke & Messenger", "primary"),
    "shopping": ("Einkaufen", "primary"),
    "mail_tracking": ("Links in E-Mails & Newslettern", "warning"),
    "shortener": ("Link-Kürzer", "warning"),
    "ads": ("Werbung", "error"),
    "tracking": ("Tracking & Statistik", "warning"),
    "telemetry": ("Telemetrie", "warning"),
    "smarthome": ("Smart Home & Geräte", "info"),
    "gaming": ("Spiele", "primary"),
    "office": ("Arbeit & Cloud-Dienste", "primary"),
    "security": ("Sicherheit", "success"),
    "malware": ("Schadsoftware & Betrug", "error"),
    "adult": ("Erwachsenen-Inhalte", "error"),
    "gambling": ("Glücksspiel", "error"),
    "unknown": ("Unbekannt", "neutral"),
}

# Kategorie → Farbe für Diagramme und Randmarkierung
COLORS: dict[str, str] = {
    "ads": "#ef4444", "tracking": "#f59e0b", "telemetry": "#eab308", "malware": "#be123c",
    "adult": "#db2777", "gambling": "#9333ea", "system": "#0ea5e9", "updates": "#06b6d4",
    "login": "#6366f1", "cdn": "#64748b", "streaming": "#8b5cf6", "social": "#3b82f6",
    "shopping": "#14b8a6", "mail_tracking": "#f97316", "shortener": "#fb923c", "smarthome": "#22c55e",
    "gaming": "#a855f7", "office": "#2563eb", "security": "#10b981", "unknown": "#94a3b8",
}

# Exakt bekannte Domains: Domain → (Anbieter, Kategorie, Erklärung)
KNOWN: dict[str, tuple[str, str, str]] = {
    # Google
    "www.googleadservices.com": ("Google", "ads", "Werbe-Klicks von Google. Wird oft erlaubt, weil sonst die ersten Treffer der Google-Suche und Google-Shopping-Links nicht funktionieren."),
    "googleadservices.com": ("Google", "ads", "Werbe-Klicks von Google. Wird oft erlaubt, weil sonst gesponserte Treffer in der Google-Suche ins Leere führen."),
    "ad.doubleclick.net": ("Google", "ads", "Google-Werbenetz. Manchmal erlaubt, damit Links in Suchergebnissen und Angeboten funktionieren."),
    "s.youtube.com": ("YouTube (Google)", "streaming", "Speichert den YouTube-Wiedergabeverlauf. Ohne diese Domain merkt sich YouTube nicht, was schon geschaut wurde."),
    "video-stats.l.google.com": ("YouTube (Google)", "streaming", "YouTube-Wiedergabeverlauf und Fortsetzen von Videos."),
    "android.clients.google.com": ("Google Android", "system", "Android-Dienste und Play Store. Wird gebraucht, damit Apps installiert und aktualisiert werden können."),
    "connectivitycheck.gstatic.com": ("Google Android", "system", "Android prüft damit, ob eine Internetverbindung besteht. Blockiert, meldet das Handy „Keine Internetverbindung“."),
    "connectivitycheck.android.com": ("Google Android", "system", "Android-Prüfung, ob das WLAN Internetzugang hat."),
    "clients3.google.com": ("Google", "system", "Verbindungsprüfung von Android und Chrome."),
    "dl.google.com": ("Google", "updates", "Downloads und Updates von Google (Chrome, Android-Apps)."),
    "redirector.gvt1.com": ("Google", "updates", "Verteilt Updates für Chrome und Google-Software."),
    "firebaselogging-pa.googleapis.com": ("Google Firebase", "telemetry", "Fehler- und Nutzungsberichte vieler Apps. Manche Apps starten ohne diese Domain nicht richtig."),
    "app-measurement.com": ("Google Firebase", "tracking", "Nutzungsstatistik in Apps (Google Analytics for Firebase). Wird erlaubt, wenn Apps sonst hängen oder Fehler melden."),
    "www.google-analytics.com": ("Google", "tracking", "Google Analytics — Besucherstatistik von Webseiten."),
    # Microsoft
    "www.msftncsi.com": ("Microsoft Windows", "system", "Windows prüft damit, ob Internet verfügbar ist. Blockiert, zeigt Windows „Kein Internet“ an."),
    "msftncsi.com": ("Microsoft Windows", "system", "Internet-Verbindungsprüfung von Windows."),
    "www.msftconnecttest.com": ("Microsoft Windows", "system", "Internet-Verbindungsprüfung von Windows 10/11."),
    "msftconnecttest.com": ("Microsoft Windows", "system", "Internet-Verbindungsprüfung von Windows."),
    "sls.update.microsoft.com": ("Microsoft Windows", "updates", "Windows Update. Ohne diese Domain lädt Windows keine Updates."),
    "v10.events.data.microsoft.com": ("Microsoft Windows", "telemetry", "Windows-Diagnosedaten (Telemetrie). Wird gesperrt, um weniger Daten an Microsoft zu senden — teils erlaubt, weil Windows Update sonst Fehler meldet."),
    "settings-win.data.microsoft.com": ("Microsoft Windows", "telemetry", "Windows-Einstellungen und Diagnosedaten. Teils für Updates nötig."),
    "clientconfig.passport.net": ("Microsoft-Konto", "login", "Anmeldung mit dem Microsoft-Konto (Outlook, Xbox, Windows)."),
    "outlook.office365.com": ("Microsoft 365", "office", "Outlook und Exchange Online."),
    "xbox.ipv6.microsoft.com": ("Xbox", "gaming", "Xbox-Netzwerk."),
    # Apple
    "captive.apple.com": ("Apple", "system", "iPhone, iPad und Mac prüfen damit, ob das WLAN Internet hat. Blockiert, erscheint ständig eine WLAN-Anmeldeseite."),
    "appleid.apple.com": ("Apple-ID", "login", "Anmeldung mit der Apple-ID."),
    "mesu.apple.com": ("Apple", "updates", "Software-Updates für iPhone, iPad und Mac."),
    "gs.apple.com": ("Apple", "updates", "Prüft und signiert Updates für Apple-Geräte."),
    "s.mzstatic.com": ("Apple", "cdn", "Bilder und Inhalte aus App Store und Apple Music."),
    "itunes.apple.com": ("Apple", "shopping", "App Store und iTunes."),
    # Meta
    "graph.facebook.com": ("Meta (Facebook)", "login", "Schnittstelle von Facebook. Gebraucht für „Mit Facebook anmelden“ und viele Apps mit Facebook-Funktionen."),
    "graph.instagram.com": ("Meta (Instagram)", "social", "Schnittstelle von Instagram — eingebettete Beiträge und Apps."),
    "connect.facebook.net": ("Meta (Facebook)", "tracking", "Facebook-Pixel und „Mit Facebook anmelden“. Wird erlaubt, wenn Anmelde-Knöpfe sonst nicht gehen."),
    "l.facebook.com": ("Meta (Facebook)", "shortener", "Weiterleitung von Links, die in Facebook geteilt werden."),
    # Amazon
    "device-metrics-us.amazon.com": ("Amazon", "telemetry", "Nutzungsdaten von Kindle, Fire TV und Echo. Manche Geräte melden ohne sie Fehler."),
    "fls-na.amazon.com": ("Amazon", "telemetry", "Geräte-Statistik von Amazon (Fire TV, Kindle)."),
    "api.amazonalexa.com": ("Amazon Alexa", "smarthome", "Alexa-Sprachassistent."),
    # Streaming & Medien
    "apresolve.spotify.com": ("Spotify", "streaming", "Verbindungsaufbau der Spotify-App."),
    "spclient.wg.spotify.com": ("Spotify", "streaming", "Spotify-App: Wiedergabe, Playlists. Ohne sie startet Spotify oft nicht."),
    "plex.tv": ("Plex", "streaming", "Plex-Mediaserver: Anmeldung und Freigaben."),
    "discovery.meethue.com": ("Philips Hue", "smarthome", "Philips-Hue-App findet damit die Bridge im Netz."),
    # E-Mail-Link-Tracking & Kürzer
    "t.co": ("X (Twitter)", "shortener", "Link-Kürzer von X/Twitter. Ohne ihn öffnen sich in X geteilte Links nicht."),
    "bit.ly": ("Bitly", "shortener", "Link-Kürzer. Ohne ihn funktionieren gekürzte Links (z.B. in E-Mails, SMS) nicht."),
    "ow.ly": ("Hootsuite", "shortener", "Link-Kürzer für soziale Netzwerke."),
    "tinyurl.com": ("TinyURL", "shortener", "Link-Kürzer."),
    "ct.sendgrid.net": ("SendGrid (Twilio)", "mail_tracking", "Zählt Klicks in E-Mails. Erlaubt, weil sonst Links in vielen Newslettern, Rechnungen und Bestätigungsmails ins Leere führen."),
    "click.redditmail.com": ("Reddit", "mail_tracking", "Links in E-Mails von Reddit."),
    "links.e.email.com": ("E-Mail-Versand", "mail_tracking", "Klick-Zählung in Werbe-E-Mails."),
}

# Anbieter über das Domain-Ende: (Endung, Anbieter, Kategorie, Erklärung)
PROVIDERS: list[tuple[str, str, str, str]] = [
    ("google.com", "Google", "office", "Dienst von Google (Suche, Konto, Maps, Drive …)."),
    ("googleapis.com", "Google", "cdn", "Schnittstellen von Google, die viele Apps und Webseiten nutzen (Karten, Schriften, Anmeldung, Firebase)."),
    ("gstatic.com", "Google", "cdn", "Statische Inhalte von Google (Bilder, Skripte, Schriften)."),
    ("googleusercontent.com", "Google", "cdn", "Von Google ausgelieferte Inhalte (Bilder, Dateien aus Drive, Fotos)."),
    ("googlevideo.com", "YouTube (Google)", "streaming", "Videostream von YouTube."),
    ("youtube.com", "YouTube (Google)", "streaming", "YouTube."),
    ("ytimg.com", "YouTube (Google)", "cdn", "Vorschaubilder von YouTube."),
    ("doubleclick.net", "Google", "ads", "Werbenetz von Google (DoubleClick)."),
    ("googlesyndication.com", "Google", "ads", "Werbeanzeigen von Google auf fremden Webseiten."),
    ("googletagmanager.com", "Google", "tracking", "Google Tag Manager — bindet Statistik- und Werbe-Skripte auf Webseiten ein."),
    ("google-analytics.com", "Google", "tracking", "Google Analytics — Besucherstatistik von Webseiten."),
    ("android.com", "Google Android", "system", "Dienste rund um Android."),
    ("gvt1.com", "Google", "updates", "Downloads und Updates von Google."),
    ("microsoft.com", "Microsoft", "office", "Dienst von Microsoft."),
    ("windowsupdate.com", "Microsoft Windows", "updates", "Windows Update."),
    ("live.com", "Microsoft", "login", "Microsoft-Konto, Outlook.com, OneDrive."),
    ("office.com", "Microsoft 365", "office", "Office-Anwendungen im Browser."),
    ("office365.com", "Microsoft 365", "office", "Microsoft 365 (Outlook, Teams)."),
    ("office.net", "Microsoft 365", "cdn", "Inhalte von Microsoft 365."),
    ("sharepoint.com", "Microsoft 365", "office", "SharePoint und OneDrive for Business."),
    ("onedrive.com", "Microsoft OneDrive", "office", "Cloud-Speicher von Microsoft."),
    ("msn.com", "Microsoft", "office", "MSN-Nachrichten und Startseite von Edge."),
    ("bing.com", "Microsoft Bing", "office", "Suchmaschine Bing."),
    ("xboxlive.com", "Xbox", "gaming", "Xbox-Netzwerk: Anmeldung, Spielstände, Mehrspieler."),
    ("data.microsoft.com", "Microsoft Windows", "telemetry", "Diagnose- und Nutzungsdaten von Windows und Office."),
    ("apple.com", "Apple", "system", "Dienst von Apple."),
    ("icloud.com", "Apple iCloud", "office", "iCloud: Fotos, Backups, Mail, Kontakte."),
    ("mzstatic.com", "Apple", "cdn", "Inhalte aus App Store, iTunes und Apple Music."),
    ("apple-dns.net", "Apple", "cdn", "Netz von Apple zur Auslieferung von Inhalten."),
    ("cdn-apple.com", "Apple", "cdn", "Inhalte-Auslieferung von Apple."),
    ("facebook.com", "Meta (Facebook)", "social", "Facebook."),
    ("facebook.net", "Meta (Facebook)", "tracking", "Facebook-Skripte auf fremden Webseiten (Pixel, Anmelde-Knopf)."),
    ("fbcdn.net", "Meta (Facebook)", "cdn", "Bilder und Videos von Facebook und Instagram."),
    ("instagram.com", "Meta (Instagram)", "social", "Instagram."),
    ("cdninstagram.com", "Meta (Instagram)", "cdn", "Bilder und Videos von Instagram."),
    ("whatsapp.net", "WhatsApp (Meta)", "social", "WhatsApp-Nachrichten und -Anrufe."),
    ("whatsapp.com", "WhatsApp (Meta)", "social", "WhatsApp."),
    ("twitter.com", "X (Twitter)", "social", "X/Twitter."),
    ("x.com", "X (Twitter)", "social", "X/Twitter."),
    ("twimg.com", "X (Twitter)", "cdn", "Bilder und Videos von X/Twitter."),
    ("tiktok.com", "TikTok", "social", "TikTok."),
    ("tiktokcdn.com", "TikTok", "cdn", "Videos von TikTok."),
    ("snapchat.com", "Snapchat", "social", "Snapchat."),
    ("reddit.com", "Reddit", "social", "Reddit."),
    ("redd.it", "Reddit", "cdn", "Bilder und Videos von Reddit."),
    ("discord.com", "Discord", "social", "Discord-Chat."),
    ("discordapp.com", "Discord", "social", "Discord-Chat."),
    ("telegram.org", "Telegram", "social", "Telegram-Messenger."),
    ("signal.org", "Signal", "social", "Signal-Messenger."),
    ("amazon.com", "Amazon", "shopping", "Amazon."),
    ("amazon.de", "Amazon", "shopping", "Amazon Deutschland."),
    ("amazonaws.com", "Amazon Web Services", "cdn", "Cloud-Rechenzentren von Amazon. Sehr viele Apps und Webseiten laufen dort."),
    ("cloudfront.net", "Amazon CloudFront", "cdn", "Inhalte-Auslieferung von Amazon für viele Webseiten und Apps."),
    ("media-amazon.com", "Amazon", "cdn", "Bilder und Videos von Amazon."),
    ("amazonvideo.com", "Amazon Prime Video", "streaming", "Prime Video."),
    ("primevideo.com", "Amazon Prime Video", "streaming", "Prime Video."),
    ("netflix.com", "Netflix", "streaming", "Netflix."),
    ("nflxvideo.net", "Netflix", "streaming", "Videostream von Netflix."),
    ("nflximg.net", "Netflix", "cdn", "Bilder von Netflix."),
    ("disneyplus.com", "Disney+", "streaming", "Disney+."),
    ("disney-plus.net", "Disney+", "streaming", "Videostream von Disney+."),
    ("bamgrid.com", "Disney+", "streaming", "Technik hinter Disney+ (Anmeldung, Wiedergabe)."),
    ("spotify.com", "Spotify", "streaming", "Spotify."),
    ("scdn.co", "Spotify", "cdn", "Musik und Bilder von Spotify."),
    ("twitch.tv", "Twitch", "streaming", "Twitch-Livestreams."),
    ("plex.direct", "Plex", "streaming", "Direkte Verbindung zum eigenen Plex-Server."),
    ("zdf.de", "ZDF", "streaming", "ZDF-Mediathek."),
    ("ardmediathek.de", "ARD", "streaming", "ARD-Mediathek."),
    ("akamaihd.net", "Akamai", "cdn", "Großes Netz zur Auslieferung von Inhalten (Videos, Updates, Webseiten)."),
    ("akamaized.net", "Akamai", "cdn", "Inhalte-Auslieferung über Akamai."),
    ("edgekey.net", "Akamai", "cdn", "Inhalte-Auslieferung über Akamai."),
    ("edgesuite.net", "Akamai", "cdn", "Inhalte-Auslieferung über Akamai."),
    ("fastly.net", "Fastly", "cdn", "Inhalte-Auslieferung für viele große Webseiten."),
    ("cloudflare.com", "Cloudflare", "cdn", "Cloudflare — schützt und beschleunigt sehr viele Webseiten."),
    ("cloudflare.net", "Cloudflare", "cdn", "Netz von Cloudflare."),
    ("jsdelivr.net", "jsDelivr", "cdn", "Liefert Programmbibliotheken für Webseiten aus."),
    ("github.com", "GitHub", "updates", "GitHub — Quelltext und Downloads, u.a. der Blocklisten selbst."),
    ("githubusercontent.com", "GitHub", "updates", "Dateien von GitHub — viele Blocklisten werden hier heruntergeladen."),
    ("ubuntu.com", "Ubuntu", "updates", "Updates für Ubuntu-Linux."),
    ("debian.org", "Debian", "updates", "Updates für Debian-Linux."),
    ("docker.io", "Docker", "updates", "Docker-Images."),
    ("docker.com", "Docker", "updates", "Docker."),
    ("pi-hole.net", "Pi-hole", "updates", "Pi-hole selbst — Updates und Versionsprüfung."),
    ("steampowered.com", "Steam (Valve)", "gaming", "Steam-Spieleplattform."),
    ("steamcommunity.com", "Steam (Valve)", "gaming", "Steam-Community und Anmeldung."),
    ("epicgames.com", "Epic Games", "gaming", "Epic Games Store und Fortnite."),
    ("playstation.net", "Sony PlayStation", "gaming", "PlayStation Network."),
    ("playstation.com", "Sony PlayStation", "gaming", "PlayStation Network."),
    ("nintendo.net", "Nintendo", "gaming", "Nintendo-Online-Dienste."),
    ("samsungcloudsolution.com", "Samsung", "telemetry", "Samsung-Fernseher und -Handys: Nutzungsdaten. Teils für Apps und Updates nötig."),
    ("samsungacr.com", "Samsung", "tracking", "Inhaltserkennung von Samsung-Fernsehern (was läuft gerade)."),
    ("roku.com", "Roku", "smarthome", "Roku-Streaming-Geräte."),
    ("sonos.com", "Sonos", "smarthome", "Sonos-Lautsprecher."),
    ("meethue.com", "Philips Hue", "smarthome", "Philips-Hue-Beleuchtung."),
    ("ring.com", "Ring (Amazon)", "smarthome", "Ring-Türklingeln und -Kameras."),
    ("nest.com", "Google Nest", "smarthome", "Nest-Thermostate und -Kameras."),
    ("tuya.com", "Tuya", "smarthome", "Cloud vieler günstiger Smart-Home-Geräte."),
    ("tuyaeu.com", "Tuya", "smarthome", "Cloud vieler günstiger Smart-Home-Geräte (Europa)."),
    ("sendgrid.net", "SendGrid (Twilio)", "mail_tracking", "Versand von E-Mails; zählt Klicks auf Links darin."),
    ("list-manage.com", "Mailchimp", "mail_tracking", "Newsletter von Mailchimp; Links in den Mails laufen hierüber."),
    ("mailchimp.com", "Mailchimp", "mail_tracking", "Newsletter-Dienst."),
    ("mandrillapp.com", "Mailchimp Transactional", "mail_tracking", "Bestätigungs- und Rechnungsmails; Links laufen hierüber."),
    ("sparkpostmail.com", "SparkPost", "mail_tracking", "Versand von E-Mails mit Klick-Zählung."),
    ("rs6.net", "Constant Contact", "mail_tracking", "Newsletter-Links."),
    ("hubspotlinks.com", "HubSpot", "mail_tracking", "Links in Marketing-Mails von HubSpot."),
    ("paypal.com", "PayPal", "shopping", "Bezahldienst PayPal."),
    ("ebay.com", "eBay", "shopping", "eBay."),
    ("ebay.de", "eBay", "shopping", "eBay Deutschland."),
    ("dropbox.com", "Dropbox", "office", "Cloud-Speicher Dropbox."),
    ("dropboxusercontent.com", "Dropbox", "cdn", "Dateien aus Dropbox."),
    ("zoom.us", "Zoom", "office", "Videokonferenzen."),
    ("slack.com", "Slack", "office", "Slack-Chat für Teams."),
    ("adobe.com", "Adobe", "office", "Adobe (Acrobat, Creative Cloud)."),
    ("criteo.com", "Criteo", "ads", "Werbenetz, das Produkte nach dem Einkaufsverhalten anzeigt."),
    ("taboola.com", "Taboola", "ads", "„Empfohlene Artikel“-Werbung unter Nachrichtenseiten."),
    ("outbrain.com", "Outbrain", "ads", "„Empfohlene Artikel“-Werbung unter Nachrichtenseiten."),
    ("scorecardresearch.com", "comScore", "tracking", "Reichweitenmessung von Webseiten."),
    ("hotjar.com", "Hotjar", "tracking", "Zeichnet Mausbewegungen und Klicks auf Webseiten auf."),
    ("mixpanel.com", "Mixpanel", "tracking", "Nutzungsstatistik in Apps."),
    ("segment.io", "Segment", "tracking", "Sammelt Nutzungsdaten für Webseiten und Apps."),
    ("appsflyer.com", "AppsFlyer", "tracking", "Misst, über welche Werbung Apps installiert wurden."),
    ("adjust.com", "Adjust", "tracking", "Misst, über welche Werbung Apps installiert wurden."),
    ("branch.io", "Branch", "shortener", "Links, die direkt in Apps öffnen. Erlaubt, weil sonst Links aus E-Mails und Nachrichten nicht in der App landen."),
    ("app.link", "Branch", "shortener", "Links, die direkt in Apps öffnen."),
    ("crashlytics.com", "Google Firebase", "telemetry", "Absturzberichte von Apps."),
    ("sentry.io", "Sentry", "telemetry", "Fehlerberichte von Apps und Webseiten."),
]

# Hinweise aus dem Namen, wenn Anbieter unbekannt: (Muster, Kategorie, Erklärung)
HINTS: list[tuple[str, str, str]] = [
    (r"(^|[.-])(ads?|adserver|adservice|banners?|doubleclick)([.-]|$)", "ads", "Der Name deutet auf Werbung hin."),
    (r"(^|[.-])(track(ing|er)?|pixel|beacon|collect)([.-]|$)", "tracking", "Der Name deutet auf Nutzungs-Tracking hin."),
    (r"(^|[.-])(analytics|metrics|stats?|statistics|insights)([.-]|$)", "tracking", "Der Name deutet auf Statistik/Analyse hin."),
    (r"(^|[.-])(telemetry|diagnostics?|crash(es|reports?)?|events?\.data)([.-]|$)", "telemetry", "Der Name deutet auf Diagnose- oder Telemetriedaten hin."),
    (r"(^|[.-])(cdn|static|assets?|media|img|images)([.-]|$)", "cdn", "Der Name deutet auf ausgelieferte Inhalte (Bilder, Skripte) hin."),
    (r"(^|[.-])(update|updates|download|dl|mirror|repo)([.-]|$)", "updates", "Der Name deutet auf Updates oder Downloads hin."),
    (r"(^|[.-])(login|auth|account|accounts|sso|id|oauth)([.-]|$)", "login", "Der Name deutet auf Anmeldung hin."),
    (r"(^|[.-])(click|links?|email|mail|newsletter|lnk)([.-]|$)", "mail_tracking", "Der Name deutet auf Links in E-Mails oder Newslettern hin."),
    (r"(^|[.-])(api|gateway)([.-]|$)", "office", "Der Name deutet auf eine Schnittstelle hin, die Apps im Hintergrund nutzen."),
]

# Warum steht so etwas auf der Allow- bzw. Denylist? (Kategorie → Text)
ALLOW_REASON = {
    "system": "Erlaubt, damit Geräte erkennen, dass Internet da ist, bzw. ihre Grundfunktionen nutzen können.",
    "updates": "Erlaubt, damit Updates und Downloads funktionieren.",
    "login": "Erlaubt, damit Anmelden funktioniert.",
    "cdn": "Erlaubt, weil Webseiten und Apps sonst ohne Bilder, Schriften oder Funktionen laden.",
    "streaming": "Erlaubt, damit Videos, Musik oder Verlauf funktionieren.",
    "social": "Erlaubt, damit die App oder Seite normal funktioniert.",
    "shopping": "Erlaubt, damit Einkaufen und Bezahlen funktionieren.",
    "mail_tracking": "Erlaubt, weil sonst Links in E-Mails (Newsletter, Bestellbestätigungen, Passwort-Mails) ins Leere führen.",
    "shortener": "Erlaubt, weil sonst gekürzte oder weitergeleitete Links nicht aufgehen.",
    "ads": "Steht auf der Allowlist, obwohl es Werbung ist — meist, weil sonst Links (z.B. gesponserte Suchtreffer, Angebote) nicht funktionieren.",
    "tracking": "Steht auf der Allowlist, obwohl es Tracking ist — meist, weil eine App, ein Anmelde-Knopf oder Links sonst nicht funktionieren.",
    "telemetry": "Steht auf der Allowlist, obwohl es Diagnosedaten sind — meist, weil Geräte oder Updates sonst Fehler melden.",
    "smarthome": "Erlaubt, damit das Gerät bzw. die App gesteuert werden kann.",
    "gaming": "Erlaubt, damit Anmelden, Online-Spiel oder Downloads funktionieren.",
    "office": "Erlaubt, damit der Dienst normal funktioniert.",
    "security": "Erlaubt, damit Schutzfunktionen funktionieren.",
}
DENY_REASON = {
    "ads": "Gesperrt, um Werbung auszublenden.",
    "tracking": "Gesperrt, damit das Surfverhalten nicht ausgewertet wird.",
    "telemetry": "Gesperrt, damit Geräte weniger Nutzungsdaten nach Hause senden.",
    "malware": "Gesperrt, weil die Domain mit Schadsoftware oder Betrug in Verbindung steht.",
    "social": "Gesperrt — der Dienst soll im Netz nicht erreichbar sein (z.B. Jugendschutz oder Ablenkung).",
    "streaming": "Gesperrt — der Dienst soll im Netz nicht erreichbar sein.",
    "gaming": "Gesperrt — der Dienst soll im Netz nicht erreichbar sein (z.B. Jugendschutz).",
    "adult": "Gesperrt, um Erwachsenen-Inhalte zu blockieren.",
    "gambling": "Gesperrt, um Glücksspiel zu blockieren.",
}

_ESCAPED = re.compile(r"\\(.)")
_WILDCARD_REGEX = re.compile(r"^\(\\\.\|\^\)((?:[a-z0-9-]+\\\.)*[a-z0-9-]+)\$$", re.I)
_SIMPLE_REGEX = re.compile(r"^\^?((?:[a-z0-9-]+\\\.)+[a-z0-9-]+)\$?$", re.I)
HOSTNAME = re.compile(r"^(?=.{1,253}$)([a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z0-9-]{2,63}$", re.I)


def regex_to_domain(pattern: str) -> tuple[Optional[str], bool]:
    """Aus einem einfachen Regex die gemeinte Domain: `(\\.|^)example\\.com$`
    (Domain mit allen Subdomains) oder `^example\\.com$`. Liefert (Domain,
    Subdomains eingeschlossen) bzw. (None, False) bei echten Mustern."""
    match = _WILDCARD_REGEX.match(pattern)
    if match:
        return _ESCAPED.sub(r"\1", match.group(1)).lower(), True
    match = _SIMPLE_REGEX.match(pattern)
    if match:
        return _ESCAPED.sub(r"\1", match.group(1)).lower(), not pattern.startswith("^")
    return None, False


def wildcard_regex(domain: str) -> str:
    """Pi-holes Schreibweise für „Domain mit allen Subdomains“."""
    return r"(\.|^)" + re.escape(domain.lower()).replace(r"\-", "-") + "$"


def _provider(domain: str) -> Optional[tuple[str, str, str, str]]:
    best = None
    for suffix, name, category, text in PROVIDERS:
        if domain == suffix or domain.endswith("." + suffix):
            if best is None or len(suffix) > len(best[0]):
                best = (suffix, name, category, text)
    return best


def explain(value: str, kind: str = "exact", list_type: str = "allow") -> dict:
    """Erklärung zu einem Eintrag der Allow-/Denylist.

    Felder: `domain` (gemeinte Domain bzw. None bei Mustern), `subdomains`,
    `provider`, `category`, `category_label`, `variant`, `what` (wofür die
    Domain da ist), `why` (warum sie typischerweise auf dieser Liste steht),
    `confidence` (`bekannt` / `Anbieter` / `Vermutung` / `unbekannt`)."""
    domain, subdomains = (value.lower(), False) if kind == "exact" else regex_to_domain(value)
    info = {"domain": domain, "subdomains": subdomains, "provider": None, "category": "unknown",
            "what": None, "why": None, "confidence": "unbekannt"}
    if domain is None:
        info["what"] = "Ein Suchmuster (regulärer Ausdruck), das auf viele Domains zugleich passt."
        info["why"] = ("Erlaubt alle Domains, auf die das Muster passt." if list_type == "allow"
                       else "Sperrt alle Domains, auf die das Muster passt — z.B. alle Werbe-Subdomains eines Anbieters.")
    elif domain in KNOWN:
        info["provider"], info["category"], info["what"] = KNOWN[domain]
        info["confidence"] = "bekannt"
    else:
        found = _provider(domain)
        if found:
            _, info["provider"], info["category"], info["what"] = found
            info["confidence"] = "Anbieter"
        else:
            for pattern, category, text in HINTS:
                if re.search(pattern, domain):
                    info["category"], info["what"] = category, text
                    info["confidence"] = "Vermutung"
                    break
    if info["why"] is None:
        reasons = ALLOW_REASON if list_type == "allow" else DENY_REASON
        info["why"] = reasons.get(info["category"]) or (
            "Grund nicht bekannt — am besten einen Kommentar ergänzen, warum die Domain erlaubt ist."
            if list_type == "allow" else "Grund nicht bekannt — am besten einen Kommentar ergänzen, warum die Domain gesperrt ist.")
    label, variant = CATEGORIES.get(info["category"], CATEGORIES["unknown"])
    info.update(category_label=label, variant=variant, color=COLORS.get(info["category"], COLORS["unknown"]))
    if info["what"] is None:
        info["what"] = "Zu dieser Domain ist nichts Näheres bekannt."
    return info


def comment_for(info: dict) -> str:
    """Kurztext für den Kommentar in Pi-hole (auch dort lesbar)."""
    parts = [p for p in (info.get("provider"), info.get("what"), info.get("why")) if p]
    return " — ".join(parts)[:500]


# --- Blocklisten ---------------------------------------------------------------------
# (Muster in der URL, Name, Kategorie, Beschreibung)
LIST_CATALOG: list[tuple[str, str, str, str]] = [
    (r"stevenblack/hosts", "StevenBlack Unified Hosts", "ads", "Bekannteste Sammelliste gegen Werbung und Schadsoftware — die Vorgabe-Liste von Pi-hole."),
    (r"oisd\.nl.*big|big\.oisd\.nl", "OISD Big", "ads", "Sehr umfangreiche, sorgfältig gepflegte Liste gegen Werbung, Tracking und Schadsoftware mit wenig Fehlalarmen."),
    (r"oisd\.nl.*small|small\.oisd\.nl", "OISD Small", "ads", "Kleine Variante von OISD — sperrt nur das Nötigste an Werbung und Tracking."),
    (r"oisd\.nl.*nsfw", "OISD NSFW", "adult", "Sperrt Erwachsenen-Inhalte."),
    (r"oisd\.nl", "OISD", "ads", "Gepflegte Liste gegen Werbung, Tracking und Schadsoftware."),
    (r"hagezi.*(light)", "HaGeZi Light", "ads", "Leichte Liste gegen Werbung und Tracking — kaum Fehlalarme."),
    (r"hagezi.*(pro\.plus|pro\+)", "HaGeZi Pro++", "ads", "Sehr strenge Liste gegen Werbung, Tracking und Schadsoftware — gelegentlich Fehlalarme."),
    (r"hagezi.*pro", "HaGeZi Pro", "ads", "Empfohlene, ausgewogene Liste gegen Werbung, Tracking und Schadsoftware."),
    (r"hagezi.*ultimate", "HaGeZi Ultimate", "ads", "Strengste HaGeZi-Liste — sperrt sehr viel, auch manches Nützliche."),
    (r"hagezi.*(tif|threat)", "HaGeZi Threat Intelligence", "malware", "Bekannte Schadsoftware-, Phishing- und Betrugs-Domains."),
    (r"hagezi.*gambling", "HaGeZi Glücksspiel", "gambling", "Sperrt Glücksspiel-Seiten."),
    (r"hagezi.*native", "HaGeZi Native Tracker", "telemetry", "Sperrt eingebaute Tracker von Geräten (Smart-TVs, Handys, Windows)."),
    (r"hagezi", "HaGeZi", "ads", "Gepflegte Listen gegen Werbung und Tracking."),
    (r"firebog\.net/hosts/AdguardDNS", "AdGuard DNS (Firebog)", "ads", "Werbe- und Tracking-Domains aus AdGuard."),
    (r"firebog\.net/hosts/Easylist", "EasyList (Firebog)", "ads", "Werbe-Domains aus der bekannten EasyList der Browser-Werbeblocker."),
    (r"firebog\.net/hosts/Easyprivacy", "EasyPrivacy (Firebog)", "tracking", "Tracking-Domains aus EasyPrivacy."),
    (r"firebog\.net/hosts/Admiral", "Admiral (Firebog)", "ads", "Sperrt Anti-Werbeblocker-Skripte."),
    (r"firebog\.net/hosts/Prigent-Ads", "Prigent Ads (Firebog)", "ads", "Werbe-Domains."),
    (r"firebog\.net/hosts/Prigent-Crypto", "Prigent Crypto (Firebog)", "malware", "Sperrt heimliches Krypto-Mining im Browser."),
    (r"firebog\.net/hosts/Prigent-Malware", "Prigent Malware (Firebog)", "malware", "Schadsoftware-Domains."),
    (r"firebog\.net/hosts/RPiList-Malware", "RPiList Malware (Firebog)", "malware", "Schadsoftware-Domains."),
    (r"firebog\.net/hosts/RPiList-Phishing", "RPiList Phishing (Firebog)", "malware", "Phishing-Domains (gefälschte Bank- und Shop-Seiten)."),
    (r"firebog\.net/hosts/static/w3kbl", "WaLLy3K (Firebog)", "ads", "Werbe- und Tracking-Domains."),
    (r"firebog\.net", "Firebog-Liste", "ads", "Aus der kuratierten Sammlung von firebog.net."),
    (r"adaway\.org", "AdAway", "ads", "Werbe-Domains, ursprünglich für Android."),
    (r"disconnect\.me/simple_ad", "Disconnect Werbung", "ads", "Werbe-Domains von Disconnect."),
    (r"disconnect\.me/simple_tracking", "Disconnect Tracking", "tracking", "Tracking-Domains von Disconnect."),
    (r"disconnect\.me/simple_malvertising", "Disconnect Malvertising", "malware", "Werbung, die Schadsoftware verteilt."),
    (r"someonewhocares\.org", "Dan Pollock's Hosts", "ads", "Klassische Liste gegen Werbung und Schadsoftware."),
    (r"phishing\.army", "Phishing Army", "malware", "Phishing-Domains."),
    (r"urlhaus|malware-filter", "URLhaus (abuse.ch)", "malware", "Aktuelle Schadsoftware-Verteilseiten."),
    (r"windowsspyblocker", "WindowsSpyBlocker", "telemetry", "Sperrt Telemetrie von Windows."),
    (r"perflyst.*smarttv", "Perflyst Smart-TV", "telemetry", "Sperrt Tracking von Smart-TVs."),
    (r"perflyst.*android", "Perflyst Android-Tracking", "tracking", "Sperrt Tracking in Android-Apps."),
    (r"perflyst.*amazonfiretv", "Perflyst Fire TV", "telemetry", "Sperrt Werbung und Tracking auf Amazon Fire TV."),
    (r"perflyst", "Perflyst", "tracking", "Listen gegen Tracking auf Geräten."),
    (r"developerdan", "DeveloperDan", "ads", "Werbe- und Tracking-Domains."),
    (r"blocklistproject.*/(ads)", "Blocklist Project — Werbung", "ads", "Werbe-Domains."),
    (r"blocklistproject.*/(tracking)", "Blocklist Project — Tracking", "tracking", "Tracking-Domains."),
    (r"blocklistproject.*/(malware|phishing|scam|ransomware|fraud)", "Blocklist Project — Sicherheit", "malware", "Schadsoftware, Phishing und Betrug."),
    (r"blocklistproject.*/(porn)", "Blocklist Project — Erwachsene", "adult", "Erwachsenen-Inhalte."),
    (r"blocklistproject.*/(gambling)", "Blocklist Project — Glücksspiel", "gambling", "Glücksspiel-Seiten."),
    (r"blocklistproject", "Blocklist Project", "ads", "Themenlisten des Blocklist Project."),
    (r"kadhosts", "KADhosts", "malware", "Polnische Liste gegen Betrug und Schadsoftware."),
    (r"fademind", "FadeMind", "ads", "Sammlung gegen Werbung und Spam."),
    (r"anudeepnd.*whitelist", "anudeepND Allowlist", "system", "Sammlung häufig zu Unrecht gesperrter Domains — wird als Allowlist genutzt."),
    (r"mmotti", "mmotti", "ads", "Regex-Muster gegen Werbe-Subdomains."),
    (r"1hosts", "1Hosts", "ads", "Liste gegen Werbung und Tracking."),
    (r"spam404", "Spam404", "malware", "Betrugs- und Spam-Seiten."),
    (r"notrack", "notracking", "tracking", "Tracking-Domains."),
]

LIST_STATUS = {
    0: ("noch nicht geladen", "neutral"),
    1: ("aktualisiert", "success"),
    2: ("unverändert", "success"),
    3: ("nicht erreichbar · lokale Kopie", "warning"),
    4: ("nicht erreichbar · keine Kopie", "error"),
}


def list_info(address: str, list_type: str = "block") -> dict:
    """Name, Kategorie und Beschreibung einer Blockliste nach ihrer Adresse."""
    for pattern, name, category, text in LIST_CATALOG:
        if re.search(pattern, address, re.I):
            break
    else:
        from urllib.parse import urlparse
        parsed = urlparse(address)
        tail = parsed.path.rstrip("/").rsplit("/", 1)[-1] or parsed.netloc
        name, category = tail or address, "unknown"
        text = "Liste ohne bekannte Beschreibung — Kommentar ergänzen hilft beim Überblick."
        hint = next((c for p, c, _ in HINTS if re.search(p, address.lower())), None)
        if hint:
            category = hint
    label, variant = CATEGORIES.get(category, CATEGORIES["unknown"])
    return {"name": name, "category": category, "category_label": label, "variant": variant, "text": text,
            "color": COLORS.get(category, COLORS["unknown"])}


# Empfehlungen zum schnellen Hinzufügen (Name, Adresse, Kurzbeschreibung)
SUGGESTED_LISTS = [
    ("StevenBlack Unified", "https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts", "Standard gegen Werbung und Schadsoftware"),
    ("HaGeZi Pro", "https://cdn.jsdelivr.net/gh/hagezi/dns-blocklists@latest/adblock/pro.txt", "ausgewogen: Werbung, Tracking, Schadsoftware"),
    ("OISD Big", "https://big.oisd.nl", "umfangreich, wenig Fehlalarme"),
    ("HaGeZi Threat Intelligence", "https://cdn.jsdelivr.net/gh/hagezi/dns-blocklists@latest/adblock/tif.txt", "Schadsoftware, Phishing, Betrug"),
    ("EasyPrivacy", "https://v.firebog.net/hosts/Easyprivacy.txt", "Tracking"),
    ("Phishing Army", "https://phishing.army/download/phishing_army_blocklist_extended.txt", "Phishing"),
    ("Smart-TV-Tracking", "https://raw.githubusercontent.com/Perflyst/PiHoleBlocklist/master/SmartTV.txt", "Smart-TVs"),
]
