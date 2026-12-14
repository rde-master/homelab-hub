"""Home Assistant über MQTT: Discovery-Nachrichten, Übertragung, Wechsel des Wegs —
und die echte Verbindung gegen einen kleinen MQTT-Gegenpart im Test."""
import json
import re
import socket
import threading

import pytest
from fastapi.testclient import TestClient

from app import homeassistant, mqtt, settings
from app.main import app
from tests.conftest import make_entry


class MiniBroker:
    """Gerade genug MQTT 3.1.1: CONNECT → CONNACK, PUBLISH (QoS 1) → PUBACK, PING, DISCONNECT."""

    def __init__(self, refuse=False):
        self.refuse, self.messages, self.connects = refuse, [], []
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(5)
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _read(conn, n):
        data = b""
        while len(data) < n:
            chunk = conn.recv(n - len(data))
            if not chunk:
                raise ConnectionError
            data += chunk
        return data

    def _serve(self, conn):
        try:
            while True:
                first = self._read(conn, 1)[0]
                length, shift = 0, 0
                while True:
                    byte = self._read(conn, 1)[0]
                    length |= (byte & 127) << shift
                    shift += 7
                    if not byte & 128:
                        break
                body = self._read(conn, length) if length else b""
                kind = first >> 4
                if kind == 1:
                    self.connects.append(body)
                    conn.sendall(bytes([0x20, 2, 0, 5 if self.refuse else 0]))
                elif kind == 3:
                    topic_len = int.from_bytes(body[:2], "big")
                    topic = body[2:2 + topic_len].decode()
                    rest = body[2 + topic_len:]
                    qos = (first >> 1) & 3
                    if qos:
                        conn.sendall(bytes([0x40, 2]) + rest[:2])
                        rest = rest[2:]
                    self.messages.append((topic, rest.decode(), bool(first & 1)))
                elif kind == 12:
                    conn.sendall(bytes([0xD0, 0]))
                elif kind == 14:
                    return
        except (ConnectionError, OSError):
            pass
        finally:
            conn.close()

    def close(self):
        self.server.close()


@pytest.fixture
def broker():
    b = MiniBroker()
    yield b
    b.close()


def _use(broker):
    settings.set("ha_transport", "mqtt")
    settings.set("mqtt_host", "127.0.0.1")
    settings.set("mqtt_port", str(broker.port))
    settings.set("mqtt_username", "hub")
    settings.set("mqtt_password", settings.encrypt_secret("geheim"))
    settings.set("ha_enabled", "1")


def test_describe_builds_device_discovery():
    sensor = {"entity_id": "sensor.homelab_hub_updates", "state": 3,
              "attributes": {"friendly_name": "Homelab Hub Updates", "icon": "mdi:package-up", "state_class": "measurement", "liste": ["a"]}}
    view = mqtt.describe(sensor, "homelab_hub", 900, "https://hub.example")
    assert view["config_topic"] == "homeassistant/sensor/homelab_hub_updates/config"
    assert view["config"]["name"] == "Updates" and view["config"]["unique_id"] == "homelab_hub_updates"
    assert view["config"]["state_class"] == "measurement" and view["config"]["expire_after"] == 900
    assert view["config"]["device"]["identifiers"] == ["homelab_hub"] and view["config"]["device"]["configuration_url"] == "https://hub.example"
    assert view["state"] == "3" and view["attributes"] == {"liste": ["a"]}

    problem = mqtt.describe({"entity_id": "binary_sensor.homelab_hub_problem", "state": "on",
                             "attributes": {"friendly_name": "Homelab Hub Problem", "device_class": "problem"}}, "homelab_hub", 900)
    assert problem["config"]["payload_on"] == "on" and problem["config"]["device_class"] == "problem"
    assert problem["config_topic"].startswith("homeassistant/binary_sensor/")


def test_push_over_real_mqtt_connection_publishes_discovery_states_and_removals(broker):
    _use(broker)
    host = make_entry(type="host", name="host.nas.int.example.invalid", target_address="10.0.0.5", target_port=None, scheme=None)

    result = homeassistant.push()

    assert result["ok"] and result["transport"] == "mqtt" and result["error"] is None
    assert b"hub" in broker.connects[0] and b"geheim" in broker.connects[0]          # Anmeldung mitgeschickt
    topics = {t: p for t, p, _ in broker.messages}
    assert all(retained for _, _, retained in broker.messages)
    config = json.loads(topics["homeassistant/sensor/homelab_hub_status/config"])
    assert config["device"]["name"] == "Homelab Hub" and config["state_topic"] == "homelab_hub/homelab_hub_status/state"
    assert topics["homelab_hub/homelab_hub_status/state"] and "homeassistant/sensor/homelab_hub_maschine_nas/config" in topics
    assert "stand" in json.loads(topics["homelab_hub/homelab_hub_status/attributes"])

    # Im Takt: Discovery nur bei Änderung, Zustände immer
    broker.messages.clear()
    homeassistant.push(trigger="schedule")
    kinds = [t.rsplit("/", 1)[-1] for t, _, _ in broker.messages]
    assert "config" not in kinds and kinds.count("state") == result["entities"]

    # Maschine gelöscht → Sensor wird mit leerer Discovery-Nachricht abgemeldet
    from app import models
    models.delete_entry(host["id"])
    broker.messages.clear()
    assert homeassistant.push(trigger="schedule")["removed"] == 2          # die Maschine und ihr nun leerer Bereich
    assert ("homeassistant/sensor/homelab_hub_maschine_nas/config", "", True) in broker.messages


def test_rejected_login_and_unreachable_broker_are_reported(broker):
    _use(broker)
    broker.refuse = True
    result = homeassistant.push()
    assert not result["ok"] and "lehnt die Anmeldung ab" in result["error"]

    settings.set("mqtt_port", "1")
    assert "nicht erreichbar" in homeassistant.push()["error"]


def test_settings_page_switches_transport_and_clears_old_sensors(broker, capsys):
    _use(broker)
    homeassistant.push()
    assert homeassistant.memory()["pushed"]
    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": re.search(r"Passwort: (\S+)", capsys.readouterr().out).group(1)})
        page = client.get("/homeassistant").text
        assert 'value="mqtt" checked' in page and 'name="mqtt_host"' in page
        assert "MQTT-Broker 127.0.0.1 erreichbar" in client.post("/homeassistant/check", follow_redirects=True).text

        broker.messages.clear()
        client.post("/homeassistant/settings", data={"ha_transport": "rest", "mqtt_host": "127.0.0.1", "mqtt_port": str(broker.port),
                                                    "ha_push_minutes": "5", "ha_prefix": "homelab_hub"})
        # zurück zu REST: alle MQTT-Sensoren abgemeldet, Übertragung beginnt von vorn
        assert broker.messages and all(t.endswith("/config") and p == "" for t, p, _ in broker.messages)
        assert settings.get("ha_transport") == "rest" and homeassistant.memory()["pushed"] == {}
        assert settings.get("mqtt_password")                                         # leeres Feld = unverändert

        missing = client.post("/homeassistant/settings", data={"ha_transport": "mqtt", "mqtt_host": ""}, follow_redirects=True)
        assert "Für MQTT fehlt der Broker" in missing.text
