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
* startup never completed: ``show watchfrr`` did not report every supervised
  daemon Up within ``STARTUP_SECONDS`` of the checker's start. Until then
  startup is not a liveness failure: watchfrr restarts daemons in place
  while they come up (see ``image/watchfrr-restart.sh``), and a slow node
  is not a dead one. Evaluated at request time from the snapshot, so a
  checker that published green just before the deadline and then stalled
  still fails at the deadline.

Before the first successful check liveness is OK (unless the hang or the
startup clock runs out) and readiness is not ready: startup is readiness's
job.

Startup completion is published as the marker file ``ALL_UP_MARKER``: the
restart hook reads it to tell a restart request during startup (in-place,
upstream) from one after startup (end the container). The checker polls
``show watchfrr`` every ``STARTUP_CHECK_INTERVAL`` seconds until then; the
route comparison keeps its own ``CHECK_INTERVAL`` cadence from the start.
The marker is written only when every daemon is Up *and* watchfrr reports
no restart in progress: the hook process is itself the running restart
that ``show watchfrr`` reports, so marker and running hook are mutually
exclusive, and a hook forked during startup can never see the marker.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from garuda_frr.vtysh_client import VtyshError, vtysh_json, vtysh_run

logger = logging.getLogger("liveness")

CHECK_INTERVAL = 15
"""Seconds between background checks."""

STARTUP_CHECK_INTERVAL = 2
"""Seconds between checks while startup is not complete yet."""

MISSING_CHECKS = 3
"""Consecutive checks with the same missing prefix set before liveness fails."""

HANG_SECONDS = 300
"""Seconds without a successful vtysh answer, from checker start, before liveness fails."""

STARTUP_SECONDS = 300
"""Seconds from checker start after which an incomplete startup fails liveness."""

ALL_UP_MARKER = Path("/var/run/frr/garuda-all-up")
"""Written once ``show watchfrr`` reported every supervised daemon Up."""

_VTYSH_TIMEOUT = 10

_OK = "ok"

_DAEMON_LINE = re.compile(r"^  (\S+)\s+(\S.*)$")
"""One daemon line of ``show watchfrr``: ``  <name padded to 20> <state>`` (watchfrr.c)."""

_RESTART_LINE = re.compile(r"restart running, pid \d+|restarting in \d+ seconds")
"""A restart in progress: the global one (``    global restart running, pid N``,
indented 4) or a daemon's (``      restart running, pid N`` /
``      restarting in N seconds``, indented 6). The marker must wait for both."""

_IGNORE_SUFFIX = "/Ignoring Timeout"
"""Appended to the state of a daemon watchfrr was told to ignore; it is still Up."""

_UP = "Up"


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

    started: float
    """``time.monotonic()`` of the checker's start; the startup deadline counts from it."""

    startup_complete: bool
    """The all-up marker existed at publication."""


class Liveness:
    """Verdict state fed by the checker thread; publishes snapshots for probes."""

    def __init__(self, started: float | None = None) -> None:
        self._started = time.monotonic() if started is None else started
        self._last_success: float | None = None
        self._missing: frozenset[str] = frozenset()
        self._missing_streak = 0
        self._snapshot = Snapshot(
            ready=False,
            live=True,
            reason=_OK,
            published_at=self._started,
            started=self._started,
            startup_complete=self.startup_complete(),
        )

    @property
    def snapshot(self) -> Snapshot:
        """The published verdict; immutable, so readers need no lock."""
        return self._snapshot

    @property
    def started(self) -> float:
        """``time.monotonic()`` of the checker's start; every deadline counts from it."""
        return self._started

    def startup_complete(self) -> bool:
        """True once the all-up marker exists; it is never removed afterwards."""
        return ALL_UP_MARKER.exists()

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
            started=self._started,
            startup_complete=self.startup_complete(),
        )

    def _reason(self, now: float) -> str:
        if self._missing and self._missing_streak >= MISSING_CHECKS:
            return (
                f"ospfd routes missing from the zebra RIB for {self._missing_streak} "
                f"checks: {sorted(self._missing)}"
            )
        return self._startup_reason(now) or self._hang_reason(now) or _OK

    def _startup_reason(self, now: float) -> str:
        """Startup rule, from the checker's start; empty while within the window."""
        if now - self._started >= STARTUP_SECONDS and not self.startup_complete():
            return "FRR startup did not complete: not every daemon was seen Up by watchfrr"
        return ""

    def _hang_reason(self, now: float) -> str:
        """Hang rule, from the last answer (or the start); empty while within the window."""
        last = self._last_success if self._last_success is not None else self._started
        if now - last >= HANG_SECONDS:
            return f"vtysh unanswered for {int(now - last)}s"
        return ""

    @staticmethod
    def verdict(snap: Snapshot, now: float) -> tuple[bool, str]:
        """Evaluate a snapshot at request time, so that a checker which
        stopped publishing cannot leave /livez green past a deadline: the
        startup deadline counts from ``snap.started``, and a green verdict
        older than ``HANG_SECONDS`` is stale. Evidence already published
        (a disagreement) outranks the deadline."""
        if not snap.live:
            return False, snap.reason
        # The marker itself, not only the snapshot: it may have been written
        # after the last publication.
        if (
            not snap.startup_complete
            and now - snap.started >= STARTUP_SECONDS
            and not ALL_UP_MARKER.exists()
        ):
            return False, "FRR startup did not complete: not every daemon was seen Up by watchfrr"
        if now - snap.published_at >= HANG_SECONDS:
            age = int(now - snap.published_at)
            return False, f"liveness verdict is stale: no check published for {age}s"
        return True, snap.reason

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


