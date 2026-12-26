"""Tests for garuda_frr.probes, the kubelet probe server, and the vtysh checks
behind it (garuda_frr.liveness).

The handlers are driven through Flask's test client. vtysh is stubbed at the
transport boundary (``subprocess.run`` in ``garuda_frr.vtysh_client``) by
``FakeVtysh``, which records every argv and the timeout it was given and
advances a simulated clock by ``cost`` seconds per call, so the split of the
one 8 s request deadline is asserted exactly. One test runs a real child to
prove a timed-out vtysh is killed and reaped. Contract: image/README.md
("Probes"). That the entrypoint serves this app on 9179 is in
test_entrypoint.py.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import garuda_frr.liveness as liveness
import garuda_frr.probes as probes
import garuda_frr.vty_bridge as vty_bridge
import pytest
from flask.testing import FlaskClient
from garuda_frr import vtysh_client

FIXTURES = Path(__file__).parent / "fixtures"
T0 = 1000.0
DAEMONS = ("mgmtd", "zebra", "ospfd", "staticd")
OSPF = ["vtysh", "-c", "show ip ospf route json"]
RIB = ["vtysh", "-c", "show ip route json"]


def version(daemon: str) -> list[str]:
    return ["vtysh", "-d", daemon, "-c", "show version"]


Outcome = tuple[int, str] | BaseException


class FakeVtysh:
    """``subprocess.run`` stand-in: ``outcomes[tuple(argv)]`` is ``(rc, stdout)``
    or an exception to raise; every ``show version`` answers by default and the
    comparison returns the healthy single-area recording."""

    def __init__(self) -> None:
        self.now = T0
        self.cost = 0.0
        self.calls: list[tuple[list[str], float]] = []
        self.hold: Callable[[], None] | None = None
        """Runs once, inside the first call: a vtysh that blocks."""
        self.outcomes: dict[tuple[str, ...], Outcome] = {
            tuple(OSPF): (0, (FIXTURES / "ospf_route.json").read_text()),
            tuple(RIB): (0, (FIXTURES / "rib.json").read_text()),
        }

    def monotonic(self) -> float:
        return self.now

    def __call__(self, argv: list[str], *, timeout: float, **_kwargs: Any) -> Any:
        self.calls.append((argv, timeout))
        if self.hold is not None:
            hold, self.hold = self.hold, None
            hold()
        self.now += self.cost
        outcome = self.outcomes.get(tuple(argv), (0, "FRRouting 10.7.1"))
        if isinstance(outcome, BaseException):
            raise outcome
        rc, out = outcome
        return subprocess.CompletedProcess(argv, rc, out, "" if rc == 0 else "error")


Probe = tuple[liveness.Liveness, FlaskClient, FakeVtysh]


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> Iterator[Probe]:
    """``(state, client, vtysh)``: a lifecycle past startup with ``DAEMONS``."""
    state = liveness.Liveness()
    state.startup_ended(DAEMONS)
    vtysh = FakeVtysh()
    monkeypatch.setattr(liveness, "state", state)
    monkeypatch.setattr(vtysh_client.subprocess, "run", vtysh)
    monkeypatch.setattr(liveness.time, "monotonic", vtysh.monotonic)
    probes.app.testing = True
    yield state, probes.app.test_client(), vtysh


def _get(client: FlaskClient, path: str) -> tuple[int, Any]:
    resp = client.get(path)
    return resp.status_code, resp.get_json()


def test_probe_server_binds_all_addresses_on_9179(monkeypatch):
    """The kubelet reaches the probes on the pod IP, port 9179 (chart contract):
    ``start()`` hands the server the probe app with host 0.0.0.0, not loopback."""
    served: list[tuple[Any, dict[str, Any]]] = []
    called = threading.Event()

    def serve(app: Any, **kw: Any) -> None:
        served.append((app, kw))
        called.set()

    monkeypatch.setattr(probes, "serve", serve)
    probes.start()
    assert called.wait(timeout=5)
    [(app, kw)] = served
    assert app is probes.app
    assert (kw["host"], kw["port"]) == ("0.0.0.0", 9179)


def test_vtysh_bridge_does_not_serve_probe_paths():
    """The loopback command bridge and the probe server stay separate apps."""
    rules = {rule.rule for rule in vty_bridge.app.url_map.iter_rules()}
    assert not {"/readyz", "/livez"} & rules


def test_healthy_node_both_200_with_the_exact_commands_and_remaining_time(probe):
    """Every enabled daemon is asked once with -d, then ospfd's table and
    zebra's RIB; each call gets what is left of the one 8 s deadline (1 s per
    call here), so the request stays under the kubelet's 10 s timeout."""
    _state, client, vtysh = probe
    vtysh.cost = 1.0
    assert _get(client, "/livez") == (200, {"ok": True, "reason": "ok"})
    assert vtysh.calls == [
        (version("mgmtd"), 8.0),
        (version("zebra"), 7.0),
        (version("ospfd"), 6.0),
        (version("staticd"), 5.0),
        (OSPF, 4.0),
        (RIB, 3.0),
    ]
    vtysh.calls.clear()
    assert _get(client, "/readyz") == (200, {"ok": True, "reason": "ok"})
    assert vtysh.calls == [(version(d), 8.0 - i) for i, d in enumerate(DAEMONS)]


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        ((1, ""), "staticd: no answer"),
        ((2, ""), "staticd: no answer"),
        (FileNotFoundError(2, "No such file or directory"), "staticd: no answer (No such"),
        (subprocess.TimeoutExpired("vtysh", 8), "staticd: vtysh timeout"),
    ],
    ids=["refused", "non-zero", "no-vtysh", "timeout"],
)
@pytest.mark.parametrize("path", ["/livez", "/readyz"])
def test_a_daemon_that_does_not_answer_fails_both_probes(probe, path, outcome, reason):
    """A dead or hung staticd is invisible to the ospfd/zebra comparison; only
    the per-daemon check catches it (README "Probes")."""
    _state, client, vtysh = probe
    vtysh.outcomes[tuple(version("staticd"))] = outcome
    status, body = _get(client, path)
    assert (status, body["ok"]) == (503, False)
    assert body["reason"].startswith(reason)
    assert vtysh.calls[-1][0] == version("staticd"), "nothing runs after a failed check"


