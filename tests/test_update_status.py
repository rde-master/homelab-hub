import respx
from httpx import Response

from app import models, settings, update_status
from tests.conftest import make_entry

DASH_BASE = "http://ludash.invalid:3001"
DOCKHAND_BASE = "http://dockhand.invalid:3000"


def _csrf():
    return Response(200, json={"status": "ok"}, headers={"set-cookie": "ludash_csrf=csrf-1; Path=/"})


def _dashboard(systems, label="ludash"):
    dashboard_id = models.create_dashboard(
        kind="linux_update_dashboard", label=label, url=DASH_BASE, username="admin",
        secret=settings.encrypt_secret("pw"), verify_tls=0, enabled=1,
    )
    respx.get(f"{DASH_BASE}/api/health").mock(return_value=_csrf())
    respx.post(f"{DASH_BASE}/api/auth/login").mock(return_value=Response(200, json={"status": "ok"}))
    respx.get(f"{DASH_BASE}/api/systems").mock(return_value=Response(200, json={"systems": systems}))
    return dashboard_id


def _container(cid, name, image="img:latest", port=None, state="running"):
    ports = [{"IP": "0.0.0.0", "PrivatePort": port, "PublicPort": port, "Type": "tcp"}] if port else []
    return {"id": cid, "name": name, "image": image, "state": state, "ports": ports}


def _pending(cid, name, image="img:latest", has_update=True):
    return {"containerId": cid, "containerName": name, "currentImage": image, "checkedAt": "now",
            "hasImageUpdate": has_update, "pinnedToDigest": not has_update}


def _dockhand(envs):
    """envs: {id: {"name", "host", "containers": [...], "pending": [...]}} — legt Verbindung und Antworten an."""
    connection_id = models.create_dockhand_connection(
        label="dh1", url=DOCKHAND_BASE, secret=settings.encrypt_secret("dh_x"), verify_tls=0, enabled=1,
    )
    _dockhand_routes(envs)
    return connection_id


def _dockhand_routes(envs):
    respx.get(f"{DOCKHAND_BASE}/api/environments").mock(return_value=Response(200, json=[
        {"id": i, "name": e["name"], "host": e.get("host"), "publicIp": e.get("host")} for i, e in envs.items()]))
    for i, e in envs.items():
        respx.get(f"{DOCKHAND_BASE}/api/containers/pending-updates", params={"env": str(i)}).mock(
            return_value=e.get("pending_response") or Response(200, json={"environmentId": i, "pendingUpdates": e.get("pending", [])}))
        respx.get(f"{DOCKHAND_BASE}/api/containers", params={"env": str(i), "all": "true"}).mock(
            return_value=e.get("containers_response") or Response(200, json=e.get("containers", [])))


def test_no_data_before_first_refresh():
    entry = {"name": "a.invalid", "target_address": "10.0.0.1", "options": None}
    assert update_status.host_update_count(entry) is None
    assert update_status.host_container_updates(entry) is None
    assert update_status.service_has_update(entry) is None
    assert update_status.last_refresh() is None
    assert update_status.status()["loaded"] is False


def test_service_has_update_none_without_dockhand_link():
    assert update_status.service_has_update({"options": None}) is None


@respx.mock
def test_refresh_populates_host_update_info():
    _dashboard([{"id": 1, "hostname": "NAS.int.invalid", "name": "nas", "updateCount": 3, "securityCount": 2,
                 "needsReboot": 1, "isReachable": 1, "cacheTimestamp": "2026-01-01 10:00:00",
                 "lastCheck": {"status": "success", "error": None}}])

    result = update_status.refresh()

    assert result["errors"] == []
    entry = {"name": "nas.int.invalid", "target_address": "10.0.0.5", "options": None}   # Groß-/Kleinschreibung egal
    assert update_status.host_update_count(entry) == 3
    info = update_status.host_update_info(entry)
    assert info["security"] == 2 and info["reboot"] is True and info["system"] == "nas"
    assert update_status.last_refresh() is not None