def daemon_states(show_watchfrr: str) -> dict[str, str]:
    """Parse ``show watchfrr`` (plain text: 10.7.1 has no JSON form) into
    ``{daemon: state}``.

    The daemon lines are ``  <name padded to 20> <state>`` where state is one
    of Init, Down, Connecting, Up, Unresponsive, optionally followed by
    ``/Ignoring Timeout`` (``watchfrr.c``, ``watchfrr_status``). Every other
    line of that output has no such shape: the header is not indented by two
    spaces and the ``restart running, pid N`` / ``restarting in N seconds``
    lines are indented by six. An empty result means nothing supervised could
    be parsed, and is never "all up".
    """
    states = {}
    for line in show_watchfrr.splitlines():
        match = _DAEMON_LINE.match(line)
        if match:
            states[match[1]] = match[2].removesuffix(_IGNORE_SUFFIX)
    return states


def all_up(states: dict[str, str]) -> bool:
    """True when every daemon watchfrr supervises is Up; an empty dict is not."""
    return bool(states) and all(state == _UP for state in states.values())


def restart_running(show_watchfrr: str) -> bool:
    """True while ``show watchfrr`` reports any restart in progress, the global
    one or a daemon's. The restart is the hook process itself: until it has
    returned, a request watchfrr forked during startup may still be pending,
    so the marker (which switches the hook to ending the container) must not
    exist yet."""
    return _RESTART_LINE.search(show_watchfrr) is not None


def mark_startup_complete() -> None:
    """Write the marker the restart hook switches on; logged, never raised: a
    read-only ``/var/run/frr`` must not kill the checker (the hook then stays
    in its startup branch, and this rule fails liveness after the window)."""
    try:
        ALL_UP_MARKER.touch()
    except OSError as exc:
        logger.error("cannot write %s: %s", ALL_UP_MARKER, exc)
        return
    logger.warning("watchfrr reports every daemon Up; startup complete")


state = Liveness()
"""The verdict served by vty_bridge's probes."""


def run_forever(state: Liveness = state) -> None:
    """Thread body: check every ``CHECK_INTERVAL`` seconds and log verdict changes.

    While startup is not complete, the loop runs every ``STARTUP_CHECK_INTERVAL``
    seconds and asks watchfrr (``show watchfrr``) which daemons are Up; the
    first check that sees all of them, and no restart in progress, writes
    ``ALL_UP_MARKER``. The ospfd/zebra comparison keeps its own
    ``CHECK_INTERVAL`` cadence from the checker's start, so its "3 checks in
    a row" keeps meaning at least 30 s however fast the loop runs.

    Any exception anywhere in the iteration is one check without a usable
    answer: it is logged with its traceback and never ends the thread, so a
    persistently failing checker fails liveness through the hang clock or
    the stale-snapshot rule instead of freezing it at OK.
    """
    previous: tuple[bool, str] | None = None
    next_due = state.started
    while True:
        try:
            # CHECK_INTERVAL after the previous comparison started, never a
            # backlog: after a stall there is one comparison, not a replay of
            # the missed ones, so three in a row always span >= 30 s.
            now = time.monotonic()
            if now >= next_due:
                next_due = now + CHECK_INTERVAL
                try:
                    missing = check()
                except Exception:
                    logger.exception("liveness check got no usable answer")
                    missing = None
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
            if not state.startup_complete():
                _observe_startup(state)
            verdict = state.live()
            if verdict != previous:
                logger.warning("livez: %s (%s)", "FAIL" if not verdict[0] else "OK", verdict[1])
                previous = verdict
        except Exception:
            # Nothing after the check may kill the thread either (a bug in
            # observe_*, a logging handler, ...); the snapshot goes stale and
            # the probes fail on that.
            logger.exception("liveness checker iteration failed; snapshot not refreshed")
        # Wake for the next comparison exactly when due; during startup also
        # every STARTUP_CHECK_INTERVAL for the watchfrr poll.
        wait = max(0.0, next_due - time.monotonic())
        if not state.startup_complete():
            wait = min(wait, STARTUP_CHECK_INTERVAL)
        time.sleep(wait)


def _observe_startup(state: Liveness) -> None:
    """Ask watchfrr for its daemon states and mark startup once all are Up
    and no restart is running.

    A vtysh failure here is logged and retried on the next check: a daemon
    that is still starting, or one that never does, simply keeps the marker
    absent. vtysh may hang on a stopped daemon, so the call is time-bounded.
    """
    try:
        result = vtysh_run("show watchfrr", timeout=_VTYSH_TIMEOUT)
        if result.returncode != 0:
            raise VtyshError(f"returncode={result.returncode} stderr={result.stderr!r}")
    except Exception as exc:
        logger.warning("show watchfrr failed; startup not complete yet: %s", exc)
        return
    states = daemon_states(result.stdout)
    if not all_up(states):
        logger.info("waiting for FRR daemons to come up: %s", states)
    elif restart_running(result.stdout):
        logger.info("all daemons Up, a watchfrr restart is still running: %s", states)
    else:
        mark_startup_complete()


def start() -> None:
    """Start the checker thread; safe to call once per process."""
    threading.Thread(target=run_forever, daemon=True, name="liveness-checker").start()
