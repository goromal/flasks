import os
import socket
import sys
import threading

import pytest
from flask import Flask, Response, jsonify, request
from werkzeug.serving import make_server

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from latest import LatestVersion
from nexus import create_app
from roster import Roster
from spokes import Spokes


class FakeLatest:
    def __init__(self, value="1.3.0"):
        self.value = value

    def get(self):
        return self.value


CHANGES = [{"text": "Fix a thing", "pr": 7, "pr_url": "u", "date": "2026-10-24T00:00:00Z", "version": "1.3.0"}]


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeSpokes:
    """Serves several fake anix-upgrade-ui instances under /<host>/... on one port."""

    def __init__(self):
        self.state = {}  # host -> {"status", "run_id"}
        self.runs = []  # (host, payload)
        self.reboots = []  # hosts
        self.checks = {}  # host -> bitd checks overriding the default single pass
        self.health_calls = []  # hosts
        self.health_page = None
        app = Flask("fake-spokes")

        @app.before_request
        def check_host_header():
            host = request.path.split("/")[1]
            assert request.headers["Host"] == f"{host}.local"

        @app.route("/<host>/")
        def home(host):
            return "home"

        @app.route("/<host>/anix-upgrade/status")
        def status(host):
            st = self.state.get(host, {"status": "idle", "run_id": None})
            body = dict(st, version="1.2.3", meta="meta-" + host)
            if host != "jetson":  # jetson plays a spoke from before uptime reporting
                body["uptime_s"] = 93784
                body["upgraded_s"] = 7200
            return jsonify(body)

        @app.route("/<host>/anix-upgrade/api/v1/run", methods=["POST"])
        def run(host):
            st = self.state.get(host, {})
            if st.get("status") == "running":
                return jsonify({"error": "Upgrade already in progress"}), 409
            self.runs.append((host, request.get_json()))
            run_id = f"run-{host}"
            self.state[host] = {"status": "running", "run_id": run_id}
            return jsonify({"started": True, "run_id": run_id}), 202

        @app.route("/<host>/anix-upgrade/api/v1/stream/<run_id>")
        def stream(host, run_id):
            def gen():
                yield f"data: building {host} {run_id}\n\n"
                yield "data: [DONE]\n\n"
            return Response(gen(), mimetype="text/event-stream")

        @app.route("/<host>/anix-upgrade/api/v1/reboot", methods=["POST"])
        def reboot(host):
            if host == "old-box":
                return "Not Found", 404
            if self.state.get(host, {}).get("status") == "running":
                return jsonify({"error": "An upgrade is running; reboot after it finishes"}), 409
            self.reboots.append(host)
            return jsonify({"rebooting": True, "delay_s": 3}), 202

        @app.route("/<host>/anix-upgrade/api/v1/health")
        def health(host):
            if host == "old-box":
                return "Not Found", 404
            if host == "jetson":
                return jsonify({"error": "bitd is not installed on this machine"}), 404
            self.health_calls.append(host)
            return jsonify({"checks": self.checks.get(host, [{"name": "internet", "state": "STATE_PASSED"}]),
                            "page": self.health_page})

        self.port = _free_port()
        self.server = make_server("127.0.0.1", self.port, app, threaded=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.dead_port = _free_port()
        # Hosts that stop answering mid-test, as after a reboot.
        self.stopped = set()

    def base_url(self, host, ip=None):
        if host.startswith("down") or host in self.stopped:
            return f"http://127.0.0.1:{self.dead_port}/{host}"
        return f"http://127.0.0.1:{self.port}/{host}"

    def close(self):
        self.server.shutdown()


@pytest.fixture
def fake():
    f = FakeSpokes()
    yield f
    f.close()


@pytest.fixture
def client(tmp_path, fake):
    state = str(tmp_path / "state")
    Roster(state).merge({
        "ats": {"ip": "192.0.2.10", "ips": ["192.0.2.10", "192.0.2.11"], "home": "/", "upgrade": "/anix-upgrade/"},
        "jetson": {"ip": "192.0.2.20", "home": "/", "upgrade": "/anix-upgrade/"},
        "pi": {"ip": "fe80::3", "home": "/", "upgrade": None},
        "down-box": {"ip": "192.0.2.30", "home": "/", "upgrade": "/anix-upgrade/"},
        "old-box": {"ip": "192.0.2.40", "home": "/", "upgrade": "/anix-upgrade/"},
    })
    app = create_app(
        state_dir=state,
        self_host="ats",
        spokes=Spokes(base_url=fake.base_url, timeout=1.0),
        latest=FakeLatest(),
        changes=FakeLatest(CHANGES),
    )
    return app.test_client()


def by_host(resp):
    return {m["host"]: m for m in resp.get_json()["machines"]}


def test_index(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Nexus" in resp.data


def test_machines_status_and_home_links(client):
    resp = client.get("/api/machines")
    ms = by_host(resp)
    assert resp.get_json()["machines"][0]["host"] == "ats"  # hub first

    assert ms["ats"]["is_self"] is True
    assert ms["ats"]["home_url"] == "https://192.0.2.10/"
    assert ms["ats"]["mdns_url"] == "https://ats.local/"
    assert ms["ats"]["ip_url"] == "https://192.0.2.10/"
    assert ms["ats"]["other_ips"] == [{"ip": "192.0.2.11", "url": "https://192.0.2.11/"}]
    assert ms["jetson"]["other_ips"] == []  # roster entries from before `ips` existed
    assert ms["ats"]["online"] is True
    assert ms["ats"]["version"] == "1.2.3"
    assert ms["ats"]["behind_latest"] is True  # fake spokes report 1.2.3, master is 1.3.0
    assert ms["pi"]["behind_latest"] is None  # no upgrade UI, no version
    assert ms["ats"]["upgrade_status"] == "idle"
    assert ms["ats"]["uptime_s"] == 93784
    assert ms["jetson"]["uptime_s"] is None  # older spoke omits it
    assert ms["pi"]["uptime_s"] is None  # no upgrade UI to ask
    assert ms["down-box"]["uptime_s"] is None
    assert ms["ats"]["upgraded_s"] == 7200
    assert ms["ats"]["last_upgraded"]  # remembered for when it goes offline
    assert ms["jetson"]["upgraded_s"] is None  # older spoke omits it
    assert ms["jetson"]["last_upgraded"] is None

    assert ms["jetson"]["home_url"] == "https://192.0.2.20/"
    assert ms["jetson"]["ip_url"] == "https://192.0.2.20/"
    assert ms["jetson"]["mdns"] == "jetson.local"

    assert ms["pi"]["online"] is True
    assert ms["pi"]["can_upgrade"] is False
    assert ms["pi"]["ip_url"] is None  # IPv6 link-local: no clickable URL
    assert ms["pi"]["home_url"] == "https://pi.local/"  # falls back to mDNS

    assert ms["down-box"]["online"] is False


def test_upgrade_fans_out_with_single_source(client, fake):
    resp = client.post("/api/upgrade", json={
        "hosts": ["ats", "jetson.local", "pi", "down-box", "ghost"],
        "branch": "dev/x", "source": "/ignored", "boot": True,
    })
    assert resp.status_code == 200
    results = resp.get_json()["results"]
    assert results["ats"] == {"started": True, "run_id": "run-ats"}
    assert results["jetson"]["started"] is True
    assert "No upgrade UI" in results["pi"]["error"]
    assert "unreachable" in results["down-box"]["error"]
    assert results["ghost"]["error"] == "Unknown machine"
    assert sorted(fake.runs) == [
        ("ats", {"branch": "dev/x", "boot": True}),
        ("jetson", {"branch": "dev/x", "boot": True}),
    ]
    assert by_host(client.get("/api/machines"))["jetson"]["upgrade_status"] == "running"


def test_upgrade_busy_reports_409(client, fake):
    fake.state["jetson"] = {"status": "running", "run_id": "old"}
    results = client.post("/api/upgrade", json={"hosts": ["jetson"]}).get_json()["results"]
    assert results["jetson"]["error"] == "Upgrade already in progress"


def test_upgrade_requires_hosts(client):
    assert client.post("/api/upgrade", json={}).status_code == 400


def test_stream_proxies_current_run(client, fake):
    fake.state["jetson"] = {"status": "running", "run_id": "abc"}
    resp = client.get("/api/stream/jetson")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "data: building jetson abc" in body
    assert "[DONE]" in body


def test_stream_errors(client):
    assert client.get("/api/stream/pi").status_code == 404  # no upgrade UI
    assert client.get("/api/stream/ats").status_code == 404  # no runs yet
    assert client.get("/api/stream/down-box").status_code == 503


def test_forget(client):
    assert client.post("/api/forget/down-box").status_code == 200
    assert "down-box" not in by_host(client.get("/api/machines"))
    assert client.post("/api/forget/down-box").status_code == 404


def test_default_base_url_prefers_ipv4():
    from spokes import default_base_url
    assert default_base_url("ats", "192.0.2.10") == "http://192.0.2.10"
    assert default_base_url("ats", "fe80::1") == "http://ats.local"
    assert default_base_url("ats") == "http://ats.local"


def test_machines_reports_latest_master_version(client):
    assert client.get("/api/machines").get_json()["latest"] == "1.3.0"


def test_changelog(client):
    assert client.get("/api/changelog").get_json() == {"changes": CHANGES}


def test_machines_latest_unknown(tmp_path, fake):
    state = str(tmp_path / "state")
    Roster(state).merge({"ats": {"ip": "192.0.2.10", "home": "/", "upgrade": "/anix-upgrade/"}})
    app = create_app(
        state_dir=state,
        self_host="ats",
        spokes=Spokes(base_url=fake.base_url, timeout=1.0),
        latest=FakeLatest(None),
        changes=FakeLatest(None),
    )
    data = app.test_client().get("/api/machines").get_json()
    assert data["latest"] is None
    assert data["machines"][0]["behind_latest"] is None


def test_health_proxies_spoke_checks(client):
    resp = client.get("/api/health/ats.local")
    assert resp.status_code == 200
    assert resp.get_json() == {"host": "ats", "checks": [{"name": "internet", "state": "STATE_PASSED"}], "page": None}


@pytest.mark.parametrize("page,linked", [("/bit/", "/bit/"), ("//evil/", None), ("javascript:x", None), (3, None)])
def test_health_links_only_to_a_page_on_the_spoke(client, fake, page, linked):
    fake.health_page = page
    assert client.get("/api/health/ats").get_json()["page"] == linked


def test_health_errors(client):
    assert client.get("/api/health/pi").status_code == 404  # no upgrade UI
    assert client.get("/api/health/ghost").status_code == 404
    resp = client.get("/api/health/jetson")  # spoke without bitd
    assert resp.status_code == 404
    assert "not installed" in resp.get_json()["error"]
    assert client.get("/api/health/down-box").status_code == 503
    resp = client.get("/api/health/old-box")  # spoke predates the health API
    assert resp.status_code == 404
    assert "upgrade it" in resp.get_json()["error"]


def test_reboot_proxies_to_spoke(client, fake):
    resp = client.post("/api/reboot/jetson.local")
    assert resp.status_code == 202
    assert resp.get_json() == {"rebooting": "jetson"}
    assert fake.reboots == ["jetson"]


def test_rebooting_survives_probes_before_the_machine_goes_down(client, fake):
    client.post("/api/reboot/jetson")
    # It still answers for a few seconds after accepting the reboot.
    assert by_host(client.get("/api/machines"))["jetson"]["boot_state"] == "ready"
    fake.stopped.add("jetson")
    assert by_host(client.get("/api/machines"))["jetson"]["boot_state"] == "rebooting"
    fake.stopped.discard("jetson")
    assert by_host(client.get("/api/machines"))["jetson"]["boot_state"] == "ready"
    # Back up: a later outage is no longer a requested reboot.
    fake.stopped.add("jetson")
    assert by_host(client.get("/api/machines"))["jetson"]["boot_state"] == "offline"


def test_reboot_errors(client, fake):
    assert client.post("/api/reboot/pi").status_code == 404  # no upgrade UI
    assert client.post("/api/reboot/ghost").status_code == 404
    assert client.post("/api/reboot/down-box").status_code == 503
    resp = client.post("/api/reboot/old-box")  # spoke predates the reboot API
    assert resp.status_code == 404
    assert "upgrade it" in resp.get_json()["error"]
    fake.state["ats"] = {"status": "running", "run_id": "run-ats"}
    resp = client.post("/api/reboot/ats")
    assert resp.status_code == 409
    assert "upgrade is running" in resp.get_json()["error"]
    assert fake.reboots == []


def test_machines_flags_hosts_missing_from_mdns(tmp_path, fake):
    # old-box answers on its IP but is no longer advertised (Avahi renamed it).
    browse = tmp_path / "fake-browse"
    browse.write_text(
        "#!/bin/sh\necho '=;eth0;IPv4;ats;_anix-nexus._tcp;local;ats.local;192.0.2.10;80;\"home=/\"'\n"
    )
    browse.chmod(0o755)
    state = str(tmp_path / "state")
    Roster(state).merge({"old-box": {"ip": "192.0.2.40", "home": "/", "upgrade": "/anix-upgrade/"}})
    app = create_app(
        state_dir=state,
        browse_cmd=[str(browse)],
        self_host="ats",
        spokes=Spokes(base_url=fake.base_url, timeout=1.0),
        latest=FakeLatest(),
        changes=FakeLatest(CHANGES),
    )
    ms = by_host(app.test_client().get("/api/machines"))
    assert ms["ats"]["advertised"] is True
    assert ms["old-box"]["advertised"] is False
    assert ms["old-box"]["online"] is True


def test_machines_advertised_unknown_without_discovery(client):
    assert by_host(client.get("/api/machines"))["jetson"]["advertised"] is None


def test_machines_summarize_recurring_checks(client, fake):
    fake.checks["ats"] = [
        {"name": "internet", "kind": "KIND_HEALTH", "state": "STATE_PASSED"},
        {"name": "systemd_units", "kind": "KIND_HEALTH", "state": "STATE_FAILED"},
        {"name": "avahi", "kind": "KIND_HEALTH", "state": "STATE_TIMED_OUT"},
        {"name": "fresh", "kind": "KIND_HEALTH", "state": "STATE_IDLE"},
        {"name": "sync_secrets", "kind": "KIND_HEALTH", "state": "STATE_WARNING"},
        # Regressions run only on request, so they do not count.
        {"name": "gpu", "kind": "KIND_REGRESSION", "state": "STATE_FAILED"},
    ]
    ms = by_host(client.get("/api/machines"))
    assert ms["ats"]["health"] == {
        "total": 5,
        "passing": 1,
        "failing": ["avahi", "systemd_units"],
        "warning": ["sync_secrets"],
    }
    assert ms["old-box"]["health"] is None  # spoke predates the health API
    assert ms["jetson"]["health"] is None  # no bitd
    assert ms["pi"]["health"] is None  # no upgrade UI
    assert ms["down-box"]["health"] is None


def test_health_summary_is_cached_and_refreshed_by_dialog(client, fake):
    client.get("/api/machines")
    client.get("/api/machines")
    assert fake.health_calls.count("ats") == 1  # second poll reused the summary
    fake.checks["ats"] = [{"name": "internet", "kind": "KIND_HEALTH", "state": "STATE_FAILED"}]
    assert by_host(client.get("/api/machines"))["ats"]["health"]["failing"] == []
    client.get("/api/health/ats")  # opening the Health dialog refreshes it
    assert by_host(client.get("/api/machines"))["ats"]["health"]["failing"] == ["internet"]


def test_machines_remember_last_online_and_version(tmp_path, fake):
    state = str(tmp_path / "state")
    Roster(state).merge({"down-box": {"ip": "192.0.2.30", "home": "/", "upgrade": "/anix-upgrade/"}})
    roster_file = Roster(state)
    roster_file.observe({"down-box": {"online": True, "version": "1.2.0"}})
    app = create_app(
        state_dir=state,
        self_host="ats",
        spokes=Spokes(base_url=fake.base_url, timeout=1.0),
        latest=FakeLatest(),
        changes=FakeLatest(CHANGES),
    )
    client = app.test_client()
    box = by_host(client.get("/api/machines"))["down-box"]
    assert box["online"] is False
    assert box["version"] is None
    assert box["last_version"] == "1.2.0"
    assert box["last_version_behind"] is True
    assert box["last_online"]


def test_machines_record_online_observations(client):
    ats = by_host(client.get("/api/machines"))["ats"]
    assert ats["last_version"] == "1.2.3"
    assert ats["last_online"]