@respx.mock
def test_refresh_reports_zero_for_matched_host_without_updates():
    _dashboard([{"id": 1, "hostname": "10.0.0.5", "name": "nas", "updateCount": 0}])
    update_status.refresh()
    entry = {"name": "nas.int.invalid", "target_address": "10.0.0.5", "options": None}
    assert update_status.host_update_count(entry) == 0


@respx.mock
def test_refresh_unmatched_host_returns_none_and_is_listed_as_unassigned():
    _dashboard([{"id": 1, "hostname": "other.invalid", "name": "other", "updateCount": 5}])
    update_status.refresh()
    entry = make_entry(type="host", name="nas.int.example.invalid", target_address="10.0.0.5", target_port=None, scheme=None)
    assert update_status.host_update_count(entry) is None
    status = update_status.status(models.list_entries())
    assert status["systems"] == 1 and status["unassigned_systems"] == [{"name": "other", "count": 5}]


@respx.mock
def test_refresh_populates_service_dockhand_update():
    connection_id = _dockhand({1: {"name": "env1", "containers": [_container("c1", "nginx"), _container("c2", "redis")],
                                   "pending": [_pending("c1", "nginx"), _pending("c2", "redis", has_update=False)]}})

    update_status.refresh()

    linked = lambda cid: {"options": {"dockhand_connection_id": connection_id, "dockhand_container_id": cid}}  # noqa: E731
    assert update_status.service_has_update(linked("c1")) is True
    assert update_status.service_has_update(linked("c2")) is False   # an Digest gebunden: kein Update
    assert update_status.service_has_update(linked("weg")) is None   # Container nicht (mehr) vorhanden
    assert update_status.service_container(linked("c1"))["image"] == "img:latest"


@respx.mock
def test_host_container_updates_by_link_and_by_address():
    connection_id = _dockhand({
        1: {"name": "Socket", "host": None, "containers": [_container("a1", "n8n"), _container("a2", "mealie")],
            "pending": [_pending("a1", "n8n", "n8nio/n8n:latest@sha256:abc")]},
        2: {"name": "NAS", "host": "10.0.0.5", "containers": [_container("b1", "immich")], "pending": []},
    })
    update_status.refresh()

    linked = {"name": "docker.int.invalid", "target_address": "10.0.0.9",
              "options": {"docker_connection_id": connection_id, "docker_environment_id": 1}}
    found = update_status.host_container_updates(linked)
    assert found["count"] == 1 and found["total"] == 2 and found["linked"] is True
    assert found["containers"] == [{"name": "n8n", "image": "n8nio/n8n:latest", "id": "a1"}]   # Digest abgeschnitten

    by_address = {"name": "nas.int.invalid", "target_address": "10.0.0.5", "options": None}
    found = update_status.host_container_updates(by_address)
    assert found["environment"] == "NAS" and found["count"] == 0 and found["linked"] is False

    assert update_status.host_container_updates({"name": "x.invalid", "target_address": "10.0.0.77", "options": None}) is None


@respx.mock
def test_one_failing_environment_does_not_hide_the_others():
    connection_id = _dockhand({
        1: {"name": "aus", "pending_response": Response(500, json={"error": "offline"}),
            "containers_response": Response(500, json={"error": "offline"})},
        2: {"name": "an", "containers": [_container("c1", "nginx")], "pending": [_pending("c1", "nginx")]},
    })

    result = update_status.refresh()

    assert len(result["errors"]) == 1 and "aus" in result["errors"][0] and update_status.errors() == result["errors"]
    entry = {"options": {"dockhand_connection_id": connection_id, "dockhand_container_id": "c1"}}
    assert update_status.service_has_update(entry) is True


@respx.mock
def test_failed_refresh_keeps_last_known_state():
    _dashboard([{"id": 1, "hostname": "10.0.0.5", "name": "nas", "updateCount": 7}], label="ludash-down")
    update_status.refresh()
    respx.get(f"{DASH_BASE}/api/systems").mock(return_value=Response(500, json={"error": "kaputt"}))

    result = update_status.refresh()

    assert len(result["errors"]) == 1 and result["errors"][0].count("ludash-down") == 1
    assert update_status.host_update_count({"name": "nas.invalid", "target_address": "10.0.0.5", "options": None}) == 7