def test_missing_prefix_fails_livez_not_readyz(probe):
    """#26: ospfd holds a route zebra did not install. /livez names it; /readyz
    asks only whether the daemons answer."""
    _state, client, vtysh = probe
    rib = json.loads((FIXTURES / "rib.json").read_text())
    del rib["10.201.1.1/32"]
    vtysh.outcomes[tuple(RIB)] = (0, json.dumps(rib))
    assert _get(client, "/livez") == (503, {"ok": False, "reason": "missing: 10.201.1.1/32"})
    assert _get(client, "/readyz")[0] == 200


@pytest.mark.parametrize(
    ("command", "outcome", "reason"),
    [
        (OSPF, subprocess.TimeoutExpired("vtysh", 4), "comparison: vtysh timeout"),
        (RIB, subprocess.TimeoutExpired("vtysh", 3), "comparison: vtysh timeout"),
        (OSPF, (1, ""), "comparison: no usable answer"),
        (RIB, (0, "not json"), "comparison: no usable answer"),
    ],
    ids=["ospf-timeout", "rib-timeout", "ospf-non-zero", "rib-not-json"],
)
def test_comparison_without_a_usable_answer_fails_livez(probe, command, outcome, reason):
    """An unknown comparison is a failure; the kubelet's failureThreshold, not
    the sidecar, decides how many of them end the container."""
    _state, client, vtysh = probe
    vtysh.outcomes[tuple(command)] = outcome
    assert _get(client, "/livez") == (503, {"ok": False, "reason": reason})


