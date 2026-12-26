"""HTTP bridge exposing FRR vtysh to sister containers.

Runs inside the OSPF sidecar (where vtysh has native unix-socket access to
FRR daemons). Sister containers sharing the network namespace POST vtysh
commands here instead of needing vtysh access themselves.

Multi-threaded via waitress so concurrent calls don't serialize.

Security boundary
-----------------
``app`` binds 127.0.0.1:7890 only. /vtysh accepts arbitrary FRR commands and
vtysh runs as root with NET_ADMIN/SYS_ADMIN, so only processes sharing the pod
network namespace (sister containers) may reach it; the kubelet and the host
network namespace cannot. The kubelet probes are a separate server on
0.0.0.0:9179 in the entrypoint process (``garuda_frr.probes``); never serve
/vtysh from a host-reachable address.

Protocol (main server — 127.0.0.1:7890):
    POST /vtysh
        body: raw command string, e.g. "show ip ospf route json"
        200 + application/json: vtysh stdout as-is (clients expecting JSON
            should request a `json` variant of the command).
        400 + application/json: vtysh retcode != 0. Body is
            {"retcode": N, "raw": "<stderr+stdout>"}.
        504 + application/json: vtysh timeout.

    GET /health
        200 + application/json: {"ok": true} — loopback-only local diagnostics.
        NOT a valid kubelet readinessProbe target (loopback-only, port 7890).
"""

from __future__ import annotations

import logging
import subprocess

import click
from flask import Flask, Response, jsonify, request
from flask.typing import ResponseReturnValue
from waitress import serve

from garuda_frr.vtysh_client import vtysh_run

# ---------------------------------------------------------------------------
# Main server (loopback — for sister container vtysh access)
# ---------------------------------------------------------------------------
_PORT = 7890
_BIND = "127.0.0.1"
_VTYSH_TIMEOUT = 5
_THREADS = 4

logger = logging.getLogger("vty_bridge")

# ---------------------------------------------------------------------------
# Main Flask app (127.0.0.1:7890)
# ---------------------------------------------------------------------------
app = Flask(__name__)


@app.get("/health")
def health() -> ResponseReturnValue:
    return jsonify({"ok": True})


@app.post("/vtysh")
def vtysh() -> ResponseReturnValue:
    command = request.get_data(as_text=True).strip()
    if not command:
        return jsonify({"retcode": -1, "raw": "empty command"}), 400

    try:
        result = vtysh_run(command, timeout=_VTYSH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return jsonify({"retcode": -1, "raw": "vtysh timeout"}), 504
    except OSError as exc:
        return jsonify({"retcode": -1, "raw": f"vtysh exec failed: {exc}"}), 500

    if result.returncode != 0:
        raw = (result.stderr or "") + (result.stdout or "")
        return jsonify({"retcode": result.returncode, "raw": raw}), 400

    return Response(result.stdout, status=200, mimetype="application/json")


# ---------------------------------------------------------------------------
# Server startup
# ---------------------------------------------------------------------------


@click.command()
@click.option(
    "--host",
    default=_BIND,
    show_default=True,
    help="Bind address for the vtysh bridge.",
)
@click.option(
    "--port",
    default=_PORT,
    show_default=True,
    type=int,
    help="Port for the vtysh bridge.",
)
def cli(host: str, port: int) -> None:
    """garuda-vty-bridge: HTTP bridge exposing vtysh to sister containers."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s vty_bridge %(message)s",
    )
    logger.info("main bridge listening on %s:%d", host, port)
    serve(app, host=host, port=port, threads=_THREADS)


if __name__ == "__main__":
    cli()
