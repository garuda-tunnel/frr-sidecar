"""Tests for garuda_frr.liveness: the lifecycle phase, the startup-end
decision between the main thread and the budget timer, and the ospfd/zebra
classification.

Classification runs against recorded FRR 10.7.1 JSON (fixtures/README.md).
The vtysh checks, their deadline and the HTTP verdicts are driven through the
handlers in test_probes.py.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest
from garuda_frr.liveness import ENDING, RUNNING, STARTING, Liveness, missing_prefixes

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / name).read_text())
    return data


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def test_healthy_single_area_node_has_no_missing_prefix():
    """A converged node reports nothing; the attached network is covered by connected.
    The router entry (keyed by a bare router id, with no route to it in zebra)
    never counts as missing."""
    ospf = _load("ospf_route.json")
    rib = _load("rib.json")
    assert "10.200.0.12" in ospf and "10.200.0.12/32" not in rib
    assert missing_prefixes(ospf, rib) == frozenset()


def test_route_zebra_holds_but_did_not_select_or_install_is_missing():
    """Zebra must hold the prefix as selected AND installed."""
    ospf = _load("ospf_route.json")
    for key in ("selected", "installed"):
        rib = _load("rib.json")
        del rib["10.201.1.1/32"][0][key]
        assert missing_prefixes(ospf, rib) == {"10.201.1.1/32"}, key


def test_inter_area_network_counts_two_area_recording():
    """Regression (!36 note 52185): a hardcoded routeType list skipped ``N IA``,
    so a missing inter-area network never failed liveness.

    Code: image/src/garuda_frr/liveness.py::missing_prefixes
    Method: the recorded two-area view (fixtures/README.md) is healthy as
    recorded; removing each N IA prefix from zebra makes exactly it missing,
    and the router entries (ABR, inter-area ASBR) never are.
    """
    ospf = _load("ospf_route_two_area.json")
    rib = _load("rib_two_area.json")
    inter_area = sorted(k for k, v in ospf.items() if v.get("routeType") == "N IA")
    routers = [k for k in ospf if "/" not in k]
    assert inter_area, "the recording must contain N IA destinations"
    assert routers, "the recording must contain router entries"
    assert missing_prefixes(ospf, rib) == frozenset()
    for prefix in inter_area:
        pruned = {k: v for k, v in rib.items() if k != prefix}
        assert missing_prefixes(ospf, pruned) == {prefix}


# ---------------------------------------------------------------------------
# Phase
# ---------------------------------------------------------------------------


def test_startup_end_publishes_the_daemons_and_running():
    """The probes check exactly the daemons watchfrr was spawned for."""
    state = Liveness()
    assert (state.phase, state.daemons) == (STARTING, ())
    state.startup_ended(["mgmtd", "zebra", "staticd"])
    assert (state.phase, state.daemons) == (RUNNING, ("mgmtd", "zebra", "staticd"))


@pytest.mark.parametrize("started", [False, True], ids=["during-startup", "after-startup"])
def test_ending_is_sticky(started):
    """A stop signal that lands right before the startup end must not be undone
    by it: the probes would report a stopping container as running."""
    state = Liveness()
    if started:
        state.startup_ended(["zebra"])
    state.ending()
    state.startup_ended(["zebra"])
    assert state.phase == ENDING


# ---------------------------------------------------------------------------
# Startup end: the main thread or the budget timer, exactly one
# ---------------------------------------------------------------------------


def _returns_promptly(call: Any, *args: Any) -> Any:
    """Run ``call(*args)`` in a thread that must finish within 5 s; its result.

    A thread: if the call blocked on the lock, the test fails instead of hanging.
    """
    result: list[Any] = []
    thread = threading.Thread(target=lambda: result.append(call(*args)), daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive(), f"{call.__name__} blocked"
    return result[0]


def test_startup_end_after_the_budget_won_returns_promptly_without_ready():
    """Regression (!38 note 52404): the winning timer kept the lock held, so a
    timer that failed before its exit left the main thread blocked here for
    good. After expiry the startup end must return at once and change nothing:
    Ready would race the timer's exit.

    Code: image/src/garuda_frr/liveness.py::Liveness.expire, ::Liveness.startup_ended
    Assertion: ``startup_ended`` returns False promptly; phase stays ENDING,
    no daemons are published.
    """
    state = Liveness()
    assert state.expire() is True
    assert _returns_promptly(state.startup_ended, ["zebra"]) is False
    assert (state.phase, state.daemons) == (ENDING, ())


def test_end_after_the_budget_won_returns_promptly_without_an_outcome():
    """Regression (!38 note 52404): after expiry the main thread's own end must
    return at once and report that the timer owns the outcome, so the
    entrypoint writes no second termination message or exit code.

    Code: image/src/garuda_frr/liveness.py::Liveness.end
    Assertion: ``end`` returns False promptly (also after a startup end
    attempt); phase stays ENDING.
    """
    state = Liveness()
    assert state.expire() is True
    assert _returns_promptly(state.startup_ended, ["zebra"]) is False
    assert _returns_promptly(state.end) is False
    assert state.phase == ENDING


@pytest.mark.parametrize("main_thread", ["startup_ended", "end"])
def test_main_thread_settling_first_disarms_the_budget(main_thread):
    """Startup that ended (or ended by itself) just before the deadline is not
    killed by the timer firing afterwards, and the main thread keeps its outcome."""
    state = Liveness()
    assert getattr(state, main_thread)(*((["zebra"],) if main_thread == "startup_ended" else ()))
    phase = state.phase
    assert state.expire() is False
    assert state.phase == phase
    assert _returns_promptly(state.end) is True


def test_a_stop_signal_alone_does_not_disarm_the_budget():
    """A TERM handler only drops readiness; if the main thread is blocked and
    never acts on it, the budget still ends the container."""
    state = Liveness()
    state.ending()
    assert state.expire() is True
