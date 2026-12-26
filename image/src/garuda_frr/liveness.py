"""Lifecycle phase and the vtysh checks behind the kubelet probes.

The entrypoint moves the phase; the probe server (``garuda_frr.probes``) runs
the checks once per request against one deadline. Persistence and timeouts
are the kubelet's (``failureThreshold``, ``timeoutSeconds``). The rules are the
lifecycle contract in ``image/README.md`` ("Probes"); this module implements
them.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections.abc import Sequence
from typing import Any

from garuda_frr.vtysh_client import VtyshError, vtysh_json, vtysh_run

logger = logging.getLogger("liveness")

STARTUP_SECONDS = 120
"""The entrypoint's startup budget, counted from its start."""

REQUEST_SECONDS = 8.0
"""Budget of one probe request for all its vtysh calls, under the chart's
``timeoutSeconds: 10``."""

STARTING = "starting"
RUNNING = "running"
ENDING = "ending"


class Liveness:
    """The lifecycle phase and the daemons enabled at startup.

    Readers and the signal handlers (``ending``) need no lock: attribute
    writes are atomic under the GIL. ``ENDING`` is sticky. ``_lock`` decides
    the end of startup once between the main thread (``startup_ended``,
    ``end``) and the startup budget timer (``expire``): exactly one of them
    wins, and no call waits longer than that decision.
    """

    def __init__(self) -> None:
        self.daemons: tuple[str, ...] = ()
        self.phase = STARTING
        self._lock = threading.Lock()
        self._settled = False
        self._expired = False

    def startup_ended(self, daemons: Sequence[str]) -> bool:
        """Watchfrr was spawned for ``daemons``: ``STARTING`` becomes ``RUNNING``.

        ``False``, and nothing changes, when the budget expired first: the
        timer owns the outcome and is exiting the process.
        """
        with self._lock:
            if self._expired:
                return False
            self._settled = True
            self.daemons = tuple(daemons)
            if self.phase == STARTING:
                self.phase = RUNNING
            return True

    def end(self) -> bool:
        """The main thread decided the end: ``True`` when its outcome stands.

        ``False`` when the budget expired first: the timer owns the outcome,
        the caller writes none.
        """
        with self._lock:
            self.phase = ENDING
            if self._expired:
                return False
            self._settled = True
            return True

    def ending(self) -> None:
        """The end is known; readiness drops at once. Safe from a signal handler."""
        self.phase = ENDING

    def expire(self) -> bool:
        """The startup budget ran out: ``True`` when the main thread had not settled.

        On ``True`` the phase is ``ENDING`` for good, ``startup_ended`` and
        ``end`` return ``False`` from then on, and the caller must exit the
        process. A stop signal alone (``ending``) does not settle startup.
        """
        with self._lock:
            if self._settled:
                return False
            self._settled = self._expired = True
            self.phase = ENDING
            return True


def missing_prefixes(ospf_routes: dict[str, Any], rib: dict[str, Any]) -> frozenset[str]:
    """Return the ospfd destinations zebra does not hold as selected and installed.

    ``ospf_routes`` is ``show ip ospf route json``, ``rib`` is ``show ip route
    json``. Every network and external destination counts, whatever its
    ``routeType`` (``N``, ``N IA``, ``N E1``, ``N E2``, ...): they are keyed by
    prefix (``A.B.C.D/N``). Router entries are keyed by a bare router id and
    are not destinations. A prefix zebra installed through another protocol
    (connected, kernel) covers the ospfd one.
    """
    installed = {
        prefix
        for prefix, routes in rib.items()
        if any(r.get("selected") and r.get("installed") for r in routes)
    }
    return frozenset(key for key in ospf_routes if "/" in key) - installed


def _remaining(deadline: float) -> float:
    """Seconds left until ``deadline``; ``TimeoutExpired`` when none are."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired("vtysh", 0)
    return left


def unanswered(daemons: Sequence[str], deadline: float) -> str | None:
    """The first daemon that fails ``vtysh -d <d> -c 'show version'``, as a reason.

    Each call gets the time left until ``deadline``; on a timeout vtysh is
    killed and reaped (``subprocess.run``). ``None`` when every daemon answers.
    """
    for daemon in daemons:
        try:
            result = vtysh_run("show version", timeout=_remaining(deadline), daemon=daemon)
        except subprocess.TimeoutExpired:
            return f"{daemon}: vtysh timeout"
        except OSError as exc:
            return f"{daemon}: no answer ({exc.strerror})"
        if result.returncode != 0:
            return f"{daemon}: no answer"
    return None


def disagreement(deadline: float) -> str | None:
    """Compare ospfd's routes with zebra's RIB before ``deadline``; a reason or ``None``.

    Any prefix ``missing_prefixes`` reports, a timeout or an error is a reason.
    """
    try:
        ospf_routes = vtysh_json("show ip ospf route json", timeout=_remaining(deadline))
        rib = vtysh_json("show ip route json", timeout=_remaining(deadline))
    except subprocess.TimeoutExpired:
        return "comparison: vtysh timeout"
    except (OSError, VtyshError) as exc:
        logger.warning("ospfd/zebra comparison got no usable answer: %s", exc)
        return "comparison: no usable answer"
    missing = missing_prefixes(ospf_routes, rib)
    return f"missing: {' '.join(sorted(missing))}" if missing else None


state = Liveness()
"""The state the probes serve and the entrypoint moves."""
