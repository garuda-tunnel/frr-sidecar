"""Kubelet probe server: ``GET /readyz`` and ``GET /livez`` on ``0.0.0.0:9179``.

Runs in the entrypoint process, which owns the lifecycle phase, and is the
first thing the entrypoint starts. While ``RUNNING`` each request calls vtysh
directly (``garuda_frr.liveness``), all calls together bounded by
``liveness.REQUEST_SECONDS``. The verdicts are the lifecycle contract in
``image/README.md`` ("Probes").

This is the only listener reachable from the host network namespace (the
kubelet probes the pod IP). It accepts no writes; the vtysh command bridge
stays a separate loopback-only server (``garuda_frr.vty_bridge``).

Responses: 200 or 503 with ``{"ok": ..., "reason": "..."}``; the reason names
the failing check.
"""

from __future__ import annotations

import logging
import threading
import time

from flask import Flask, jsonify
from flask.typing import ResponseReturnValue
from waitress import serve

from garuda_frr import liveness

PORT = 9179
BIND = "0.0.0.0"
_THREADS = 2

logger = logging.getLogger("probes")

app = Flask("probes")


def _answer(failure: str | None, ok_reason: str = "ok") -> ResponseReturnValue:
    if failure is None:
        return jsonify({"ok": True, "reason": ok_reason}), 200
    return jsonify({"ok": False, "reason": failure}), 503


def _checked(path: str, state: liveness.Liveness, failure: str | None) -> ResponseReturnValue:
    """A check verdict; a failure is logged, since the kubelet event omits the body.

    The phase is read again after the checks: when the end became known while
    they ran, the answer is 503 with the phase, whatever the checks said.
    """
    if state.phase != liveness.RUNNING:
        return _answer(state.phase)
    if failure is not None:
        logger.warning("%s: %s", path, failure)
    return _answer(failure)


@app.get("/readyz")
def readyz() -> ResponseReturnValue:
    """200 only while ``RUNNING`` and every daemon enabled at startup answers."""
    state = liveness.state
    if state.phase != liveness.RUNNING:
        return _answer(state.phase)
    deadline = time.monotonic() + liveness.REQUEST_SECONDS
    return _checked("readyz", state, liveness.unanswered(state.daemons, deadline))


@app.get("/livez")
def livez() -> ResponseReturnValue:
    """200 during startup; while ``RUNNING`` the daemon checks, then the comparison."""
    state = liveness.state
    phase = state.phase
    if phase == liveness.STARTING:
        return _answer(None, ok_reason=phase)
    if phase != liveness.RUNNING:
        return _answer(phase)
    deadline = time.monotonic() + liveness.REQUEST_SECONDS
    return _checked(
        "livez",
        state,
        liveness.unanswered(state.daemons, deadline) or liveness.disagreement(deadline),
    )


def start() -> None:
    """Serve ``app`` on ``BIND:PORT`` from a daemon thread."""
    threading.Thread(
        target=serve,
        args=(app,),
        kwargs={"host": BIND, "port": PORT, "threads": _THREADS},
        daemon=True,
        name="probe-server",
    ).start()
