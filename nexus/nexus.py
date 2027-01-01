import argparse
import os
import shlex
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from flask import Blueprint, Flask, Response, jsonify, render_template, request

from latest import LatestVersion, RecentChanges, is_behind
from roster import Roster, bare_host
from spokes import OPTION_KEYS, SpokeError, Spokes, unlock_address

DEFAULT_STATE_DIR = "~/.local/state/nexus"
# After Nexus asks a machine to reboot, show "rebooting" (not "offline") this long.
REBOOT_GRACE_S = 15 * 60
# After its unlock page was last seen, show "starting" (not "offline") this long:
# the page stops at switch-root, a few seconds before normal services answer.
UNLOCKED_GRACE_S = 5 * 60
# A machine's normal HTTPS server keeps answering for a few seconds while it
# shuts down, with a certificate that is not the unlock page's. Only report an
# unverified endpoint once it has persisted this long.
UNVERIFIED_SETTLE_S = 30


def boot_state(probe, fde, rebooting_since=None, now=None, unlock_seen=None, unverified_since=None):
    """Where a machine is in its boot, from its latest probe.

    ready             the normal system answers (health is reported separately)
    awaiting_unlock   the verified early-boot endpoint is waiting for a passphrase
    unlocking         it is checking a passphrase
    locked_out        it refuses attempts for now after repeated wrong passphrases
    starting          unlocked (or past early boot) but normal services not up yet,
                      including the gap after its unlock page stops at switch-root
    unverified        something answers at the unlock endpoint whose identity
                      does not verify: never send it a passphrase
    rebooting         Nexus asked it to reboot recently and it has not come back
    offline           nothing answers
    """
    now = time.monotonic() if now is None else now
    if probe.get("online"):
        return "ready"
    unlock = probe.get("unlock") or {}
    recent_reboot = rebooting_since is not None and now - rebooting_since < REBOOT_GRACE_S
    if unlock.get("reachable"):
        if not unlock.get("verified"):
            if unverified_since is not None and now - unverified_since < UNVERIFIED_SETTLE_S:
                return "rebooting" if recent_reboot else "offline"
            return "unverified"
        if unlock.get("service"):
            if unlock.get("locked_out_seconds"):
                return "locked_out"
            return {"awaiting": "awaiting_unlock", "checking": "unlocking"}.get(unlock.get("state"), "starting")
        return "starting"
    if unlock_seen is not None and now - unlock_seen < UNLOCKED_GRACE_S:
        return "starting"
    return "rebooting" if recent_reboot else "offline"



def _upgrade_opts(data):
    """Same precedence as anix-upgrade-ui: version > commit > branch > source."""
    opts = {}
    for key in ("version", "commit", "branch", "source"):
        value = str(data.get(key, "") or "").strip()
        if value:
            opts[key] = value
            break
    for flag in ("local", "boot"):
        if data.get(flag):
            opts[flag] = True
    return opts


