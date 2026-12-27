import json
import os
import stat
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import anix_upgrade_ui
from anix_upgrade_ui import create_app, read_upgraded, read_uptime, schedule_reboot


def make_fake_bin(tmp_path, script):
    path = tmp_path / "fake-upgrade"
    path.write_text("#!/bin/sh\n" + script + "\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def make_client(tmp_path, script="echo done"):
    app = create_app(
        subdomain="",
        upgrade_bin=make_fake_bin(tmp_path, script),
        state_dir=str(tmp_path / "state"),
    )
    return app.test_client()


def wait_status(client, want, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = client.get("/status").get_json()
        if data["status"] == want:
            return data
        time.sleep(0.05)
    pytest.fail(f"status never became {want}")


def test_index_returns_200(tmp_path):
    assert make_client(tmp_path).get("/").status_code == 200


def test_status_idle_initially(tmp_path):
    data = make_client(tmp_path).get("/status").get_json()
    assert data["running"] is False
    assert data["status"] == "idle"


def test_status_reports_uptime(tmp_path):
    app = create_app(
        upgrade_bin=make_fake_bin(tmp_path, "echo done"),
        state_dir=str(tmp_path / "state"),
        uptime=lambda: 93784,
    )
    assert app.test_client().get("/status").get_json()["uptime_s"] == 93784


def test_read_uptime(tmp_path):
    path = tmp_path / "uptime"
    path.write_text("93784.52 371234.10\n")
    assert read_uptime(str(path)) == 93784
    assert read_uptime(str(tmp_path / "missing")) is None
    (tmp_path / "empty").write_text("")
    assert read_uptime(str(tmp_path / "empty")) is None


def test_status_reports_time_since_upgrade(tmp_path):
    app = create_app(
        upgrade_bin=make_fake_bin(tmp_path, "echo done"),
        state_dir=str(tmp_path / "state"),
        upgraded=lambda: 7200,
    )
    assert app.test_client().get("/status").get_json()["upgraded_s"] == 7200


def test_read_upgraded_uses_the_newest_stamp(tmp_path):
    target = tmp_path / "system-42-link"
    target.write_text("")
    link = tmp_path / "system"
    os.symlink(str(target), str(link))
    stamp = tmp_path / ".anix-upgraded"
    stamp.write_text("")
    now = time.time()
    # The profile link's own mtime counts, not its target's.
    os.utime(str(target), (now - 99999, now - 99999))
    os.utime(str(link), (now - 3600, now - 3600), follow_symlinks=False)
    os.utime(str(stamp), (now - 7200, now - 7200))
    assert 3599 <= read_upgraded((str(stamp), str(link))) <= 3605
    # A no-op anix-upgrade run (no new generation) still counts.
    os.utime(str(stamp), (now - 60, now - 60))
    assert 59 <= read_upgraded((str(stamp), str(link))) <= 65
    assert 59 <= read_upgraded((str(tmp_path / "missing"), str(stamp))) <= 65
    assert read_upgraded((str(tmp_path / "missing"),)) is None


def test_run_returns_202_then_success(tmp_path):
    client = make_client(tmp_path)
    resp = client.post("/run", data={})
    assert resp.status_code == 202
    body = resp.get_json()
    assert body["started"] is True
    assert body["run_id"] is not None
    data = wait_status(client, "success")
    assert data["running"] is False


def test_run_while_running_returns_409(tmp_path):
    client = make_client(tmp_path, script="sleep 5")
    assert client.post("/run", data={}).status_code == 202
    assert client.post("/run", data={}).status_code == 409
    # cleanup: kill the sleeper
    state_file = tmp_path / "state" / "state.json"
    os.kill(json.loads(state_file.read_text())["pid"], 15)
    wait_status(client, "failed")


def test_run_passes_branch_and_flags(tmp_path):
    client = make_client(tmp_path, script='echo "ARGS:$@"')
    client.post("/run", data={"branch": "dev/foo", "local": "1", "boot": "1"})
    wait_status(client, "success")
    log = (tmp_path / "state" / "current.log").read_text()
    assert "ARGS:-b dev/foo --local --boot" in log


def test_run_version_takes_precedence_over_branch(tmp_path):
    client = make_client(tmp_path, script='echo "ARGS:$@"')
    client.post("/run", data={"version": "8.1.0", "branch": "dev/foo"})
    wait_status(client, "success")
    log = (tmp_path / "state" / "current.log").read_text()
    assert "ARGS:-v 8.1.0" in log
    assert "dev/foo" not in log


def test_stream_serves_finished_run(tmp_path):
    client = make_client(tmp_path, script="echo hello")
    client.post("/run", data={})
    wait_status(client, "success")
    resp = client.get("/stream")
    assert resp.content_type.startswith("text/event-stream")
    assert resp.headers["X-Accel-Buffering"] == "no"
    body = resp.get_data(as_text=True)
    assert "data: hello" in body
    assert "data: [UPGRADE SUCCESSFUL]" in body
    assert body.rstrip().endswith("data: [DONE]")


def test_log_download_no_run(tmp_path):
    resp = make_client(tmp_path).get("/log")
    assert resp.status_code == 200
    assert b"No log available" in resp.data


def test_log_download_after_run(tmp_path):
    client = make_client(tmp_path, script="echo hello-from-run")
    client.post("/run", data={})
    wait_status(client, "success")
    resp = client.get("/log")
    assert resp.status_code == 200
    assert b"hello-from-run" in resp.data


def test_list_dirs_works(tmp_path):
    client = make_client(tmp_path)
    (tmp_path / "subdir").mkdir()
    resp = client.post("/api/list-dirs", json={"path": str(tmp_path)})
    assert resp.status_code == 200
    assert "subdir" in resp.get_json()["dirs"]


# ── REST API (v1) ────────────────────────────────────────────────────────────

def test_api_run_returns_202_with_run_id(tmp_path):
    client = make_client(tmp_path)
    resp = client.post("/api/v1/run", json={})
    assert resp.status_code == 202
    data = resp.get_json()
    assert data["started"] is True
    assert data["run_id"] is not None
    wait_status(client, "success")


def test_api_run_source_is_api(tmp_path):
    client = make_client(tmp_path)
    client.post("/api/v1/run", json={})
    data = client.get("/status").get_json()
    assert data["source"] == "api"
    wait_status(client, "success")


def test_ui_run_source_is_ui(tmp_path):
    client = make_client(tmp_path)
    client.post("/run", data={})
    data = client.get("/status").get_json()
    assert data["source"] == "ui"
    wait_status(client, "success")


def test_api_run_while_running_returns_409(tmp_path):
    client = make_client(tmp_path, script="sleep 5")
    assert client.post("/api/v1/run", json={}).status_code == 202
    assert client.post("/api/v1/run", json={}).status_code == 409
    state_file = tmp_path / "state" / "state.json"
    os.kill(json.loads(state_file.read_text())["pid"], 15)
    wait_status(client, "failed")


def test_api_run_passes_branch_and_flags(tmp_path):
    client = make_client(tmp_path, script='echo "ARGS:$@"')
    client.post("/api/v1/run", json={"branch": "dev/foo", "local": True, "boot": True})
    wait_status(client, "success")
    log = (tmp_path / "state" / "current.log").read_text()
    assert "ARGS:-b dev/foo --local --boot" in log


def test_api_status_returns_state_for_valid_run_id(tmp_path):
    client = make_client(tmp_path)
    run_id = client.post("/api/v1/run", json={}).get_json()["run_id"]
    wait_status(client, "success")
    resp = client.get(f"/api/v1/status/{run_id}")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["run_id"] == run_id
    assert data["status"] == "success"
    assert data["running"] is False


def test_api_status_returns_404_for_unknown_run_id(tmp_path):
    resp = make_client(tmp_path).get("/api/v1/status/00000000-0000-0000-0000-000000000000")
    assert resp.status_code == 404


def test_api_status_returns_404_after_run_superseded(tmp_path):
    client = make_client(tmp_path)
    old_id = client.post("/api/v1/run", json={}).get_json()["run_id"]
    wait_status(client, "success")
    client.post("/api/v1/run", json={})
    wait_status(client, "success")
    assert client.get(f"/api/v1/status/{old_id}").status_code == 404


def test_api_stream_serves_finished_run(tmp_path):
    client = make_client(tmp_path, script="echo hello")
    run_id = client.post("/api/v1/run", json={}).get_json()["run_id"]
    wait_status(client, "success")
    resp = client.get(f"/api/v1/stream/{run_id}")
    assert resp.content_type.startswith("text/event-stream")
    body = resp.get_data(as_text=True)
    assert "data: hello" in body
    assert "data: [UPGRADE SUCCESSFUL]" in body
    assert body.rstrip().endswith("data: [DONE]")


def test_api_stream_returns_404_for_unknown_run_id(tmp_path):
    resp = make_client(tmp_path).get("/api/v1/stream/00000000-0000-0000-0000-000000000000")
    assert resp.status_code == 404


def test_api_log_returns_content_for_valid_run_id(tmp_path):
    client = make_client(tmp_path, script="echo api-log-test")
    run_id = client.post("/api/v1/run", json={}).get_json()["run_id"]
    wait_status(client, "success")
    resp = client.get(f"/api/v1/log/{run_id}")
    assert resp.status_code == 200
    assert b"api-log-test" in resp.data


def test_api_log_returns_404_for_unknown_run_id(tmp_path):
    resp = make_client(tmp_path).get("/api/v1/log/00000000-0000-0000-0000-000000000000")
    assert resp.status_code == 404


def health_client(tmp_path, script):
    path = tmp_path / "fake-bitctl"
    path.write_text("#!/bin/sh\n" + script + "\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    app = create_app(state_dir=str(tmp_path / "state"), bitctl_bin=str(path))
    return app.test_client()


def test_health_reports_bitctl_checks(tmp_path):
    checks = [{"name": "internet", "kind": "KIND_HEALTH", "state": "STATE_PASSED"}]
    client = health_client(tmp_path, f"[ \"$*\" = 'list --json' ] && echo '{json.dumps(checks)}'")
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.get_json() == {"checks": checks}


def test_health_names_the_page_when_there_is_one(tmp_path):
    health_client(tmp_path, "echo '[]'")
    app = create_app(state_dir=str(tmp_path / "state"), bitctl_bin=str(tmp_path / "fake-bitctl"), health_page="/bit/")
    assert app.test_client().get("/api/v1/health").get_json() == {"checks": [], "page": "/bit/"}


def test_health_bitctl_failure_is_503(tmp_path):
    client = health_client(tmp_path, "echo 'error: connection refused' >&2; exit 1")
    resp = client.get("/api/v1/health")
    assert resp.status_code == 503
    assert "connection refused" in resp.get_json()["error"]


def test_health_without_bitctl_is_404(tmp_path):
    client = make_client(tmp_path)
    assert client.get("/api/v1/health").status_code == 404


def make_reboot_client(tmp_path, script="echo done", reboot_cmd=("fake-reboot",)):
    calls = []
    app = create_app(
        upgrade_bin=make_fake_bin(tmp_path, script),
        state_dir=str(tmp_path / "state"),
        reboot_cmd=list(reboot_cmd) if reboot_cmd else None,
        reboot=lambda cmd, log_path: calls.append((cmd, log_path)),
    )
    return app.test_client(), calls


def test_reboot_schedules_command(tmp_path):
    client, calls = make_reboot_client(tmp_path)
    resp = client.post("/api/v1/reboot")
    assert resp.status_code == 202
    assert resp.get_json()["rebooting"] is True
    assert calls == [(["fake-reboot"], str(tmp_path / "state" / "reboot.log"))]


def test_reboot_unconfigured_returns_404(tmp_path):
    client, calls = make_reboot_client(tmp_path, reboot_cmd=None)
    resp = client.post("/api/v1/reboot")
    assert resp.status_code == 404
    assert "not configured" in resp.get_json()["error"]
    assert calls == []


def test_reboot_refused_while_upgrading(tmp_path):
    client, calls = make_reboot_client(tmp_path, script="sleep 2")
    assert client.post("/api/v1/run", json={}).status_code == 202
    resp = client.post("/api/v1/reboot")
    assert resp.status_code == 409
    assert calls == []
    wait_status(client, "success")
    assert client.post("/api/v1/reboot").status_code == 202


def test_schedule_reboot_runs_detached_after_delay(tmp_path, monkeypatch):
    monkeypatch.setattr(anix_upgrade_ui, "REBOOT_DELAY_S", 0)
    marker = tmp_path / "rebooted"
    log = tmp_path / "reboot.log"
    schedule_reboot(["sh", "-c", f"echo bye; touch {marker}"], str(log))
    deadline = time.monotonic() + 5
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.exists()
    assert log.read_text().strip() == "bye"
