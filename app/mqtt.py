"""Home Assistant über MQTT bedienen (MQTT-Discovery) — der zweite Weg neben REST.

Per REST angelegte Sensoren gehören in Home Assistant niemandem: Sie lassen
sich dort nicht umbenennen und sind nach einem Neustart weg, bis der Hub
wieder sendet. Über MQTT meldet der Hub sie stattdessen als **Gerät
„Homelab Hub“** an; Home Assistant führt sie dann wie jedes andere Gerät
(umbenennen, Bereich zuordnen, Verlauf, nach Neustart sofort wieder da).

So läuft es:

- Je Sensor eine *Discovery*-Nachricht (behalten, „retained“) unter
  `<discovery>/<art>/<kennung>/config`; sie nennt die Themen für Zustand
  und Attribute und hängt den Sensor an das Gerät.
- Zustand und Attribute gehen bei **jeder** Übertragung neu hinaus
  (behalten). Mit `expire_after` wird ein Sensor in Home Assistant
  „nicht verfügbar“, wenn der Hub drei Takte lang schweigt.
- Entfällt ein Sensor (Maschine gelöscht), wird seine Discovery-Nachricht
  geleert — Home Assistant entfernt ihn.

Benachrichtigungen und Ereignisse laufen weiter über REST; MQTT kann in
Home Assistant keinen Benachrichtigungsdienst aufrufen.
"""
from __future__ import annotations

import hashlib
import json
import ssl
import threading
from typing import Any, Optional

from app import settings, version

# Angaben, die bei MQTT in die Discovery-Nachricht gehören statt in die Attribute
_CONFIG_KEYS = ("device_class", "state_class", "unit_of_measurement")


class MqttError(Exception):
    """Broker nicht erreichbar, Anmeldung abgelehnt oder Nachricht nicht bestätigt."""


def configured() -> bool:
    return bool(settings.get("mqtt_host").strip())


def active() -> bool:
    """Sollen die Sensoren über MQTT laufen?"""
    return settings.get("ha_transport") == "mqtt" and configured()


def discovery_prefix() -> str:
    return settings.get("mqtt_discovery").strip().strip("/") or "homeassistant"


