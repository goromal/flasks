import io
import json
import os
import ssl
import sys
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from nexus import REBOOT_GRACE_S, UNLOCKED_GRACE_S, UNVERIFIED_SETTLE_S, boot_state
from spokes import Spokes, unlock_url

FDE = {"version": 1, "remote": True, "https": 443, "ssh": 2222}


def verified(state, **extra):
    return {"online": False, "unlock": {"reachable": True, "verified": True, "service": True, "state": state, **extra}}


def test_boot_state_matrix():
    assert boot_state({"online": True}, FDE) == "ready"
    assert boot_state(verified("awaiting"), FDE) == "awaiting_unlock"
    assert boot_state(verified("checking"), FDE) == "unlocking"
    assert boot_state(verified("no_prompt"), FDE) == "starting"
    assert boot_state(verified("awaiting", locked_out_seconds=30), FDE) == "locked_out"
    # Verified TLS but not fde-unlockd: nginx after switch-root.
    assert boot_state({"online": False, "unlock": {"reachable": True, "verified": True, "service": False}}, FDE) == "starting"
    # Something answers but does not prove it is this machine.
    assert boot_state({"online": False, "unlock": {"reachable": True, "verified": False}}, FDE) == "unverified"
    assert boot_state({"online": False}, None) == "offline"


def test_boot_state_rebooting_grace():
    off = {"online": False, "unlock": {"reachable": False, "verified": False}}
    assert boot_state(off, FDE, rebooting_since=100.0, now=100.0 + 60) == "rebooting"
    assert boot_state(off, FDE, rebooting_since=100.0, now=100.0 + REBOOT_GRACE_S + 1) == "offline"
    # A reachable locked machine is never reported as merely rebooting.
    assert boot_state(verified("awaiting"), FDE, rebooting_since=100.0, now=160.0) == "awaiting_unlock"


def test_boot_state_after_unlock_page_stops():
    off = {"online": False, "unlock": {"reachable": False, "verified": False}}
    # The page stops at switch-root, before normal services answer.
    assert boot_state(off, FDE, rebooting_since=100.0, now=200.0, unlock_seen=190.0) == "starting"
    assert boot_state(off, FDE, now=190.0 + UNLOCKED_GRACE_S + 1, unlock_seen=190.0) == "offline"


def test_unverified_only_after_it_persists():
    bad = {"online": False, "unlock": {"reachable": True, "verified": False}}
    # The normal server answering briefly during shutdown.
    assert boot_state(bad, FDE, rebooting_since=100.0, now=103.0, unverified_since=101.0) == "rebooting"
    assert boot_state(bad, FDE, now=103.0, unverified_since=101.0) == "offline"
    assert boot_state(bad, FDE, now=101.0 + UNVERIFIED_SETTLE_S, unverified_since=101.0) == "unverified"


def test_unlock_url_formats():
    assert unlock_url("192.0.2.86", 443) == "https://192.0.2.86"
    assert unlock_url("192.0.2.86", 8443) == "https://192.0.2.86:8443"
    assert unlock_url("fe80::1", 443) == "https://[fe80::1]"


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def spokes_with(result):
    seen = {}

    def urlopen(req, timeout=None, context=None):
        seen["url"] = req.full_url
        seen["host"] = req.get_header("Host")
        seen["context"] = context
        if isinstance(result, BaseException):
            raise result
        return FakeResponse(json.dumps(result).encode())

    # ssl.create_default_context(cafile=...) needs a real CA file.
    return Spokes(unlock_ca=CA, urlopen=urlopen), seen


# A throwaway certificate (no key exists); contexts only need a loadable CA.
CA = os.path.join(os.path.dirname(__file__), "data", "test-ca.crt")


def test_unlock_status_verified_and_matching_host():
    s, seen = spokes_with({"host": "nx", "state": "awaiting", "locked_out_seconds": 0, "failures_remaining": 5})
    r = s.unlock_status("nx", "192.0.2.86", FDE)
    assert r == {"reachable": True, "verified": True, "service": True, "state": "awaiting",
                 "locked_out_seconds": 0, "failures_remaining": 5}
    assert seen["url"] == "https://192.0.2.86/api/status"
    # Connects by IP but verifies the certificate against the machine's name.
    assert seen["context"]._hostname == "nx"


def test_unlock_status_rejects_other_hosts_and_non_unlock_servers():
    s, _ = spokes_with({"host": "someone-else", "state": "awaiting"})
    assert s.unlock_status("nx", "192.0.2.86", FDE)["service"] is False
    s, _ = spokes_with({"unexpected": "shape"})
    assert s.unlock_status("nx", "192.0.2.86", FDE)["service"] is False
    s, _ = spokes_with(urllib.error.HTTPError("u", 404, "Not Found", {}, io.BytesIO(b"<html>")))
    assert s.unlock_status("nx", "192.0.2.86", FDE) == {"reachable": True, "verified": True, "service": False}


def test_unlock_status_identity_failures_and_absence():
    err = ssl.SSLCertVerificationError(1, "bad")
    err.verify_message = "Hostname mismatch"
    s, _ = spokes_with(urllib.error.URLError(err))
    r = s.unlock_status("nx", "192.0.2.86", FDE)
    assert r["reachable"] and not r["verified"] and "Hostname mismatch" in r["error"]
    s, _ = spokes_with(urllib.error.URLError(ConnectionRefusedError()))
    assert s.unlock_status("nx", "192.0.2.86", FDE) == {"reachable": False, "verified": False}
    # Without a CA nothing is ever verified, and nothing is contacted.
    called = []
    bare = Spokes(urlopen=lambda *a, **k: called.append(1))
    assert bare.unlock_status("nx", "192.0.2.86", FDE)["verified"] is False and not called
    # No advertised HTTPS port: nothing to probe.
    assert s.unlock_status("nx", "192.0.2.86", {"version": 1, "remote": True}) == {"reachable": False, "verified": False}


def test_probe_only_checks_unlock_for_remote_unlock_machines():
    s, seen = spokes_with({"host": "nx", "state": "awaiting"})
    s._request = lambda *a, **k: (_ for _ in ()).throw(__import__("spokes").SpokeError("down"))
    assert s.probe("nx", "192.0.2.86", "/anix-upgrade/", FDE)["unlock"]["state"] == "awaiting"
    assert "unlock" not in s.probe("dell", "192.0.2.50", "/anix-upgrade/", {"version": 1, "remote": False})
    assert "unlock" not in s.probe("plain", "192.0.2.51", "/anix-upgrade/", None)


def test_probe_all_uses_the_last_ipv4_for_the_unlock_page():
    s, seen = spokes_with({"host": "nx", "state": "awaiting"})
    s._request = lambda *a, **k: (_ for _ in ()).throw(__import__("spokes").SpokeError("down"))
    out = s.probe_all({"nx": {"ip": "fd00::86", "last_ipv4": "192.0.2.86", "upgrade": "/anix-upgrade/", "fde": FDE}})
    assert out["nx"]["unlock"]["state"] == "awaiting"
    assert seen["url"] == "https://192.0.2.86/api/status"
