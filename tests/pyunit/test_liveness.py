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

    It runs until its sixth sleep is stopped; each iteration is one 15 s
    check on the clock (the loop compares on a 15 s grid from its start).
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
    clock = [T0]
    monkeypatch.setattr(liveness.time, "monotonic", lambda: clock[0])
    sleeps = 0

    def advance(seconds):
        nonlocal sleeps
        clock[0] += seconds
        sleeps += 1
        if sleeps >= 6:
            raise StopIteration

    monkeypatch.setattr(liveness.time, "sleep", advance)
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


# ---------------------------------------------------------------------------
# Startup completion: the garuda-all-up marker
# ---------------------------------------------------------------------------

WATCHFRR_STARTING = (FIXTURES / "show_watchfrr_starting.txt").read_text()
WATCHFRR_ALL_UP = (FIXTURES / "show_watchfrr_all_up.txt").read_text()
WATCHFRR_ALL_UP_RESTARTING = (FIXTURES / "show_watchfrr_all_up_restarting.txt").read_text()


@pytest.fixture
def not_started(all_up_marker: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Remove the autouse marker: startup has not completed."""
    all_up_marker.unlink()
    return all_up_marker


@pytest.fixture
def unwritable_marker(all_up_marker: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The marker's parent is a plain file: creating it fails for any user."""
    all_up_marker.unlink()
    all_up_marker.write_text("not a directory")
    marker = all_up_marker / "garuda-all-up"
    monkeypatch.setattr(liveness, "ALL_UP_MARKER", marker)
    return marker


def test_daemon_states_parses_the_recorded_startup_output():
    """``show watchfrr`` is plain text (no JSON form in 10.7.1): one line per
    daemon, ``  <name padded to 20> <state>``, plus header lines, a
    ``global restart running`` line and blank lines. Recorded byte-exact from
    the real container during startup (all four Down) and after it (all Up)."""
    down = {"mgmtd": "Down", "zebra": "Down", "ospfd": "Down", "staticd": "Down"}
    assert liveness.daemon_states(WATCHFRR_STARTING) == down
    assert liveness.daemon_states(WATCHFRR_ALL_UP) == dict.fromkeys(down, "Up")


def test_daemon_states_ignores_restart_lines_and_ignoring_timeout():
    """The lines watchfrr adds between daemons (restart running, back-off)
    are indented by six and are not daemons; ``Up/Ignoring Timeout`` is Up
    (the operator told watchfrr not to restart it); any other state is not."""
    text = "\n".join(
        [
            "watchfrr global phase: Startup",
            "  zebra                Up",
            "      restart running, pid 42",
            "  ospfd                Unresponsive/Ignoring Timeout",
            "  staticd              Down",
            "      restarting in 5 seconds (5s backoff interval)",
            "  bgpd                 Connecting",
            "  mgmtd                Init",
            "",
        ]
    )
    assert liveness.daemon_states(text) == {
        "zebra": "Up",
        "ospfd": "Unresponsive",
        "staticd": "Down",
        "bgpd": "Connecting",
        "mgmtd": "Init",
    }
    assert liveness.daemon_states("watchfrr global phase: Idle\n") == {}


def test_one_daemon_not_up_is_not_all_up():
    """The marker needs every supervised daemon Up in the same check."""
    up = liveness.daemon_states(WATCHFRR_ALL_UP)
    assert liveness.all_up(up) is True
    assert liveness.all_up({**up, "staticd": "Down"}) is False
    assert liveness.all_up({**up, "ospfd": "Connecting"}) is False
    assert liveness.all_up({**up, "ospfd": "Unresponsive"}) is False
    assert liveness.all_up({}) is False  # nothing parsed is never all up


def test_restart_running_is_detected_in_the_recorded_output():
    """``show watchfrr`` reports a restart in progress as the global line
    (indent 4, during the initial ``restart all``) or under a daemon
    (indent 6, after the daemon lines). Both must be recognised, and the
    header's ``Restart Command:`` line is not a running restart."""
    assert liveness.restart_running(WATCHFRR_STARTING) is True  # global restart running
    assert liveness.restart_running(WATCHFRR_ALL_UP_RESTARTING) is True  # per daemon
    assert liveness.restart_running(WATCHFRR_ALL_UP) is False
    backing_off = (
        "  staticd              Down\n      restarting in 8 seconds (20s backoff interval)\n"
    )
    assert liveness.restart_running(backing_off) is True


def test_all_up_daemons_with_a_restart_still_running_do_not_mark_startup(
    monkeypatch, not_started, caplog
):
    """Regression: the marker and a running restart are mutually exclusive.

    The hook process is itself the restart that ``show watchfrr`` reports.
    With the marker written while that restart is still running, a hook
    forked during startup could read the marker and end the container for a
    request that belonged to startup. The recorded output here (all four
    daemons Up, ``restart running, pid 141``) is the real cut-over moment
    of the slow-start scenario.

    Code: garuda_frr.liveness._observe_startup
    Assertion: every check that reports a restart leaves the marker absent,
    however many there are; the first check without one writes it."""

    def run(answers: list[str], until: float, caplog) -> None:
        monkeypatch.setattr(
            liveness,
            "vtysh_run",
            lambda *_a, **_k: subprocess.CompletedProcess(["vtysh"], 0, stdout=next(answers)),
        )
        clock = [T0]

        def advance(seconds):
            clock[0] += seconds
            if clock[0] >= until:
                raise StopIteration

        monkeypatch.setattr(liveness.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(liveness.time, "sleep", advance)
        monkeypatch.setattr(liveness, "check", lambda: frozenset())
        with caplog.at_level("INFO"), pytest.raises(StopIteration):
            liveness.run_forever(Liveness(started=T0))

    # Three checks, all daemons Up each time, a restart running each time.
    run(iter([WATCHFRR_ALL_UP_RESTARTING] * 3), T0 + 3 * liveness.STARTUP_CHECK_INTERVAL, caplog)
    assert not not_started.exists()
    assert caplog.text.count("a watchfrr restart is still running") == 3
    # The restart is gone: the very next check writes the marker.
    run(iter([WATCHFRR_ALL_UP, WATCHFRR_ALL_UP]), T0 + 2 * liveness.STARTUP_CHECK_INTERVAL, caplog)
    assert not_started.is_file()


def test_checker_writes_the_marker_once_every_daemon_is_up(monkeypatch, not_started):
    """The checker asks ``show watchfrr`` and writes the marker only when all
    daemons are Up; one daemon still Down leaves it absent for the next check.
    The loop runs every ``STARTUP_CHECK_INTERVAL`` until then and every
    ``CHECK_INTERVAL`` after."""
    answers = iter([WATCHFRR_STARTING, WATCHFRR_ALL_UP, WATCHFRR_ALL_UP])
    commands = []

    def fake_run(command, timeout=None):
        commands.append(command)
        return subprocess.CompletedProcess(["vtysh"], 0, stdout=next(answers), stderr="")

    monkeypatch.setattr(liveness, "vtysh_run", fake_run)
    clock = [T0]

    def advance(seconds):
        clock[0] += seconds
        if clock[0] >= T0 + 4:
            raise StopIteration

    monkeypatch.setattr(liveness.time, "monotonic", lambda: clock[0])
    sleeps: list[float] = []
    monkeypatch.setattr(liveness.time, "sleep", lambda s: sleeps.append(s) or advance(s))

    def no_vtysh():
        raise OSError("no vtysh")

    monkeypatch.setattr(liveness, "check", no_vtysh)
    with pytest.raises(StopIteration):
        liveness.run_forever(Liveness(started=T0))
    # t=0: all Down -> no marker; t=2: all Up -> marker. From then on the
    # loop sleeps straight to the next comparison (t=15) and never polls
    # watchfrr again.
    assert commands == ["show watchfrr", "show watchfrr"]
    assert not_started.is_file()
    assert sleeps == [liveness.STARTUP_CHECK_INTERVAL, liveness.CHECK_INTERVAL - 2]


def test_checker_keeps_the_marker_absent_while_a_daemon_is_down(monkeypatch, not_started, caplog):
    """A daemon that never comes up: every check sees it Down, the marker is
    never written, and the verdict says which daemon is missing."""
    monkeypatch.setattr(
        liveness,
        "vtysh_run",
        lambda *_a, **_k: subprocess.CompletedProcess(["vtysh"], 0, stdout=WATCHFRR_STARTING),
    )
    clock = [T0]
    monkeypatch.setattr(liveness.time, "monotonic", lambda: clock[0])

    def advance(seconds):
        clock[0] += seconds
        if clock[0] >= T0 + 3 * liveness.STARTUP_CHECK_INTERVAL:
            raise StopIteration

    monkeypatch.setattr(liveness.time, "sleep", advance)
    monkeypatch.setattr(liveness, "check", lambda: frozenset())
    with caplog.at_level("INFO"), pytest.raises(StopIteration):
        liveness.run_forever(Liveness(started=T0))
    assert not not_started.exists()
    assert "'staticd': 'Down'" in caplog.text


def test_show_watchfrr_failure_is_retried_not_fatal(monkeypatch, not_started, caplog):
    """A failing or hanging ``show watchfrr`` (vtysh blocks on a stopped
    daemon) is one check without an answer: logged, marker absent, thread
    alive. A non-zero exit is a failure even when its stdout happens to look
    complete: vtysh prints partial output before it fails."""
    outcomes = iter(
        [
            subprocess.TimeoutExpired("vtysh", 10),
            subprocess.CompletedProcess(["vtysh"], 1, stdout=WATCHFRR_ALL_UP, stderr="% error"),
            OSError("vtysh: exec failed"),
        ]
    )

    def fake_run(*_args, **_kwargs):
        out = next(outcomes)
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(liveness, "vtysh_run", fake_run)
    clock = [T0]

    def advance(seconds):
        clock[0] += seconds
        if clock[0] >= T0 + 3 * liveness.STARTUP_CHECK_INTERVAL:
            raise StopIteration

    monkeypatch.setattr(liveness.time, "sleep", advance)
    monkeypatch.setattr(liveness, "check", lambda: frozenset())
    with caplog.at_level("WARNING"), pytest.raises(StopIteration):
        liveness.run_forever(Liveness(started=T0))
    assert not not_started.exists()
    assert caplog.text.count("show watchfrr failed") == 3
    assert "returncode=1" in caplog.text
    assert "iteration failed" not in caplog.text


def test_marker_write_failure_does_not_kill_the_checker(monkeypatch, unwritable_marker, caplog):
    """An unwritable marker (here: its parent is a file, which fails for any
    user, root included): the error is logged and the loop goes on; the hook
    then stays in its startup branch and the startup rule fails liveness."""
    monkeypatch.setattr(
        liveness,
        "vtysh_run",
        lambda *_a, **_k: subprocess.CompletedProcess(["vtysh"], 0, stdout=WATCHFRR_ALL_UP),
    )
    clock = [T0]

    def advance(seconds):
        clock[0] += seconds
        if clock[0] >= T0 + 2 * liveness.STARTUP_CHECK_INTERVAL:
            raise StopIteration

    monkeypatch.setattr(liveness.time, "sleep", advance)
    monkeypatch.setattr(liveness, "check", lambda: frozenset())
    with caplog.at_level("ERROR"), pytest.raises(StopIteration):
        liveness.run_forever(Liveness(started=T0))
    # Both checks saw all Up and retried the write; neither killed the loop.
    assert caplog.text.count("cannot write") == 2
    assert "iteration failed" not in caplog.text


def _startup_loop(monkeypatch, not_started, watchfrr: str, missing: list, until: float):
    """Drive ``run_forever`` on a fake clock while startup never completes:
    ``watchfrr`` is the perpetual ``show watchfrr`` answer and ``missing``
    the successive route-comparison results. Returns the state it fed, the
    times at which the comparison ran and the sleeps the loop took."""
    comparisons: list[float] = []
    clock = [T0]
    answers = iter(missing)

    def fake_check():
        comparisons.append(clock[0])
        return frozenset(next(answers, missing[-1]))

    def advance(seconds):
        clock[0] += seconds
        if clock[0] >= until:
            raise StopIteration

    monkeypatch.setattr(liveness, "check", fake_check)
    monkeypatch.setattr(
        liveness,
        "vtysh_run",
        lambda *_a, **_k: subprocess.CompletedProcess(["vtysh"], 0, stdout=watchfrr),
    )
    monkeypatch.setattr(liveness.time, "monotonic", lambda: clock[0])
    sleeps: list[float] = []
    monkeypatch.setattr(liveness.time, "sleep", lambda s: sleeps.append(s) or advance(s))
    state = Liveness(started=T0)
    with pytest.raises(StopIteration):
        liveness.run_forever(state)
    return state, comparisons, sleeps


def test_route_comparison_keeps_its_15s_cadence_during_startup(monkeypatch, not_started):
    """During startup the loop polls ``show watchfrr`` every 2 s, but the
    ospfd/zebra comparison keeps its 15 s cadence from the checker's start:
    it is two vtysh calls against a control plane that is still coming up,
    and the "same set in 3 checks" rule must keep meaning at least 30 s.

    Code: garuda_frr.run_forever
    Assertion: in 32 s of startup no sleep is longer than the 2 s poll, and
    the comparison ran exactly CHECK_INTERVAL after the previous one (0, 15,
    30), never more often."""
    _state, comparisons, sleeps = _startup_loop(
        monkeypatch, not_started, WATCHFRR_STARTING, [[]], T0 + 32
    )
    assert all(0 < s <= liveness.STARTUP_CHECK_INTERVAL for s in sleeps)
    assert comparisons == [T0 + i * liveness.CHECK_INTERVAL for i in range(3)]


def test_a_stall_never_replays_missed_comparisons(monkeypatch, not_started):
    """After the loop was stalled (a starved node), it runs one comparison,
    not a burst of the missed ones: three in a row must still span >= 30 s,
    or a transient disagreement would fail /livez within seconds.

    Code: garuda_frr.run_forever
    Assertion: with the loop frozen from t=0 to t=45, the comparisons run at
    0, 45, 60 and 75: none in between, each >= CHECK_INTERVAL after the last."""
    comparisons: list[float] = []
    clock = [T0]

    def fake_check():
        comparisons.append(clock[0])
        return frozenset()

    def sleep(seconds):
        # The first sleep is the stall: the loop wakes 45 s later.
        clock[0] = T0 + 45 if clock[0] == T0 else clock[0] + seconds
        if clock[0] >= T0 + 76:
            raise StopIteration

    monkeypatch.setattr(liveness, "check", fake_check)
    monkeypatch.setattr(
        liveness,
        "vtysh_run",
        lambda *_a, **_k: subprocess.CompletedProcess(["vtysh"], 0, stdout=WATCHFRR_STARTING),
    )
    monkeypatch.setattr(liveness.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(liveness.time, "sleep", sleep)
    with pytest.raises(StopIteration):
        liveness.run_forever(Liveness(started=T0))
    assert comparisons == [T0, T0 + 45, T0 + 60, T0 + 75]


def test_marker_written_after_the_last_publication_counts_at_request_time(
    not_started: Path,
):
    """The checker published an incomplete snapshot at t=285 and then wrote
    the marker at t=299 without publishing again: a request at t=300 must
    not report a failed startup.

    Code: garuda_frr.Liveness.verdict
    Assertion: failed startup at t=300 while the marker file is absent; ok
    once it exists, with the same snapshot."""
    state = Liveness(started=T0)
    state.observe_success(frozenset(), T0 + 285)
    snap = state.snapshot
    assert not snap.startup_complete
    assert Liveness.verdict(snap, T0 + liveness.STARTUP_SECONDS)[0] is False
    not_started.touch()
    assert Liveness.verdict(snap, T0 + liveness.STARTUP_SECONDS) == (True, snap.reason)


def test_transient_disagreement_during_startup_cannot_fail_in_under_30s(monkeypatch, not_started):
    """A disagreement seen by every comparison of a starting control plane
    must not add up to "3 checks in a row" in 4 s: the comparison runs on
    its 15 s cadence, so the third identical set is seen no earlier than
    30 s after the first, and until then liveness is ok.

    Regression: the first version ran the comparison on every 2 s poll, so a
    startup-time disagreement failed /livez at the 6th second.
    Code: garuda_frr.run_forever, garuda_frr.Liveness._reason
    Assertion: ok one moment before the third comparison, fails at it."""
    # Stop the loop right after the second comparison was published.
    state, comparisons, _ = _startup_loop(
        monkeypatch,
        not_started,
        WATCHFRR_STARTING,
        [["10.201.1.1/32"]],
        T0 + liveness.CHECK_INTERVAL + liveness.STARTUP_CHECK_INTERVAL,
    )
    assert len(comparisons) == 2
    assert state.missing_streak == 2
    assert state.live(comparisons[-1]) == (True, "ok")
    # Let it run on: the third comparison, no earlier than 30 s after the
    # first, is the one that fails.
    state, comparisons, _ = _startup_loop(
        monkeypatch,
        not_started,
        WATCHFRR_STARTING,
        [["10.201.1.1/32"]],
        T0 + 16 * liveness.STARTUP_CHECK_INTERVAL,
    )
    assert len(comparisons) == 3
    first, third = comparisons[0], comparisons[2]
    assert third - first >= 2 * liveness.CHECK_INTERVAL
    assert state.missing_streak == 3
    assert "ospfd routes missing" in state.live(third)[1]

# ---------------------------------------------------------------------------
# Startup rule: no marker within 5 minutes of checker start fails /livez
# ---------------------------------------------------------------------------


def test_startup_not_complete_fails_livez_at_five_minutes(not_started):
    """A daemon that never came up is not live after 5 minutes, counted from
    the checker's start: the kubelet restarts the container. One second
    before the boundary it is not a liveness failure (startup is readiness's
    job)."""
    state = Liveness(started=T0)
    state.observe_success(frozenset(), T0 + 299)
    assert state.live(T0 + 299) == (True, "ok")
    state.observe_success(frozenset(), T0 + 300)
    ok, reason = state.live(T0 + 300)
    assert ok is False
    assert "startup did not complete" in reason


def test_startup_rule_never_fires_with_the_marker(all_up_marker):
    """Once the marker exists the startup rule is gone, however long the
    checker has been running; the hang clock still applies."""
    state = Liveness(started=T0)
    state.observe_success(frozenset(), T0)
    state.observe_success(frozenset(), T0 + liveness.STARTUP_SECONDS + 3600)
    assert state.live(T0 + liveness.STARTUP_SECONDS + 3600) == (True, "ok")
    # Same age without a successful check: the hang rule still fails it.
    state = Liveness(started=T0)
    state.observe_unknown(T0 + liveness.STARTUP_SECONDS + 3600)
    assert "vtysh unanswered" in state.live(T0 + liveness.STARTUP_SECONDS + 3600)[1]


def test_startup_rule_follows_the_marker_not_a_latched_flag(not_started):
    """The rule is re-evaluated from the marker on every publish: startup that
    completes after the deadline is live again on the next check (vtysh is
    answering, so no other rule applies)."""
    state = Liveness(started=T0)
    state.observe_success(frozenset(), T0 + liveness.STARTUP_SECONDS)
    assert state.live(T0 + liveness.STARTUP_SECONDS)[0] is False
    not_started.touch()
    state.observe_success(frozenset(), T0 + liveness.STARTUP_SECONDS + 1)
    assert state.live(T0 + liveness.STARTUP_SECONDS + 1) == (True, "ok")


def test_startup_deadline_holds_when_the_checker_stalls(not_started):
    """Regression: the deadline is applied at request time from the snapshot,
    not only when the checker publishes. A checker whose last green verdict
    was published at t=299 and which then stalled (no publication at all,
    well inside the 5-minute hang window) must still fail at t=300.

    Code: garuda_frr.Liveness.verdict
    Assertion: ok at 299 from the same snapshot, 503 at 300 from the same
    snapshot, with the startup reason and not the stale one."""
    state = Liveness(started=T0)
    state.observe_success(frozenset(), T0 + 299)
    snap = state.snapshot
    assert snap.published_at == T0 + 299
    assert state.live(T0 + 299) == (True, "ok")
    assert Liveness.verdict(snap, T0 + 300) == (
        False,
        "FRR startup did not complete: not every daemon was seen Up by watchfrr",
    )
    assert Liveness.verdict(snap, T0 + 400)[0] is False


def test_startup_deadline_not_applied_once_the_marker_exists(all_up_marker):
    """With the marker the request-time startup rule is off: a green snapshot
    from t=299 stays ok at t=300 (the hang and stale rules still apply)."""
    state = Liveness(started=T0)
    state.observe_success(frozenset(), T0 + 299)
    assert Liveness.verdict(state.snapshot, T0 + liveness.STARTUP_SECONDS) == (True, "ok")
    assert Liveness.verdict(state.snapshot, T0 + 299 + liveness.HANG_SECONDS)[0] is False


def test_livez_503_at_the_deadline_from_a_stalled_checker(probe_state, all_up_marker):
    """Through the HTTP handler: the checker published green at t=299 and
    nothing since; the request at t=300 is a 503 with the startup reason."""
    state, client, clock = probe_state
    all_up_marker.unlink()
    state.observe_success(frozenset(), T0 + 299)
    clock[0] = T0 + 299
    assert client.get("/livez").status_code == 200
    clock[0] = T0 + liveness.STARTUP_SECONDS
    resp = client.get("/livez")
    assert resp.status_code == 503
    assert "startup did not complete" in resp.get_json()["reason"]


def test_livez_503_startup_never_completed(probe_state, all_up_marker):
    """Through the HTTP handler: 503 with the reason once the window is over
    and the marker is missing, 200 before."""
    state, client, clock = probe_state
    all_up_marker.unlink()
    feed(state, [frozenset()] * 20)  # T0 .. T0+285: healthy checks, no marker
    clock[0] = T0 + 299
    assert client.get("/livez").status_code == 200
    clock[0] = T0 + liveness.STARTUP_SECONDS
    state.observe_success(frozenset(), clock[0])
    resp = client.get("/livez")
    assert resp.status_code == 503
    assert "startup did not complete" in resp.get_json()["reason"]


def test_other_reasons_outrank_startup(not_started):
    """A disagreement is reported first: it is the stronger evidence and
    must stay actionable whether or not startup completed."""
    state = Liveness(started=T0)
    for i in range(3):
        state.observe_success(frozenset({"10.201.1.1/32"}), T0 + 300 + 15 * i)
    assert "ospfd routes missing" in state.live(T0 + 330)[1]
