"""Tests for garuda_frr.liveness and the cached /livez and /readyz probes.

Fixtures in fixtures/ are recorded FRR 10.7 output (see fixtures/README.md).
The verdict logic runs against that JSON with a fake clock; the Flask handlers
are driven through the shared ``liveness.state``. Network state (neighbors,
adjacency, route counts) must never influence liveness, and probe requests
must never run vtysh: a per-request call failed readiness 54 times in 14 h on a
loaded node while OSPF was healthy (garuda/frr-sidecar#26).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import garuda_frr.liveness as liveness
import garuda_frr.vty_bridge as vty_bridge
import pytest
from garuda_frr import vtysh_client
from garuda_frr.liveness import Liveness, Snapshot, missing_prefixes

FIXTURES = Path(__file__).parent / "fixtures"
T0 = 1000.0


@pytest.fixture
def ospf_routes() -> dict:
    return json.loads((FIXTURES / "ospf_route.json").read_text())


@pytest.fixture
def rib() -> dict:
    return json.loads((FIXTURES / "rib.json").read_text())


@pytest.fixture
def incident(ospf_routes: dict, rib: dict) -> tuple[dict, dict]:
    """The incident shape: ospfd holds the peer's 6 routes, zebra installed 2.

    Zebra's RIB is the recording with four of the six ospf prefixes removed,
    as when ospfd and zebra disagree after a zebra crash (#26).
    """
    for prefix in ("10.201.1.3/32", "10.201.1.4/32", "10.201.1.5/32", "10.201.1.6/32"):
        del rib[prefix]
    return ospf_routes, rib


def live(
    state: Liveness, now: float = T0 + 5 * liveness.CHECK_INTERVAL
) -> tuple[bool, str]:
    """Evaluate the verdict at a fixed request time inside the fake clock."""
    return state.live(now)


def feed(state: Liveness, answers: list, start: float = T0) -> Liveness:
    """Feed the state one answer per 15 s check: a missing set, or None for unknown."""
    for i, missing in enumerate(answers):
        if missing is None:
            state.observe_unknown(start + i * liveness.CHECK_INTERVAL)
        else:
            state.observe_success(
                frozenset(missing), start + i * liveness.CHECK_INTERVAL
            )
    return state


@pytest.fixture
def probe_state(monkeypatch):
    """Replace the served state with a fresh one (clock at T0) and return
    ``(state, client, clock)``: ``clock[0]`` is the request-time monotonic
    value the probe uses for the freshness check."""
    state = Liveness(started=T0)
    monkeypatch.setattr(liveness, "state", state)
    clock = [T0]
    monkeypatch.setattr(vty_bridge.time, "monotonic", lambda: clock[0])
    vty_bridge.readyz_app.testing = True
    return state, vty_bridge.readyz_app.test_client(), clock


# ---------------------------------------------------------------------------
# ospfd/zebra disagreement
# ---------------------------------------------------------------------------


def test_missing_prefixes_healthy_node_has_none(ospf_routes, rib):
    """A converged node reports no disagreement."""
    assert missing_prefixes(ospf_routes, rib) == frozenset()


def test_missing_prefixes_ignores_connected_and_local_zebra_routes(ospf_routes, rib):
    """The OSPF network on the attached subnet is covered by zebra's connected route."""
    assert ospf_routes["10.200.0.0/24"]["routeType"] == "N"
    assert rib["10.200.0.0/24"][0]["protocol"] == "connected"
    assert "10.200.0.0/24" not in missing_prefixes(ospf_routes, rib)


def test_missing_prefixes_requires_selected_and_installed(ospf_routes, rib):
    """An ospf prefix zebra lists but did not select for the FIB counts as missing."""
    rib["10.201.1.1/32"][0].pop("selected")
    assert missing_prefixes(ospf_routes, rib) == {"10.201.1.1/32"}


def test_missing_prefixes_requires_installed(ospf_routes, rib):
    """A route zebra selected but did not install into the FIB counts as missing."""
    del rib["10.201.1.1/32"][0]["installed"]
    assert missing_prefixes(ospf_routes, rib) == {"10.201.1.1/32"}


def test_missing_prefixes_ignores_router_entries(ospf_routes, rib):
    """Router entries (routeType R, keyed by router id) are not prefixes.

    Regression: counted as missing, they failed liveness on a healthy node.
    """
    assert ospf_routes["10.200.0.12"]["routeType"].strip() == "R"
    assert missing_prefixes(ospf_routes, rib) == frozenset()


def test_incident_fails_only_after_three_identical_checks(incident):
    """ospfd 12 routes vs zebra 3: FAIL on the third identical check, not before."""
    missing = missing_prefixes(*incident)
    state = feed(Liveness(started=T0), [missing] * 2)
    assert live(state, T0 + 2 * liveness.CHECK_INTERVAL) == (True, "ok")
    state = feed(Liveness(started=T0), [missing] * 3)
    ok, reason = live(state, T0 + 3 * liveness.CHECK_INTERVAL)
    assert ok is False
    assert sorted(missing)[0] in reason


def test_disagreement_that_clears_never_fails(incident):
    """A mismatch gone by the second check is a transient; never FAIL."""
    missing = missing_prefixes(*incident)
    state = feed(
        Liveness(started=T0), [missing, frozenset(), missing, missing, frozenset()]
    )
    assert live(state)[0] is True


def test_changing_missing_set_resets_the_counter(incident):
    """Each change of the missing set restarts the count; two looks never fail."""
    state = feed(
        Liveness(started=T0), [{"10.201.1.1/32"}, {"10.201.1.2/32"}, {"10.201.1.1/32"}]
    )
    assert live(state)[0] is True


def test_unknown_check_resets_the_counter(incident):
    """A check without an answer proves nothing and breaks the consecutive run."""
    missing = missing_prefixes(*incident)
    state = feed(Liveness(started=T0), [missing, None, missing, missing])
    assert live(state)[0] is True


def test_empty_ospf_table_is_live(rib):
    """An isolated node (no neighbors, no ospfd routes) is live."""
    assert missing_prefixes({}, rib) == frozenset()
    assert live(feed(Liveness(started=T0), [frozenset()] * 5))[0] is True


# ---------------------------------------------------------------------------
# vtysh hang, counted from checker start
# ---------------------------------------------------------------------------


def test_no_answer_for_five_minutes_from_start_fails():
    """The hang clock starts with the checker: FRR that never answers is not live."""
    state = Liveness(started=T0)
    state.observe_unknown(T0 + 285)
    assert state.live(T0 + 285) == (True, "ok")
    assert state.ready is False
    state.observe_unknown(T0 + 300)
    assert state.live(T0 + 300) == (False, "vtysh unanswered for 300s")


def test_timeouts_under_five_minutes_stay_live():
    """19 timed-out checks (285 s) are unknown, never a failure."""
    state = feed(Liveness(started=T0), [None] * 19)
    assert state.live(T0 + 19 * liveness.CHECK_INTERVAL) == (True, "ok")
    assert state.ready is False


def test_five_minutes_without_answer_fails():
    """No vtysh answer for 5 minutes after the last success fails, at the boundary."""
    state = Liveness(started=T0)
    state.observe_success(frozenset(), T0)
    state.observe_unknown(T0 + 285)
    assert state.live(T0 + 285) == (True, "ok")
    assert state.ready is True
    state.observe_unknown(T0 + 300)
    ok, reason = state.live(T0 + 300)
    assert ok is False
    assert "vtysh unanswered" in reason


def test_one_success_resets_the_hang_clock():
    """A single answer in between restarts the 5-minute window."""
    state = Liveness(started=T0)
    state.observe_success(frozenset(), T0)
    state.observe_unknown(T0 + 15)
    state.observe_success(frozenset(), T0 + 290)
    state.observe_unknown(T0 + 305)
    assert state.live(T0 + 305) == (True, "ok")


# ---------------------------------------------------------------------------
# Probes: one immutable snapshot
# ---------------------------------------------------------------------------


def test_snapshot_is_immutable_and_coherent(incident):
    """Probes derive status and reason from one frozen object."""
    missing = missing_prefixes(*incident)
    state = feed(Liveness(started=T0), [missing] * 3)
    snap = state.snapshot
    assert isinstance(snap, Snapshot)
    with pytest.raises(AttributeError):
        snap.live = True  # type: ignore[misc]
    assert (snap.live, snap.ready) == (False, True)
    assert sorted(missing)[0] in snap.reason


def test_snapshot_read_once_per_request(probe_state, monkeypatch):
    """Each probe reads ``state.snapshot`` exactly once; no second read for the body."""
    _state, client, _clock = probe_state
    reads = []
    real = Liveness.snapshot
    monkeypatch.setattr(
        Liveness,
        "snapshot",
        property(lambda self: reads.append(1) or real.fget(self)),
    )
    assert client.get("/livez").status_code == 200
    assert client.get("/readyz").status_code == 503
    assert reads == [1, 1]


def test_before_first_check_livez_ok_readyz_not_ready(probe_state):
    """Before the first answer liveness is OK; startup is readiness's job."""
    _state, client, _clock = probe_state
    assert client.get("/livez").status_code == 200
    assert client.get("/readyz").status_code == 503


def test_readyz_ok_after_first_answer(probe_state):
    """One successful vtysh answer means started and configured."""
    state, client, _clock = probe_state
    state.observe_success(frozenset(), T0)
    assert client.get("/readyz").status_code == 200


def test_livez_serves_the_cached_verdict_with_reason(probe_state):
    """The 503 body names the evidence so an operator can read it from events."""
    state, client, clock = probe_state
    feed(state, [{"10.201.1.1/32", "10.201.1.2/32"}] * 3)
    clock[0] = T0 + 3 * liveness.CHECK_INTERVAL
    resp = client.get("/livez")
    assert resp.status_code == 503
    body = resp.get_json()
    assert body["ok"] is False
    assert "10.201.1.1/32" in body["reason"]


def test_stale_green_verdict_fails_livez_after_five_minutes(probe_state):
    """/livez is 503 once the published snapshot is older than HANG_SECONDS at
    request time: a checker that stopped publishing (dead or blocked anywhere)
    cannot leave a green verdict forever. One second less is still 200."""
    state, client, clock = probe_state
    feed(state, [frozenset()] * 3)
    published = state.snapshot.published_at
    clock[0] = published + liveness.HANG_SECONDS - 1
    assert client.get("/livez").status_code == 200
    clock[0] = published + liveness.HANG_SECONDS
    resp = client.get("/livez")
    assert resp.status_code == 503
    assert "stale" in resp.get_json()["reason"]
    assert state.snapshot.live is True  # the snapshot itself is untouched


def test_checker_stops_publishing_after_green_livez_fails(probe_state):
    """A checker thread that blocks after one green verdict: /livez fails at the
    hang boundary measured from the last publication (fake clock)."""
    state, client, clock = probe_state
    state.observe_success(frozenset(), T0)
    assert client.get("/livez").status_code == 200
    clock[0] = T0 + liveness.HANG_SECONDS
    assert client.get("/livez").status_code == 503


def test_checker_survives_exception_outside_check(monkeypatch, caplog):
    """A bug after the check (in observe_*, in logging) must not kill the thread
    either: the iteration is logged and the loop goes on; a later good check
    still publishes, and until then the snapshot goes stale."""
    calls = []
    monkeypatch.setattr(liveness, "check", lambda: calls.append(1) or frozenset())
    clock = [T0]
    monkeypatch.setattr(liveness.time, "monotonic", lambda: clock[0])

    def advance(_seconds):
        clock[0] += liveness.CHECK_INTERVAL
        if clock[0] > T0 + 3 * liveness.CHECK_INTERVAL:
            raise StopIteration

    monkeypatch.setattr(liveness.time, "sleep", advance)
    state = Liveness(started=T0)
    real = state.observe_success
    boom = RuntimeError("bug in observe")

    def observe_success(missing, now):
        if len(calls) == 1:
            raise boom
        real(missing, now)

    monkeypatch.setattr(state, "observe_success", observe_success)
    with caplog.at_level("WARNING"), pytest.raises(StopIteration):
        liveness.run_forever(state)
    assert len(calls) == 4
    assert caplog.text.count("iteration failed") == 1
    assert "RuntimeError: bug in observe" in caplog.text
    # The 2nd..4th checks published again (the 4th at T0+45; the clock then moved on).
    assert state.snapshot.published_at == T0 + 3 * liveness.CHECK_INTERVAL


def test_probes_never_call_vtysh(probe_state, monkeypatch):
    """Probe requests must not touch vtysh: the kubelet timeout is 1 s."""
    _state, client, _clock = probe_state

    def forbidden(*_args, **_kwargs):
        raise AssertionError("probe ran vtysh")

    monkeypatch.setattr(liveness, "vtysh_json", forbidden)
    monkeypatch.setattr("garuda_frr.vty_bridge.vtysh_run", forbidden)
    assert client.get("/livez").status_code == 200
    assert client.get("/readyz").status_code == 503


# ---------------------------------------------------------------------------
# Checker loop
# ---------------------------------------------------------------------------


def test_checker_thread_records_unknown_and_success(monkeypatch, caplog):
    """The loop turns vtysh failures into unknown and answers into the state.

    It runs until its sleep is stopped; each iteration is one 15 s check.
    """
    state = Liveness(started=T0)
    outcomes = iter(
        [
            subprocess.TimeoutExpired("vtysh", 10),
            vtysh_client.VtyshError("returncode=1"),
            OSError("vtysh: exec failed"),
            frozenset({"10.201.1.1/32"}),
            frozenset({"10.201.1.1/32"}),
            frozenset({"10.201.1.1/32"}),
        ]
    )

    def next_check():
        out = next(outcomes)
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(liveness, "check", next_check)
    sleeps = 0

    def stop_after(count):
        nonlocal sleeps
        sleeps += 1
        if sleeps >= count:
            raise StopIteration

    monkeypatch.setattr(liveness.time, "sleep", lambda _s: stop_after(6))
    with caplog.at_level("WARNING"), pytest.raises(StopIteration):
        liveness.run_forever(state)
    # Three unknown checks reset the streak; three identical answers then fail.
    assert live(state)[0] is False
    assert "livez: FAIL" in caplog.text
    assert sum("no usable answer" in line for line in caplog.messages) == 3


def test_checker_survives_unexpected_exception_and_fails_after_hang(
    monkeypatch, caplog
):
    """Any exception is one unanswered check, logged with its traceback.

    The thread must never die: a checker that crashes on every check fails
    liveness through the hang clock after 5 minutes instead of freezing at OK.
    """

    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(liveness, "check", boom)
    # Fake clock: the loop is check -> observe(now) -> sleep; each sleep advances
    # one interval. 21 checks observe unknowns at T0 .. T0+300; then stop.
    clock = [T0]
    monkeypatch.setattr(liveness.time, "monotonic", lambda: clock[0])

    def advance(_seconds):
        clock[0] += liveness.CHECK_INTERVAL
        if clock[0] > T0 + 20 * liveness.CHECK_INTERVAL:
            raise StopIteration

    monkeypatch.setattr(liveness.time, "sleep", advance)
    state = Liveness(started=T0)
    with caplog.at_level("WARNING"), pytest.raises(StopIteration):
        liveness.run_forever(state)
    assert state.live(clock[0]) == (False, "vtysh unanswered for 300s")
    assert state.ready is False
    assert caplog.text.count("RuntimeError: boom") == 21
    assert "Traceback (most recent call last)" in caplog.text


def test_check_uses_recorded_json_through_vtysh_boundary(monkeypatch, incident):
    """check() feeds the recorded ospf and RIB JSON through missing_prefixes."""
    ospf_routes, rib = incident
    outputs = iter([ospf_routes, rib])
    monkeypatch.setattr(liveness, "vtysh_json", lambda *_args, **_kwargs: next(outputs))
    assert liveness.check() == missing_prefixes(*incident)