@respx.mock
def test_refresh_skips_unreachable_connection_and_reports_error():
    models.create_dashboard(
        kind="linux_update_dashboard", label="ludash-down", url=DASH_BASE, username="admin",
        secret=settings.encrypt_secret("pw"), verify_tls=0, enabled=1,
    )
    respx.get(f"{DASH_BASE}/api/health").mock(return_value=Response(500))

    result = update_status.refresh()

    assert len(result["errors"]) == 1
    assert "ludash-down" in result["errors"][0]


@respx.mock
def test_recreated_container_is_relinked_by_remembered_name():
    envs = {1: {"name": "env1", "containers": [_container("old-id", "nginx")], "pending": []},
            2: {"name": "env2", "containers": [_container("x1", "nginx")], "pending": []}}
    connection_id = _dockhand(envs)
    entry = make_entry(options={"dockhand_connection_id": connection_id, "dockhand_container_id": "old-id"})

    update_status.refresh()   # merkt sich Namen und Umgebung
    opts = update_status._entry_options(models.get_entry(entry["id"]))
    assert opts["dockhand_container_name"] == "nginx" and opts["dockhand_environment_id"] == 1

    # Image-Update: Container neu angelegt → neue ID; gleichnamiger Container in env2 darf nicht gewinnen
    envs[1]["containers"] = [_container("new-id", "nginx")]
    envs[1]["pending"] = [_pending("new-id", "nginx")]
    _dockhand_routes(envs)
    result = update_status.refresh()

    assert result["healed"] == [{"name": entry["name"], "container": "nginx", "environment": "env1"}]
    fresh = models.get_entry(entry["id"])
    assert update_status._entry_options(fresh)["dockhand_container_id"] == "new-id"
    assert update_status.service_has_update(fresh) is True


@respx.mock
def test_old_link_without_name_is_found_by_service_name_or_port():
    host = make_entry(type="host", name="host.nas.int.example.invalid", target_address="10.0.0.5", target_port=None, scheme=None)
    connection_id = _dockhand({3: {"name": "NAS", "host": "10.0.0.5", "containers": [
        _container("s1", "immich_server", port=2283), _container("s2", "immich_redis"),
        _container("s3", "ddns-updater-1"), _container("s4", "proxy", port=80)], "pending": []}})
    stale = lambda cid: {"dockhand_connection_id": connection_id, "dockhand_container_id": cid}  # noqa: E731
    by_name = make_entry(name="ddns-updater-1.int.example.invalid", target_address="10.0.0.5", target_port=80, options=stale("weg1"))
    by_port = make_entry(name="immich.int.example.invalid", target_address="10.0.0.5", target_port=2283, options=stale("weg2"))
    unclear = make_entry(name="wiki.int.example.invalid", target_address="10.0.0.5", target_port=80, options=stale("weg3"))

    healed = update_status.refresh()["healed"]

    ids = {e["name"].split(".")[0]: update_status._entry_options(models.get_entry(e["id"]))["dockhand_container_id"]
           for e in (by_name, by_port, unclear)}
    # Name schlägt Port (Port 80 gehört dem Proxy); ohne passenden Namen bleibt die Verknüpfung unangetastet
    assert ids == {"ddns-updater-1": "s3", "immich": "s1", "wiki": "weg3"}
    assert len(healed) == 2 and host["id"]


def _linked(connection_id, name="nginx", env=1, cid="old-id"):
    return {"dockhand_connection_id": connection_id, "dockhand_container_id": cid,
            "dockhand_container_name": name, "dockhand_environment_id": env}


@respx.mock
def test_stale_update_notice_of_the_old_container_does_not_pin_the_link():
    """Nach einem Update über die Schnittstelle führt Dockhand „Update verfügbar“ weiter unter der alten
    Container-ID. Die Verknüpfung gilt dem Namen — und die alte Meldung nicht dem neuen Container."""
    connection_id = _dockhand({1: {"name": "env1", "host": "10.0.0.5",
                                   "containers": [_container("new-id", "nginx"), _container("r1", "redis")],
                                   "pending": [_pending("old-id", "nginx"), _pending("r1", "redis")]}})
    entry = make_entry(options=_linked(connection_id))
    host = {"name": "h.invalid", "target_address": "10.0.0.5", "options": None}

    result = update_status.refresh()

    container = update_status.service_container(models.get_entry(entry["id"]))
    assert container["id"] == "new-id" and container["state"] == "running" and container["has_update"] is False
    assert update_status._entry_options(models.get_entry(entry["id"]))["dockhand_container_id"] == "new-id"
    assert [h["name"] for h in result["healed"]] == [entry["name"]]
    assert [c["name"] for c in update_status.host_container_updates(host)["containers"]] == ["redis"]   # nur das echte


