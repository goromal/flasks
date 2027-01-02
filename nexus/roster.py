import ipaddress
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone

SERVICE_TYPE = "_anix-nexus._tcp"
DISCOVERY_TTL_S = 30
# A machine answering every poll would otherwise rewrite the roster every few seconds.
OBSERVE_WRITE_S = 60
# Browsing and resolving every host on a busy multi-homed LAN can take >10 s.
BROWSE_TIMEOUT_S = 20


def _now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _age_s(stamp, now):
    try:
        return (now - datetime.fromisoformat(stamp)).total_seconds()
    except (TypeError, ValueError):
        return float("inf")


def _upgraded_at(upgraded_s, now):
    """Absolute time of a spoke's last upgrade from its reported age, or None."""
    if not isinstance(upgraded_s, (int, float)) or isinstance(upgraded_s, bool):
        return None
    return now - timedelta(seconds=upgraded_s)


def bare_host(name):
    name = name.strip().rstrip(".").lower()
    return name[: -len(".local")] if name.endswith(".local") else name


def _parse_txt(field):
    return dict(
        kv.split("=", 1) for kv in re.findall(r'"([^"]*)"', field) if "=" in kv
    )


def parse_fde(value):
    """Parse the `fde` TXT record, e.g. "v1;remote=1;https=443;ssh=2222".

    Advertisements are only hints: they say where a machine's early-boot unlock
    endpoints should be, never that a target is trusted. Unknown versions are
    kept as {"version": n} so newer spokes degrade to "encrypted" without
    enabling anything.
    """
    if not value:
        return None
    parts = value.split(";")
    m = re.fullmatch(r"v(\d+)", parts[0].strip())
    if not m:
        return None
    version = int(m.group(1))
    if version != 1:
        return {"version": version}
    fields = dict(p.split("=", 1) for p in parts[1:] if "=" in p)
    rec = {"version": 1, "remote": fields.get("remote") == "1"}
    for key in ("https", "ssh"):
        try:
            port = int(fields[key])
        except (KeyError, ValueError):
            continue
        if 0 < port < 65536:
            rec[key] = port
    return rec


