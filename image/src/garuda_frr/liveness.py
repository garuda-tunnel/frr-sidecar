"""Cached liveness and readiness verdict for the kubelet probes.

A background thread (``start()``) compares what ospfd selected with what zebra
installed and publishes one immutable ``Snapshot``; ``vty_bridge`` serves
``/livez`` and ``/readyz`` from that single object, so a probe request never
runs vtysh, computes status and reason from one coherent read, and cannot time
out on a loaded node (garuda/frr-sidecar#26).

Liveness fails only on positive evidence that the local control plane is
broken; network state (neighbors, adjacency, route counts, which prefixes
exist) is out of scope, so an isolated node with no neighbors stays live:

* ospfd/zebra disagreement: an ospfd-selected prefix that zebra does not hold
  as selected and installed. A prefix zebra installed through another protocol
  (connected, kernel) covers it. Only the same non-empty set in
  ``MISSING_CHECKS`` consecutive checks fails.
* vtysh hang: no successful check for ``HANG_SECONDS``, counted from the
  checker's start. A single failed or timed-out check is unknown and never
  fails on its own.
* stale snapshot: the published verdict is older than ``HANG_SECONDS`` at
  request time. Whatever stops the checker (a blocked call, a dead thread),
  a green verdict cannot outlive it by more than the hang window.

Before the first successful check liveness is OK (unless the hang clock runs
out) and readiness is not ready: startup is readiness's job.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from garuda_frr.vtysh_client import vtysh_json

logger = logging.getLogger("liveness")

CHECK_INTERVAL = 15
"""Seconds between background checks."""

MISSING_CHECKS = 3
"""Consecutive checks with the same missing prefix set before liveness fails."""

HANG_SECONDS = 300
"""Seconds without a successful vtysh answer, from checker start, before liveness fails."""

_VTYSH_TIMEOUT = 10

_OK = "ok"


@dataclass(frozen=True)
class Snapshot:
    """One published verdict; probes read it once and derive everything from it."""

    ready: bool
    """FRR answered vtysh at least once: started and configured."""

    live: bool
    reason: str
    """``"ok"`` or the evidence that failed liveness."""
    published_at: float
    """``time.monotonic()`` at publication; the probes re-check freshness."""


class Liveness:
    """Verdict state fed by the checker thread; publishes snapshots for probes."""

    def __init__(self, started: float | None = None) -> None:
        self._started = time.monotonic() if started is None else started
        self._last_success: float | None = None
        self._missing: frozenset[str] = frozenset()
        self._missing_streak = 0
        self._snapshot = Snapshot(ready=False, live=True, reason=_OK, published_at=self._started)

    @property
    def snapshot(self) -> Snapshot:
        """The published verdict; immutable, so readers need no lock."""
        return self._snapshot

    def observe_success(self, missing: frozenset[str], now: float) -> None:
        """Record a check that answered; ``missing`` is the disagreement set."""
        self._last_success = now
        self._missing_streak = self._missing_streak + 1 if missing == self._missing else 1
        self._missing = missing
        self._publish(now)

    def observe_unknown(self, now: float) -> None:
        """Record a check that got no usable answer; it proves nothing."""
        self._missing = frozenset()
        self._missing_streak = 0
        self._publish(now)

    @property
    def missing_streak(self) -> int:
        """Consecutive checks with the same missing set."""
        return self._missing_streak

    @property
    def ready(self) -> bool:
        """True once FRR answered vtysh at least once (started, config applied)."""
        return self._snapshot.ready

    def _publish(self, now: float) -> None:
        """Build one coherent snapshot and swap it in (a single reference store)."""
        reason = self._reason(now)
        self._snapshot = Snapshot(
            ready=self._last_success is not None,
            live=reason == _OK,
            reason=reason,
            published_at=now,
        )

    def _reason(self, now: float) -> str:
        if self._missing and self._missing_streak >= MISSING_CHECKS:
            return (
                f"ospfd routes missing from the zebra RIB for {self._missing_streak} "
                f"checks: {sorted(self._missing)}"
            )
        last = self._last_success if self._last_success is not None else self._started
        if now - last >= HANG_SECONDS:
            return f"vtysh unanswered for {int(now - last)}s"
        return _OK

    @staticmethod
    def verdict(snap: Snapshot, now: float) -> tuple[bool, str]:
        """Evaluate a snapshot at request time: a green verdict older than
        ``HANG_SECONDS`` fails, so a checker that stopped publishing cannot
        leave /livez green forever."""
        if snap.live and now - snap.published_at >= HANG_SECONDS:
            age = int(now - snap.published_at)
            return False, f"liveness verdict is stale: no check published for {age}s"
        return snap.live, snap.reason

    def live(self, now: float | None = None) -> tuple[bool, str]:
        """Return ``(ok, reason)`` from the published snapshot, at ``now``."""
        return self.verdict(self._snapshot, time.monotonic() if now is None else now)


def missing_prefixes(ospf_routes: dict, rib: dict) -> frozenset[str]:
    """Return the ospfd-selected prefixes zebra does not hold as installed.

    ``ospf_routes`` is ``show ip ospf route json`` (prefix -> route) and
    ``rib`` is ``show ip route json`` (prefix -> list of candidate routes).
    Router entries (``routeType`` ``R``, keyed by router id) are not prefixes
    and are ignored.
    """
    installed = {
        prefix
        for prefix, routes in rib.items()
        if any(r.get("selected") and r.get("installed") for r in routes)
    }
    return (
        frozenset(
            prefix
            for prefix, route in ospf_routes.items()
            if route.get("routeType", "").strip() in ("N", "E1", "E2", "N E1", "N E2")
        )
        - installed
    )


def check() -> frozenset[str]:
    """Run one comparison; raises when vtysh does not answer."""
    ospf_routes = vtysh_json("show ip ospf route json", timeout=_VTYSH_TIMEOUT)
    rib = vtysh_json("show ip route json", timeout=_VTYSH_TIMEOUT)
    return missing_prefixes(ospf_routes, rib)


state = Liveness()
"""The verdict served by vty_bridge's probes."""


def run_forever(state: Liveness = state) -> None:
    """Thread body: check every ``CHECK_INTERVAL`` seconds and log verdict changes.

    Any exception anywhere in the iteration is one check without a usable
    answer: it is logged with its traceback and never ends the thread, so a
    persistently failing checker fails liveness through the hang clock or
    the stale-snapshot rule instead of freezing it at OK.
    """
    previous: tuple[bool, str] | None = None
    while True:
        try:
            missing = check()
        except Exception:
            logger.exception("liveness check got no usable answer")
            missing = None
        try:
            if missing is None:
                state.observe_unknown(time.monotonic())
            else:
                state.observe_success(missing, time.monotonic())
                if missing:
                    logger.warning(
                        "ospfd routes missing from the zebra RIB (%d checks): %s",
                        state.missing_streak,
                        sorted(missing),
                    )
            verdict = state.live()
            if verdict != previous:
                logger.warning("livez: %s (%s)", "FAIL" if not verdict[0] else "OK", verdict[1])
                previous = verdict
        except Exception:
            # Nothing after the check may kill the thread either (a bug in
            # observe_*, a logging handler, ...); the snapshot goes stale and
            # the probes fail on that.
            logger.exception("liveness checker iteration failed; snapshot not refreshed")
        time.sleep(CHECK_INTERVAL)


def start() -> None:
    """Start the checker thread; safe to call once per process."""
    threading.Thread(target=run_forever, daemon=True, name="liveness-checker").start()