def test_spent_deadline_stops_spawning_vtysh(probe):
    """Calls that used up the 8 s leave nothing for the next: it is a timeout
    without a new vtysh process, so the request ends under the kubelet timeout."""
    _state, client, vtysh = probe
    vtysh.cost = 3.0
    assert _get(client, "/livez") == (503, {"ok": False, "reason": "staticd: vtysh timeout"})
    assert vtysh.calls == [
        (version("mgmtd"), 8.0),
        (version("zebra"), 5.0),
        (version("ospfd"), 2.0),
    ]


def test_comparison_gets_only_the_time_left_after_the_daemons(probe):
    """The deadline is per request, not per check: a slow daemon check leaves
    the comparison the rest, and none at all when it is spent."""
    _state, client, vtysh = probe
    vtysh.cost = 2.0
    assert _get(client, "/livez") == (503, {"ok": False, "reason": "comparison: vtysh timeout"})
    assert [argv for argv, _ in vtysh.calls] == [version(d) for d in DAEMONS]


@pytest.mark.parametrize("path", ["/livez", "/readyz"])
def test_ending_fails_both_without_vtysh(probe, path):
    """Once the end is known nothing is checked: both probes are 503."""
    state, client, vtysh = probe
    state.ending()
    assert _get(client, path) == (503, {"ok": False, "reason": "ending"})
    assert vtysh.calls == []


@pytest.mark.parametrize("path", ["/livez", "/readyz"])
def test_end_known_while_a_check_runs_fails_the_probe_even_if_the_check_passes(probe, path):
    """Regression (!38 note 52339): the handlers read the phase only before
    their blocking vtysh checks, so a request in flight when the end became
    known (SIGTERM, a daemon loss) still answered 200 after ENDING.

    Code: image/src/garuda_frr/probes.py::_checked
    Method: the first vtysh call blocks; meanwhile ``state.ending()``; then
    every check succeeds. The answer must be 503 with the phase as reason.
    """
    state, client, vtysh = probe
    entered, release = threading.Event(), threading.Event()

    def blocked() -> None:
        entered.set()
        assert release.wait(5)

    vtysh.hold = blocked
    answers: list[tuple[int, Any]] = []
    request = threading.Thread(target=lambda: answers.append(_get(client, path)))
    request.start()
    assert entered.wait(5)
    state.ending()
    release.set()
    request.join(5)
    assert answers == [(503, {"ok": False, "reason": "ending"})]
    assert len(vtysh.calls) == (6 if path == "/livez" else 4), "every check ran and passed"


def test_starting_is_live_not_ready_without_vtysh(probe, monkeypatch):
    """During startup the entrypoint's 120 s deadline owns the lifecycle; a
    slow start is never ended by the kubelet."""
    _state, client, vtysh = probe
    monkeypatch.setattr(liveness, "state", liveness.Liveness())
    assert _get(client, "/livez") == (200, {"ok": True, "reason": "starting"})
    assert _get(client, "/readyz") == (503, {"ok": False, "reason": "starting"})
    assert vtysh.calls == []


def test_timed_out_vtysh_is_killed_and_reaped(tmp_path, monkeypatch):
    """A hung daemon must not accumulate vtysh processes across probes: the
    real runner kills and reaps the child when the request deadline runs out.

    Method: a fake ``vtysh`` first in PATH records its pid and sleeps; with a
    0.5 s deadline /livez fails on the first daemon and the pid no longer
    exists (a zombie would still answer ``kill -0``).
    """
    pid_file = tmp_path / "pid"
    fake = tmp_path / "vtysh"
    fake.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nexec sleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    state = liveness.Liveness()
    state.startup_ended(["zebra"])
    monkeypatch.setattr(liveness, "state", state)
    monkeypatch.setattr(liveness, "REQUEST_SECONDS", 0.5)
    probes.app.testing = True
    assert _get(probes.app.test_client(), "/livez") == (
        503,
        {"ok": False, "reason": "zebra: vtysh timeout"},
    )
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