@respx.mock
def test_link_survives_a_refresh_in_the_middle_of_a_recreate():
    """Dockhand benennt den alten Container kurz in „<name>-old“ um, bevor der neue entsteht."""
    envs = {1: {"name": "env1", "containers": [_container("old-id", "nginx-old", state="exited")], "pending": []}}
    connection_id = _dockhand(envs)
    entry = make_entry(options=_linked(connection_id))

    update_status.refresh()   # mitten im Update: nur der umbenannte alte Container ist da

    assert update_status._entry_options(models.get_entry(entry["id"])) == _linked(connection_id)   # nichts umgeschrieben
    envs[1]["containers"] = [_container("new-id", "nginx")]
    _dockhand_routes(envs)
    update_status.refresh()
    assert update_status._entry_options(models.get_entry(entry["id"])) == _linked(connection_id, cid="new-id")
    assert update_status.service_container(models.get_entry(entry["id"]))["name"] == "nginx"


@respx.mock
def test_link_follows_a_renamed_container_and_works_without_an_id():
    envs = {1: {"name": "env1", "containers": [_container("c1", "web"), _container("c2", "db")], "pending": []}}
    connection_id = _dockhand(envs)
    renamed = make_entry(name="a.int.example.invalid", options=_linked(connection_id, name="nginx", cid="c1"))
    no_id = make_entry(name="b.int.example.invalid", options=_linked(connection_id, name="db", cid=None))

    assert update_status.refresh()["healed"] == [{"name": no_id["name"], "container": "db", "environment": "env1"}]

    assert update_status._entry_options(models.get_entry(renamed["id"])) == _linked(connection_id, name="web", cid="c1")
    assert update_status._entry_options(models.get_entry(no_id["id"])) == _linked(connection_id, name="db", cid="c2")


def test_link_options_take_name_and_environment_only_together_and_only_if_plausible():
    full = update_status.link_options("3", " abc ", "/immich_server", "7")
    assert full == {"dockhand_connection_id": 3, "dockhand_container_id": "abc",
                    "dockhand_container_name": "immich_server", "dockhand_environment_id": 7}
    for name, env in (("immich_server", ""), ("", "7"), ("a b", "7"), ("x:y", "7"), ("ok", "sieben")):
        opts = update_status.link_options(3, "abc", name, env)
        assert opts["dockhand_container_name"] is None and opts["dockhand_environment_id"] is None
        assert opts["dockhand_container_id"] == "abc"
    assert update_status.link_options("", "abc")["dockhand_container_id"] is None      # ohne Verbindung keine Verknüpfung
    assert update_status.link_options(3, "")["dockhand_connection_id"] is None
    assert update_status.same_id("0c72bd2e8d7e", "0c72bd2e8d7e876f11f9") and not update_status.same_id("c1", "c11")


def test_saving_a_stale_form_keeps_the_stored_link():
    stored = _linked(1, cid="new-id")
    assert update_status.keep_link(stored, {**_linked(1, cid="old-id"), "websockets": True}) == {**stored, "websockets": True}
    # alte Seite ohne Namen: dieselbe ID → Name und Umgebung bleiben
    short = {"dockhand_connection_id": 1, "dockhand_container_id": "new-id",
             "dockhand_container_name": None, "dockhand_environment_id": None}
    assert update_status.keep_link(stored, short) == stored
    # anderer Container oder gelöste Verknüpfung: das Formular gilt
    other = _linked(1, name="redis", cid="r1")
    assert update_status.keep_link(stored, other) == other
    assert update_status.keep_link(stored, update_status.link_options(None, None))["dockhand_container_name"] is None