class Publisher:
    """Kurzlebige Verbindung zum Broker: verbinden, Nachrichten bestätigt senden, trennen."""

    def __init__(self, host: str, port: int, username: str = "", password: str = "", tls: bool = False,
                 timeout: float = 8.0):
        import paho.mqtt.client as paho   # erst hier: ohne MQTT braucht der Hub die Bibliothek nicht

        self._timeout = timeout
        self._connected = threading.Event()
        self._reason: Optional[str] = None
        self._client = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id="homelab-hub")
        if username:
            self._client.username_pw_set(username, password or None)
        if tls:
            self._client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
        self._client.on_connect = self._on_connect
        try:
            self._client.connect(host, port, keepalive=30)
        except (OSError, ValueError) as exc:
            raise MqttError(f"MQTT-Broker {host}:{port} nicht erreichbar ({exc})") from exc
        self._client.loop_start()
        if not self._connected.wait(timeout):
            self.close()
            raise MqttError(f"MQTT-Broker {host}:{port} antwortet nicht auf die Anmeldung")
        if self._reason:
            self.close()
            raise MqttError(f"MQTT-Broker {host}:{port} lehnt die Anmeldung ab ({self._reason})")

    def _on_connect(self, client: Any, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
        failed = getattr(reason_code, "is_failure", False)
        self._reason = str(reason_code) if failed else None
        self._connected.set()

    def publish(self, topic: str, payload: str, retain: bool = True) -> None:
        info = self._client.publish(topic, payload, qos=1, retain=retain)
        try:
            info.wait_for_publish(self._timeout)
        except (RuntimeError, ValueError) as exc:
            raise MqttError(f"MQTT: {topic} nicht gesendet ({exc})") from exc
        if not info.is_published():
            raise MqttError(f"MQTT: {topic} wurde vom Broker nicht bestätigt")

    def close(self) -> None:
        try:
            self._client.loop_stop()
            self._client.disconnect()
        except Exception:  # noqa: BLE001 - beim Aufräumen egal
            pass


def build_publisher() -> Publisher:
    if not configured():
        raise MqttError("MQTT ist nicht eingerichtet (Broker fehlt)")
    password = settings.get("mqtt_password")
    try:
        port = int(settings.get("mqtt_port") or 1883)
    except ValueError:
        port = 1883
    return Publisher(settings.get("mqtt_host").strip(), port, settings.get("mqtt_username").strip(),
                     settings.decrypt_secret(password) if password else "", settings.get_bool("mqtt_tls"))


def check() -> str:
    """Verbindungstest: verbinden und wieder trennen."""
    publisher = build_publisher()
    publisher.close()
    return f"MQTT-Broker {settings.get('mqtt_host').strip()} erreichbar, Anmeldung in Ordnung"


# --- Discovery -----------------------------------------------------------------------

def describe(entity: dict, prefix: str, expire_seconds: int, hub_url: str = "") -> dict:
    """Aus einem Sensor (wie ihn homeassistant.entities liefert) die MQTT-Sicht:
    {"key", "config_topic", "config", "state_topic", "state", "attributes_topic", "attributes"}."""
    domain, object_id = entity["entity_id"].split(".", 1)
    attributes = dict(entity["attributes"])
    name = str(attributes.pop("friendly_name", object_id))
    icon = attributes.pop("icon", None)
    base = f"{prefix}/{object_id}"
    device = {"identifiers": [prefix], "name": "Homelab Hub", "manufacturer": "Homelab Hub", "model": "Homelab Hub",
              "sw_version": version.VERSION}
    if hub_url:
        device["configuration_url"] = hub_url
    config: dict[str, Any] = {
        # Der Gerätename steht in Home Assistant ohnehin davor — nicht doppelt nennen.
        "name": name.removeprefix("Homelab Hub ").strip() or name,
        "unique_id": object_id, "state_topic": f"{base}/state", "json_attributes_topic": f"{base}/attributes",
        "expire_after": expire_seconds, "device": device,
    }
    if icon:
        config["icon"] = icon
    for key in _CONFIG_KEYS:
        if key in attributes:
            config[key] = attributes.pop(key)
    state = entity["state"]
    if domain == "binary_sensor":
        config.update(payload_on="on", payload_off="off")
        config.pop("state_class", None)
        state = "on" if str(state).lower() in ("on", "true", "1") else "off"
    return {"key": f"{domain}/{object_id}", "config_topic": f"{discovery_prefix()}/{domain}/{object_id}/config",
            "config": config, "state_topic": f"{base}/state", "state": str(state),
            "attributes_topic": f"{base}/attributes", "attributes": attributes}


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()[:16]


def sync(publisher: Publisher, sensors: list[dict], pushed: dict[str, str], prefix: str, expire_seconds: int,
         hub_url: str = "", everything: bool = False) -> dict:
    """Überträgt alle Sensoren. Discovery nur, wenn neu oder geändert (oder `everything`),
    Zustand und Attribute immer. `pushed`: bisher angemeldete Sensoren (Schlüssel → Prüfsumme
    der Discovery-Nachricht). Ergebnis: {"current", "changed", "removed"}."""
    current: dict[str, str] = {}
    changed = removed = 0
    for entity in sensors:
        view = describe(entity, prefix, expire_seconds, hub_url)
        digest = _digest(view["config"])
        current[view["key"]] = digest
        if everything or pushed.get(view["key"]) != digest:
            publisher.publish(view["config_topic"], json.dumps(view["config"], ensure_ascii=False))
            changed += 1
        publisher.publish(view["attributes_topic"], json.dumps(view["attributes"], ensure_ascii=False, default=str))
        publisher.publish(view["state_topic"], view["state"])
    for key in pushed:
        if key not in current and "/" in key:
            publisher.publish(f"{discovery_prefix()}/{key}/config", "")   # leer = Sensor abmelden
            removed += 1
    return {"current": current, "changed": changed, "removed": removed}


def remove_all(publisher: Publisher, pushed: dict[str, str]) -> int:
    """Alle angemeldeten Sensoren abmelden (Wechsel zurück zu REST)."""
    count = 0
    for key in pushed:
        if "/" in key:
            publisher.publish(f"{discovery_prefix()}/{key}/config", "")
            count += 1
    return count