def _is_loopback(address):
    try:
        return ipaddress.ip_address(address.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def parse_route_metrics(text):
    """{iface: lowest default-route metric} from /proc/net/route contents."""
    metrics = {}
    for line in text.splitlines()[1:]:
        cols = line.split()
        if len(cols) < 7 or cols[1] != "00000000":
            continue
        try:
            metric = int(cols[6])
        except ValueError:
            continue
        metrics[cols[0]] = min(metric, metrics.get(cols[0], metric))
    return metrics


def read_route_metrics(path="/proc/net/route"):
    try:
        with open(path) as f:
            return parse_route_metrics(f.read())
    except OSError:
        return {}


def parse_avahi(text, iface_metrics=None):
    """Parse `avahi-browse -rtp` output into {host: {ip, ips, home, upgrade}}.

    Only resolved ('=') lines carry addresses. Loopback addresses (a machine
    sees its own services on `lo`) are skipped. IPv4 wins over IPv6 when a host
    is resolved on both.

    A multi-homed machine resolves once per interface, in no useful order.
    Addresses are ranked by the default-route metric of the local interface
    each was seen on, so `ip` is the one on this machine's primary interface
    (for the hub's own entry: its wired address, not its Wi-Fi one).
    """
    metrics = iface_metrics or {}
    seen = {}
    for order, line in enumerate(text.splitlines()):
        parts = line.split(";", 9)
        if len(parts) < 10 or parts[0] != "=":
            continue
        _, iface, proto, _, stype, _, hostname, address, _, txt = parts
        if stype != SERVICE_TYPE or _is_loopback(address):
            continue
        rec = seen.setdefault(bare_host(hostname), {"txt": txt, "addrs": {}})
        rank = (proto != "IPv4", metrics.get(iface, float("inf")), order)
        if address not in rec["addrs"] or rank < rec["addrs"][address]:
            rec["addrs"][address] = rank
    records = {}
    for host, rec in seen.items():
        ranked = sorted(rec["addrs"], key=rec["addrs"].get)
        # Prefer IPv4 entirely when the host has any.
        ips = [a for a in ranked if ":" not in a] or ranked
        info = _parse_txt(rec["txt"])
        records[host] = {
            "ip": ips[0],
            "ips": ips,
            "home": info.get("home", "/"),
            "upgrade": info.get("upgrade") or None,
            # Non-secret FDE capability hint; None for unencrypted machines.
            "fde": parse_fde(info.get("fde")),
        }
    return records


class Roster:
    """Every machine Nexus has ever discovered, persisted so offline machines
    stay listed until explicitly forgotten."""

    def __init__(self, state_dir, browse_cmd=None, route_metrics=read_route_metrics):
        os.makedirs(state_dir, exist_ok=True)
        self.path = os.path.join(state_dir, "machines.json")
        self.browse_cmd = browse_cmd
        self.route_metrics = route_metrics
        self._lock = threading.Lock()
        self._last_discovery = 0.0
        # Hosts in the latest successful mDNS browse; None until one succeeds.
        self.advertised = None

    def _read(self):
        try:
            with open(self.path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _write(self, machines):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(machines, f, indent=2, sort_keys=True)
        os.replace(tmp, self.path)

    def merge(self, records):
        with self._lock:
            machines = self._read()
            stamp = _now()
            for host, rec in records.items():
                # Keep what probes remembered (last_online, last_version, last_upgraded).
                merged = dict(machines.get(host, {}), **rec, last_seen=stamp)
                # A sighting while a machine boots or shuts down can carry only
                # IPv6; keep its IPv4 address, which early boot (DHCP, the unlock
                # certificate) relies on.
                ipv4 = next((a for a in rec.get("ips") or [] if ":" not in a), None)
                if ipv4:
                    merged["last_ipv4"] = ipv4
                machines[host] = merged
            self._write(machines)

    def observe(self, probes):
        """Remember when each online machine last answered, its anix version and
        when it was last upgraded, so offline machines can still show them. probes: {host: probe result}."""
        with self._lock:
            machines = self._read()
            now = datetime.now(timezone.utc).astimezone()
            changed = False
            for host, probe in probes.items():
                rec = machines.get(host)
                if rec is None or not probe.get("online"):
                    continue
                version = probe.get("version") or rec.get("last_version")
                upgraded = _upgraded_at(probe.get("upgraded_s"), now)
                # upgraded_s is rounded on the spoke and races the clock here, so
                # only a jump of over a minute is a new upgrade.
                new_upgrade = upgraded is not None and abs(
                    _age_s(rec.get("last_upgraded"), upgraded)) > OBSERVE_WRITE_S
                if (version != rec.get("last_version") or new_upgrade
                        or _age_s(rec.get("last_online"), now) >= OBSERVE_WRITE_S):
                    rec["last_online"] = now.isoformat(timespec="seconds")
                    if version:
                        rec["last_version"] = version
                    if new_upgrade:
                        rec["last_upgraded"] = upgraded.isoformat(timespec="seconds")
                    changed = True
            if changed:
                self._write(machines)
            return machines

    def forget(self, host):
        with self._lock:
            machines = self._read()
            removed = machines.pop(host, None) is not None
            if removed:
                self._write(machines)
            return removed

    def list(self):
        return self._read()

    def discover(self, force=False):
        """Run avahi-browse (at most once per DISCOVERY_TTL_S) and merge results."""
        if not self.browse_cmd:
            return
        if not force and time.monotonic() - self._last_discovery < DISCOVERY_TTL_S:
            return
        self._last_discovery = time.monotonic()
        try:
            result = subprocess.run(
                self.browse_cmd + ["-rtp", SERVICE_TYPE],
                capture_output=True,
                text=True,
                timeout=BROWSE_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired):
            return
        if result.returncode != 0:
            return
        records = parse_avahi(result.stdout, self.route_metrics())
        self.merge(records)
        self.advertised = set(records)
