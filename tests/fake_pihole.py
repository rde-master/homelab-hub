"""Im Speicher nachgebildetes Pi-hole (v6-API) für Tests des Pi-hole-Syncs.
Bildet nur ab, was Homelab Hub nutzt — inklusive URL-kodierter Pfade (Regex-
Domains mit „/“) und eigener Gruppen-IDs je Instanz."""
from __future__ import annotations

import copy
import json
from urllib.parse import unquote

import httpx


class FakePihole:
    def __init__(self, groups=None, lists=None, domains=None, clients=None, config=None, version=None,
                 gravity_last=1_700_000_000, blocked=100_000):
        self.groups = copy.deepcopy(groups or [{"id": 0, "name": "Default", "comment": "The default group", "enabled": True}])
        self.lists = copy.deepcopy(lists or [])
        self.domains = copy.deepcopy(domains or [])
        self.clients = copy.deepcopy(clients or [])
        self.config = copy.deepcopy(config or {"dns": {"upstreams": ["9.9.9.9"], "hosts": []}})
        self.version = version or {
            "core": {"local": {"version": "v6.4.1"}, "remote": {"version": "v6.4.1"}},
            "web": {"local": {"version": "v6.5"}, "remote": {"version": "v6.5"}},
            "ftl": {"local": {"version": "v6.6"}, "remote": {"version": "v6.6"}},
            "docker": {"local": None, "remote": None},
        }
        self.gravity_last = gravity_last
        self.blocked = blocked
        self.gravity_runs = 0
        self.writes: list[tuple[str, str]] = []
        self.sessions_open = 0
        self._next_id = 100

    # --- Hilfen ---
    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    def client(self, base_url: str) -> httpx.Client:
        return httpx.Client(base_url=base_url, transport=httpx.MockTransport(self.handle))

    @staticmethod
    def _json(data, status=200):
        return httpx.Response(status, json=data)

    def handle(self, request: httpx.Request) -> httpx.Response:
        raw = request.url.raw_path.decode().split("?", 1)[0]
        parts = [unquote(p) for p in raw.strip("/").split("/")]  # ["api", ...]
        method = request.method
        body = json.loads(request.content) if request.content else {}
        params = dict(request.url.params)
        res = parts[1] if len(parts) > 1 else ""

        if res == "auth":
            if method == "POST":
                self.sessions_open += 1
                return self._json({"session": {"sid": "sid", "csrf": "csrf"}})
            self.sessions_open -= 1
            return httpx.Response(204)
        if request.headers.get("X-FTL-SID") != "sid":
            return self._json({"error": {"message": "Unauthorized"}}, 401)
        if method != "GET":
            self.writes.append((method, "/".join(parts[1:])))

        if res == "groups":
            if method == "GET":
                return self._json({"groups": self.groups})
            if method == "POST":
                self.groups.append({"id": self._id(), "name": body["name"], "comment": body.get("comment"),
                                    "enabled": body.get("enabled", True)})
                return self._json({}, 201)
            group = next(g for g in self.groups if g["name"] == parts[2])
            if method == "PUT":
                group.update(name=body["name"], comment=body.get("comment"), enabled=body.get("enabled", True))
                return self._json({})
            self.groups.remove(group)
            return httpx.Response(204)

        if res == "lists":
            if method == "GET":
                return self._json({"lists": self.lists})
            if method == "POST":
                self.lists.append({"id": self._id(), "address": body["address"], "type": params["type"],
                                   "comment": body.get("comment"), "groups": body.get("groups", [0]),
                                   "enabled": body.get("enabled", True), "status": 0})
                return self._json({}, 201)
            item = next(a for a in self.lists if a["address"] == parts[2] and a["type"] == params["type"])
            if method == "PUT":
                item.update(comment=body.get("comment"), groups=body["groups"], enabled=body["enabled"])
                return self._json({})
            self.lists.remove(item)
            return httpx.Response(204)

        if res == "domains":
            if method == "GET":
                return self._json({"domains": self.domains})
            dtype, kind = parts[2], parts[3]
            if method == "POST":
                self.domains.append({"id": self._id(), "domain": body["domain"], "type": dtype, "kind": kind,
                                     "comment": body.get("comment"), "groups": body.get("groups", [0]),
                                     "enabled": body.get("enabled", True)})
                return self._json({}, 201)
            item = next(d for d in self.domains if d["domain"] == parts[4] and d["type"] == dtype and d["kind"] == kind)
            if method == "PUT":
                item.update(comment=body.get("comment"), groups=body["groups"], enabled=body["enabled"])
                return self._json({})
            self.domains.remove(item)
            return httpx.Response(204)

        if res == "clients":
            if method == "GET":
                return self._json({"clients": self.clients})
            if method == "POST":
                self.clients.append({"id": self._id(), "client": body["client"], "comment": body.get("comment"),
                                     "groups": body.get("groups", [0])})
                return self._json({}, 201)
            item = next(c for c in self.clients if c["client"] == parts[2])
            if method == "PUT":
                item.update(comment=body.get("comment"), groups=body["groups"])
                return self._json({})
            self.clients.remove(item)
            return httpx.Response(204)

        if res == "config":
            if method == "GET":
                return self._json({"config": self.config})
            for section, values in body["config"].items():
                _merge(self.config.setdefault(section, {}), values)
            return self._json({"config": self.config})

        if res == "info" and parts[2] == "version":
            return self._json({"version": self.version})
        if res == "stats" and parts[2] == "summary":
            return self._json({"gravity": {"domains_being_blocked": self.blocked, "last_update": self.gravity_last}})
        if res == "action" and parts[2] == "gravity":
            self.gravity_runs += 1
            return httpx.Response(200, text="  [i] Neutrino emissions detected...\n\x1b[32m  [✓] Done.\x1b[0m\n",
                                  headers={"content-type": "text/plain"})
        return self._json({"error": {"message": "not found"}}, 404)


def _merge(target: dict, values: dict) -> None:
    for key, value in values.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = value