def create_app(
    subdomain="",
    state_dir=DEFAULT_STATE_DIR,
    browse_cmd=None,
    self_host=None,
    spokes=None,
    latest=None,
    changes=None,
    unlock_ca=None,
):
    roster = Roster(os.path.expanduser(state_dir), browse_cmd=browse_cmd)
    spokes = spokes or Spokes(unlock_ca=unlock_ca)
    # host -> monotonic time Nexus asked it to reboot (memory only).
    rebooting = {}
    # host -> monotonic time its verified unlock page last answered (memory only).
    unlock_seen = {}
    # host -> monotonic time an unverified endpoint was first seen in a row.
    unverified_since = {}
    # Hosts in `rebooting` that have stopped answering since the request.
    went_down = set()
    rebooting_lock = threading.Lock()
    latest = latest or LatestVersion()
    # Refresh the changelog as soon as the version check sees master move.
    changes = changes or RecentChanges(head=lambda: getattr(latest, "sha", None))
    # Start the first fetches now so they are ready for the first page load.
    latest.get()
    changes.get()
    self_host = bare_host(self_host or socket.gethostname())
    app = Flask(__name__)
    bp = Blueprint("nexus", __name__, url_prefix=subdomain)

    def machine_view(host, rec, probe, latest_version, advertised):
        is_self = host == self_host
        home = rec.get("home") or "/"
        ip = rec.get("ip")

        def ip_url(address):
            # IPv6 (often link-local) addresses are shown but not linked.
            return f"https://{address}{home}" if ":" not in address else None

        mdns_url = f"https://{host}.local{home}"
        primary_ip_url = ip_url(ip) if ip else None
        return {
            "host": host,
            # The address the browser delivers a Reboot-and-unlock passphrase to.
            "unlock_ip": unlock_address(rec),
            "mdns": f"{host}.local",
            "ip": ip,
            "is_self": is_self,
            # Always HTTPS, including this machine: the landing page's dedicated-port
            # cards inherit its scheme, and those ports (e.g. folio) are SSL-only.
            # Prefer the IP: .local names don't resolve on every client (e.g. phones).
            "home_url": primary_ip_url or mdns_url,
            "mdns_url": mdns_url,
            "ip_url": primary_ip_url,
            "other_ips": [
                {"ip": a, "url": ip_url(a)} for a in rec.get("ips") or [] if a != ip
            ],
            "can_upgrade": bool(rec.get("upgrade")),
            "last_seen": rec.get("last_seen"),
            # Last time a probe got an answer, and the anix version it reported;
            # kept across restarts so offline machines still show them.
            "last_online": rec.get("last_online"),
            "last_version": rec.get("last_version"),
            "last_version_behind": is_behind(rec.get("last_version"), latest_version),
            # False when the latest mDNS browse did not list this host, e.g. after
            # Avahi renamed the machine; its IP may still answer for the new name.
            "advertised": None if advertised is None else host in advertised,
            "online": probe.get("online", False),
            "version": probe.get("version"),
            "behind_latest": is_behind(probe.get("version"), latest_version),
            "meta": probe.get("meta"),
            "upgrade_status": probe.get("upgrade_status"),
            "run_id": probe.get("run_id"),
            # None when the spoke has no upgrade UI or predates uptime reporting.
            "uptime_s": probe.get("uptime_s"),
            # Seconds since the machine last switched to a new system generation;
            # None when the spoke predates reporting it. last_upgraded keeps the
            # moment it happened for when the machine is offline.
            "upgraded_s": probe.get("upgraded_s"),
            "last_upgraded": rec.get("last_upgraded"),
            # {total, passing, failing: [names], warning: [names]} over recurring checks; None when
            # the spoke has no bitd, predates the health API, or did not answer.
            "health": probe.get("health"),
            # Non-secret FDE capability hint from the machine's advertisement.
            "fde": rec.get("fde"),
            "boot_state": boot_state(probe, rec.get("fde"), rebooting.get(host), unlock_seen=unlock_seen.get(host),
                                     unverified_since=unverified_since.get(host)),
            # Only a verified early-boot endpoint; lockout seconds when refusing.
            "unlock": {
                k: v
                for k, v in (probe.get("unlock") or {}).items()
                if k in ("verified", "state", "locked_out_seconds", "failures_remaining", "error")
            }
            or None,
        }

    @bp.route("/")
    def index():
        return render_template("main.html", subdomain=subdomain, self_host=self_host)

    @bp.route("/api/machines")
    def api_machines():
        roster.discover(force=request.args.get("refresh") == "1")
        machines = roster.list()
        probes = spokes.probe_all(machines)
        machines = roster.observe(probes)
        with rebooting_lock:
            now = time.monotonic()
            for h, p in probes.items():
                u = p.get("unlock") or {}
                if u.get("service") and u.get("verified"):
                    unlock_seen[h] = now
                if u.get("reachable") and not u.get("verified"):
                    unverified_since.setdefault(h, now)
                else:
                    unverified_since.pop(h, None)
                if p.get("online"):
                    unlock_seen.pop(h, None)
                # A machine answers for a few seconds after accepting a reboot,
                # so only clear the flag once it has actually gone down.
                if h in rebooting and not p.get("online"):
                    went_down.add(h)
                if (p.get("online") and h in went_down) or u.get("service"):
                    rebooting.pop(h, None)
                    went_down.discard(h)
        latest_version = latest.get()
        changes.get()  # Never blocks; starts a refresh if master moved.
        views = [
            machine_view(h, machines[h], probes.get(h, {}), latest_version, roster.advertised)
            for h in machines
        ]
        # Hub first, then alphabetical.
        views.sort(key=lambda m: (not m["is_self"], m["host"]))
        return jsonify({"machines": views, "self_host": self_host, "latest": latest_version})

    @bp.route("/api/changelog")
    def api_changelog():
        # None until the first GitHub fetch succeeds.
        return jsonify({"changes": changes.get()})

    @bp.route("/api/upgrade", methods=["POST"])
    def api_upgrade():
        data = request.get_json() or {}
        hosts = [bare_host(h) for h in data.get("hosts") or []]
        if not hosts:
            return jsonify({"error": "No machines selected"}), 400
        opts = _upgrade_opts(data)
        machines = roster.list()

        def start(host):
            rec = machines.get(host)
            if rec is None:
                return {"error": "Unknown machine"}
            if not rec.get("upgrade"):
                return {"error": "No upgrade UI on this machine"}
            try:
                return {"started": True, "run_id": spokes.start_run(host, rec.get("ip"), rec["upgrade"], opts)}
            except SpokeError as e:
                if e.status == 409:
                    return {"error": "Upgrade already in progress"}
                return {"error": str(e)}

        with ThreadPoolExecutor(max_workers=min(16, len(hosts))) as pool:
            results = dict(zip(hosts, pool.map(start, hosts)))
        return jsonify({"results": results, "opts": opts})

    @bp.route("/api/stream/<host>")
    def api_stream(host):
        host = bare_host(host)
        rec = roster.list().get(host)
        if rec is None or not rec.get("upgrade"):
            return jsonify({"error": "Unknown machine or no upgrade UI"}), 404
        probe = spokes.probe(host, rec.get("ip"), rec["upgrade"])
        if not probe.get("online"):
            return jsonify({"error": f"{host} is offline"}), 503
        if not probe.get("run_id"):
            return jsonify({"error": f"{host} has no upgrade runs"}), 404
        return Response(
            spokes.stream(host, rec.get("ip"), rec["upgrade"], probe["run_id"]),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @bp.route("/api/health/<host>")
    def api_health(host):
        host = bare_host(host)
        rec = roster.list().get(host)
        if rec is None or not rec.get("upgrade"):
            return jsonify({"error": "Unknown machine or no upgrade UI"}), 404
        try:
            health = spokes.health(host, rec.get("ip"), rec["upgrade"])
        except SpokeError as e:
            # A 404 from the spoke means bitd is not installed there.
            return jsonify({"error": str(e)}), e.status or 503
        return jsonify({"host": host, **health})

    @bp.route("/api/reboot/<host>", methods=["POST"])
    def api_reboot(host):
        host = bare_host(host)
        rec = roster.list().get(host)
        if rec is None or not rec.get("upgrade"):
            return jsonify({"error": "Unknown machine or no upgrade UI"}), 404
        try:
            spokes.reboot(host, rec.get("ip"), rec["upgrade"])
        except SpokeError as e:
            return jsonify({"error": str(e)}), e.status or 503
        with rebooting_lock:
            rebooting[host] = time.monotonic()
            went_down.discard(host)
        return jsonify({"rebooting": host}), 202

    @bp.route("/api/forget/<host>", methods=["POST"])
    def api_forget(host):
        if not roster.forget(bare_host(host)):
            return jsonify({"error": "Unknown machine"}), 404
        return jsonify({"forgotten": host})

    app.register_blueprint(bp)
    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--subdomain", type=str, default="")
    parser.add_argument(
        "--state-dir",
        type=str,
        default=DEFAULT_STATE_DIR,
        help="Directory for the persisted machine roster",
    )
    parser.add_argument(
        "--avahi-browse-bin",
        type=str,
        default="avahi-browse",
        help="avahi-browse command used for mDNS discovery",
    )
    parser.add_argument(
        "--unlock-ca",
        type=str,
        default=None,
        help="CA certificate that signs machines' early-boot unlock endpoints",
    )
    args = parser.parse_args()
    app = create_app(
        args.subdomain,
        args.state_dir,
        browse_cmd=shlex.split(args.avahi_browse_bin),
        unlock_ca=args.unlock_ca,
    )
    app.run(host="0.0.0.0", port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
