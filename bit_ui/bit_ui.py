import argparse
import json
import re
import socket
import subprocess
import time

from flask import Blueprint, Flask, jsonify, render_template, request

BITCTL_TIMEOUT_S = 10


class BitctlError(Exception):
    pass


def bitctl(binary, *args):
    """Run bitctl and return its stdout. Raises BitctlError."""
    try:
        proc = subprocess.run([binary, *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=BITCTL_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise BitctlError(f"bitctl failed: {e}")
    if proc.returncode != 0:
        output = (proc.stderr or proc.stdout).strip()
        # A gRPC refusal prints its whole status; its message is the useful part.
        message = re.search(r'message: "([^"]*)"', output)
        raise BitctlError(message.group(1) if message else output or f"bitctl exited {proc.returncode}")
    return proc.stdout


def list_checks(binary):
    try:
        checks = json.loads(bitctl(binary, "list", "--json"))
    except ValueError:
        raise BitctlError("bitctl returned invalid JSON")
    if not isinstance(checks, list):
        raise BitctlError("bitctl returned invalid JSON")
    return checks


def create_app(subdomain="", bitctl_bin="bitctl", exclusive=(), rcrsync_url=None):
    app = Flask(__name__)
    bp = Blueprint("bit_ui", __name__, url_prefix=subdomain)

    @bp.route("/")
    def index():
        return render_template("main.html", subdomain=subdomain, host=socket.gethostname(),
                               exclusive=list(exclusive), rcrsync_url=rcrsync_url)

    @bp.route("/api/checks")
    def checks():
        try:
            return jsonify({"checks": list_checks(bitctl_bin), "now": time.time()})
        except BitctlError as e:
            return jsonify({"error": str(e)}), 503

    @bp.route("/api/run", methods=["POST"])
    def run():
        # One named check only: bitd takes an empty list as "every regression".
        name = (request.get_json(silent=True) or {}).get("name")
        try:
            check = next((c for c in list_checks(bitctl_bin) if c["name"] == name), None)
            if check is None:
                return jsonify({"error": "unknown check"}), 404
            if check["running"]:
                return jsonify({"error": f"{name} is already running"}), 409
            bitctl(bitctl_bin, "run", "--", name)
        except BitctlError as e:
            return jsonify({"error": str(e)}), 503
        return jsonify({"started": name}), 202

    app.register_blueprint(bp)
    return app


def main():
    parser = argparse.ArgumentParser(description="Web UI for this machine's bitd checks")
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--subdomain", type=str, default="")
    parser.add_argument("--bitctl-bin", type=str, default="bitctl", help="Path to bitctl")
    parser.add_argument("--exclusive", type=str, nargs="*", default=[],
                        help="Checks that need the machine to themselves; the page warns before running them")
    parser.add_argument("--rcrsync-url", type=str, default=None,
                        help="RCRSync UI address, linked from the cloud directory checks")
    args = parser.parse_args()
    app = create_app(args.subdomain, args.bitctl_bin, args.exclusive, args.rcrsync_url)
    app.run(host="0.0.0.0", port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
