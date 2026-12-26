"""Unit tests for garuda_frr.entrypoint, the FRR lifecycle owner.

Covers the contract in image/README.md ("FRR lifecycle"):
  - render-side helpers (backbone address, profile file copies, CLI);
  - startup steps (``start_frr``/``Steps``) run by real bash against a stub
    frrcommon.sh: order, run dir cleanup, daemon_prep omissions, multi-instance,
    missing frr.conf, failing boots, TERM abandoning the running step within
    one poll (never waiting for it), the checks after each step;
  - the startup budget timer, in a child process (``_budget_child.py``; it
    exits with ``os._exit``): a step blocked in a FIFO read or a subprocess
    ends by the deadline, also when stderr or the termination message
    writer fails; a startup that ends just before it survives;
  - ``outcome`` precedence and the termination message;
  - ``main`` end to end with fake children and real signal delivery: every
    startup failure (any exception included) takes the outcome path, no
    watchfrr spawn after a stop or expiry, readiness dropped by the signal
    handlers, and the real probe server answering on 9179;
  - with fake detached daemons: no end signals, kills or waits on a daemon,
    the step or a child; the runtime's job (README "Shutdown").
Not covered here: the real FRR scripts and daemons, and the runtime killing
what is left (container checks in the MR).
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import garuda_frr.entrypoint as ep
import garuda_frr.liveness as liveness
import garuda_frr.probes as probes
import pytest
import waitress
from click.testing import CliRunner
from garuda_frr.entrypoint import (
    StartupFailedError,
    Steps,
    StopRequestedError,
    get_backbone_ip,
    main,
)

_VALID_IP_JSON = json.dumps([{"addr_info": [{"local": "172.30.0.5", "prefixlen": 24}]}])


def _ip_steps(rc: int, out: str) -> Any:
    """A step runner whose only step (``ip -j addr show``) returns ``rc``/``out``."""
    return SimpleNamespace(run=lambda _name, _argv, capture=False: (rc, out))


def test_get_backbone_ip_parses_valid_json():
    """get_backbone_ip returns the IPv4 address from ip -j addr show output."""
    assert get_backbone_ip(_ip_steps(0, _VALID_IP_JSON), "backbone") == "172.30.0.5"


@pytest.mark.parametrize(
    ("rc", "out"), [(1, ""), (0, "not json"), (0, "[]"), (0, '[{"addr_info": []}]')]
)
def test_get_backbone_ip_without_an_address_fails_startup(rc, out):
    """No backbone address (ip fails, bad JSON, no address): startup fails
    through the outcome path instead of a bare sys.exit without a message."""
    with pytest.raises(StartupFailedError, match="cannot resolve the backbone address"):
        get_backbone_ip(_ip_steps(rc, out), "backbone")


# ---------------------------------------------------------------------------
# 4. copy_vtysh_conf_if_present — no-op when source absent
# ---------------------------------------------------------------------------


def _redirect(monkeypatch: pytest.MonkeyPatch, paths: dict[str, Path]) -> None:
    """Make ``ep.Path`` map the absolute paths in ``paths`` into tmp_path."""
    real = ep.Path
    monkeypatch.setattr(ep, "Path", lambda p: paths.get(str(p)) or real(p))


def test_copy_vtysh_conf_if_present_noop_when_absent(tmp_path, monkeypatch):
    """Without a profile vtysh.conf the base image's /etc/frr/vtysh.conf stays
    byte-identical."""
    dst = tmp_path / "frr" / "vtysh.conf"
    dst.parent.mkdir()
    dst.write_bytes(b"base image vtysh.conf\n")
    _redirect(
        monkeypatch,
        {
            "/etc/garuda/profile/vtysh.conf": tmp_path / "profile" / "vtysh.conf",
            "/etc/frr/vtysh.conf": dst,
        },
    )

    ep.copy_vtysh_conf_if_present()

    assert dst.read_bytes() == b"base image vtysh.conf\n"


# ---------------------------------------------------------------------------
# 5. copy_vtysh_conf_if_present — copies when source present
# ---------------------------------------------------------------------------


def test_copy_vtysh_conf_if_present_copies_when_present(tmp_path, monkeypatch):
    """copy_vtysh_conf_if_present copies vtysh.conf to /etc/frr/vtysh.conf."""
    src = tmp_path / "vtysh.conf"
    src.write_bytes(b"hostname frr\n")
    dst = tmp_path / "frr_vtysh.conf"
    _redirect(
        monkeypatch,
        {"/etc/garuda/profile/vtysh.conf": src, "/etc/frr/vtysh.conf": dst},
    )

    ep.copy_vtysh_conf_if_present()

    assert dst.read_bytes() == b"hostname frr\n"


def test_cli_help():
    """garuda-frr-entrypoint --help returns 0 and shows expected help text."""
    runner = CliRunner()
    result = runner.invoke(main, ["--help"])
    assert result.exit_code == 0
    assert "garuda-frr-entrypoint" in result.output
    assert "--skip-render" in result.output
    assert "--validate-only" in result.output


# ---------------------------------------------------------------------------
# 11. copy_daemons_if_present — copies profile daemons to /etc/frr/daemons
# ---------------------------------------------------------------------------


def test_copy_daemons_if_present_copies_when_present(tmp_path, monkeypatch):
    """copy_daemons_if_present copies profile daemons to /etc/frr/daemons."""
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    (profile_dir / "daemons").write_text("ospfd=yes\nzebra=yes\n")
    dst = tmp_path / "frr" / "daemons"
    dst.parent.mkdir()
    monkeypatch.setenv("PROFILE_MOUNT", str(profile_dir))
    _redirect(monkeypatch, {"/etc/frr/daemons": dst})

    ep.copy_daemons_if_present()

    assert dst.read_text() == "ospfd=yes\nzebra=yes\n"


# ---------------------------------------------------------------------------
# 12. copy_daemons_if_present — no-op when profile daemons file absent
# ---------------------------------------------------------------------------


def test_copy_daemons_if_present_noop_when_absent(tmp_path, monkeypatch):
    """Without a profile daemons file the base image's /etc/frr/daemons stays
    byte-identical."""
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    dst = tmp_path / "frr" / "daemons"
    dst.parent.mkdir()
    dst.write_bytes(b"ospfd=no\n")
    monkeypatch.setenv("PROFILE_MOUNT", str(profile_dir))
    _redirect(monkeypatch, {"/etc/frr/daemons": dst})

    ep.copy_daemons_if_present()

    assert dst.read_bytes() == b"ospfd=no\n"


# ---------------------------------------------------------------------------
# Startup steps (start_frr, Steps) against a stub frrcommon.sh, real bash
# ---------------------------------------------------------------------------

# The stub keeps upstream's shape where it matters: daemon_list declares the
# locals `enabled` and `disabled` and assigns the caller's variable names, so a
# caller using those same names gets nothing back (frrcommon.sh.in L93-L133).
_STUB_FRRCOMMON = r"""
DAEMONS="mgmtd zebra ospfd staticd"
daemon_list() {
	local enabled disabled evar dvar
	evar="$1"
	dvar="$2"
	enabled="$STUB_ENABLED"
	disabled="$STUB_DISABLED"
	[ -n "$evar" ] && eval $evar="\"$enabled\""
	[ -n "$dvar" ] && eval $dvar="\"$disabled\""
}
daemon_start() {
	echo "daemon_start $*" >>"$STUB_LOG"
	if [ -n "$STUB_START_SLEEP" ] || [ "$2" = "${STUB_START_HANG:-none}" ]; then
		sleep "${STUB_START_SLEEP:-30}" &
		echo $! >"$STUB_DIR/sleep.pid"
		: >"$STUB_DIR/step-running"
		wait
	fi
	if [ -n "$STUB_FAKE_DAEMON" ]; then
		"$STUB_PYTHON" "$STUB_FAKE_DAEMON" "$2" "$STUB_RUN/$2.pid" \
			</dev/null >/dev/null 2>&1 &
		while [ ! -s "$STUB_RUN/$2.pid" ]; do sleep 0.01; done
		echo "$2 $(cat "$STUB_RUN/$2.pid")" >>"$STUB_DIR/daemon-pids"
	fi
	return "${STUB_START_RC:-0}"
}
vtysh_b() {
	echo "vtysh_b $*" >>"$STUB_LOG"
	[ "$1" = "$STUB_VTYSH_FAIL" ] && return 1
	return 0
}
"""


@pytest.fixture
def frr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """Stub FRR tree: frrcommon.sh, run dir, frr.conf, and the stub's call log.

    Kills the stuck step's sleep at teardown: the entrypoint leaves it running."""
    stub = tmp_path / "frrcommon.sh"
    stub.write_text(_STUB_FRRCOMMON)
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    conf = tmp_path / "frr.conf"
    conf.write_text("router ospf\n")
    log = tmp_path / "calls"
    monkeypatch.setattr(
        ep, "_FRRCOMMON", ep._FRRCOMMON.replace("/usr/lib/frr/frrcommon.sh", str(stub))
    )
    monkeypatch.setattr(ep, "_RUN_DIR", run_dir)
    monkeypatch.setattr(ep, "_DAEMON_LOST", run_dir / "garuda-daemon-lost")
    monkeypatch.setattr(ep, "_FRR_CONF", conf)
    for var in (
        "STUB_START_SLEEP",
        "STUB_START_HANG",
        "STUB_START_RC",
        "STUB_VTYSH_FAIL",
        "STUB_FAKE_DAEMON",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("STUB_RUN", str(run_dir))
    monkeypatch.setenv("STUB_PYTHON", sys.executable)
    monkeypatch.setenv("STUB_LOG", str(log))
    monkeypatch.setenv("STUB_DIR", str(tmp_path))
    monkeypatch.setenv("STUB_ENABLED", "mgmtd zebra ospfd staticd")
    monkeypatch.setenv("STUB_DISABLED", "")
    yield SimpleNamespace(dir=tmp_path, run_dir=run_dir, conf=conf, log=log)
    sleep = tmp_path / "sleep.pid"
    if sleep.exists():
        with contextlib.suppress(ProcessLookupError):
            os.kill(_pid(sleep), signal.SIGKILL)


def calls(frr: SimpleNamespace) -> list[str]:
    return frr.log.read_text().splitlines() if frr.log.exists() else []


def steps(received: list[int] | None = None) -> Steps:
    return Steps([] if received is None else received)


def _alive(pid: int) -> bool:
    """True while ``pid`` runs (a zombie does not count)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def _pid(path: Path) -> int:
    return int(path.read_text())


_SLACK = 0.3
"""Scheduling allowance on top of ``_POLL_SECONDS`` in the timing assertions."""


def test_start_frr_starts_all_daemons_then_boots_each(frr):
    """Every enabled daemon is started with --all before any per-daemon boot;
    the boots follow daemon_list's order and the enabled list is returned."""
    daemons = ep.start_frr(steps())
    assert daemons == ["mgmtd", "zebra", "ospfd", "staticd"]
    assert calls(frr) == [f"daemon_start --all {d}" for d in daemons] + [
        f"vtysh_b {d}" for d in daemons
    ]


def test_start_frr_clears_the_run_dir_first(frr):
    """No pid file, socket or sentinel from a previous container survives."""
    (frr.run_dir / "zebra.pid").write_text("12\n")
    (frr.run_dir / "garuda-daemon-lost").write_text("zebra\n")
    (frr.run_dir / "sub").mkdir()
    ep.start_frr(steps())
    assert list(frr.run_dir.iterdir()) == []


def test_daemon_that_failed_prep_is_named_and_nothing_starts(frr, monkeypatch):
    """daemon_list drops a daemon whose daemon_prep failed from both lists;
    startup fails naming it instead of running without it (rev. 4)."""
    monkeypatch.setenv("STUB_ENABLED", "mgmtd zebra ospfd")
    with pytest.raises(StartupFailedError, match=r"daemon_prep failed for staticd$"):
        ep.start_frr(steps())
    assert calls(frr) == []


def test_disabled_daemons_are_accounted_for(frr, monkeypatch):
    """A daemon in the disabled list is not an omission."""
    monkeypatch.setenv("STUB_ENABLED", "mgmtd zebra staticd")
    monkeypatch.setenv("STUB_DISABLED", "ospfd")
    assert ep.start_frr(steps()) == ["mgmtd", "zebra", "staticd"]


def test_multi_instance_daemons_fail(frr, monkeypatch):
    monkeypatch.setenv("STUB_ENABLED", "mgmtd zebra ospfd-1 ospfd-2 staticd")
    with pytest.raises(StartupFailedError, match="multi-instance"):
        ep.start_frr(steps())
    assert calls(frr) == []


def test_missing_frr_conf_fails_before_any_daemon_starts(frr):
    """vtysh_b skips a missing frr.conf with success; the entrypoint must not."""
    frr.conf.unlink()
    with pytest.raises(StartupFailedError, match=r"frr\.conf is missing"):
        ep.start_frr(steps())
    assert calls(frr) == []


def test_daemon_start_failure_fails_startup(frr, monkeypatch):
    monkeypatch.setenv("STUB_START_RC", "1")
    with pytest.raises(StartupFailedError, match="daemon_start mgmtd exited 1"):
        ep.start_frr(steps())


def test_failed_per_daemon_boot_fails_startup_naming_the_daemon(frr, monkeypatch):
    """A non-zero `vtysh -b -d <d>` (unreachable daemon, config error) ends startup."""
    monkeypatch.setenv("STUB_VTYSH_FAIL", "ospfd")
    with pytest.raises(StartupFailedError, match="vtysh -b -d ospfd exited 1"):
        ep.start_frr(steps())
    assert calls(frr)[-1] == "vtysh_b ospfd"


def test_term_during_a_running_step_stops_startup_promptly(frr, monkeypatch):
    """Regression (!36 note 52174): the old early-TERM test could pass on either
    side of the spawn. Here the TERM provably arrives while a startup step is
    running (the step blocks until killed): startup stops within one poll of
    the TERM without waiting for the step, which is left running."""
    monkeypatch.setenv("STUB_START_SLEEP", "30")
    received: list[int] = []

    def term_once_running() -> None:
        deadline = time.monotonic() + 10
        while not (frr.dir / "step-running").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        termed.append(time.monotonic())
        received.append(signal.SIGTERM)

    termed: list[float] = []
    threading.Thread(target=term_once_running, daemon=True).start()
    with pytest.raises(StopRequestedError):
        ep.start_frr(steps(received))
    assert time.monotonic() - termed[0] <= ep._POLL_SECONDS + _SLACK
    assert _alive(_pid(frr.dir / "sleep.pid"))


def test_term_before_a_step_runs_nothing(frr):
    with pytest.raises(StopRequestedError):
        ep.start_frr(steps([signal.SIGTERM]))
    assert calls(frr) == []


def test_stop_during_a_step_that_completes_is_seen_before_the_next(frr):
    """Stop and deadline are re-checked after every step: a TERM recorded while
    a step ran to completion stops startup before the next step starts."""
    received: list[int] = []
    flag = frr.dir / "step-started"

    def term_once_started() -> None:
        deadline = time.monotonic() + 10
        while not flag.exists() and time.monotonic() < deadline:
            time.sleep(0.005)
        received.append(signal.SIGTERM)

    threading.Thread(target=term_once_started, daemon=True).start()
    runner = steps(received)
    with pytest.raises(StopRequestedError):
        runner.run("first", ["/bin/sh", "-c", f": >{flag}; sleep 0.15"])


# ---------------------------------------------------------------------------
# outcome(): one decision for the exit code and the reason
# ---------------------------------------------------------------------------

TERM, USR1 = signal.SIGTERM, signal.SIGUSR1
_BUDGET = "startup budget of 120s exhausted at x"


@pytest.mark.parametrize(
    ("sentinel", "received", "startup_error", "watchfrr_rc", "message", "code"),
    [
        ("zebra\n", [USR1], None, None, "daemon lost: zebra", 1),
        ("zebra\n", [], None, 0, "daemon lost: zebra", 1),
        ("ospfd\n", [TERM, USR1], None, None, "daemon lost: ospfd", 1),
        ("staticd\n", [TERM], None, None, "daemon lost: staticd", 1),
        ("zebra\n", [], _BUDGET, None, "daemon lost: zebra", 1),
        (None, [USR1], None, None, "daemon lost: unknown daemon (SIGUSR1 without sentinel)", 1),
        (
            None,
            [],
            "vtysh -b -d ospfd exited 1",
            None,
            "startup failed: vtysh -b -d ospfd exited 1",
            1,
        ),
        (None, [TERM], _BUDGET, None, f"startup failed: {_BUDGET}", 1),
        (None, [], _BUDGET, 0, f"startup failed: {_BUDGET}", 1),
        (None, [], None, 0, "watchfrr exited: code 0", 1),
        (None, [], None, -9, "watchfrr exited: code -9", 1),
        (None, [TERM], None, None, "stopped: SIGTERM", 0),
        (None, [signal.SIGINT], None, None, "stopped: SIGINT", 0),
    ],
)
def test_outcome(
    tmp_path, monkeypatch, sentinel, received, startup_error, watchfrr_rc, message, code
):
    """Precedence: lost daemon, startup failure, watchfrr's own exit, orderly stop.
    Only an orderly stop exits 0; watchfrr exiting by itself is 1 whatever its code."""
    path = tmp_path / "garuda-daemon-lost"
    if sentinel is not None:
        path.write_text(sentinel)
    monkeypatch.setattr(ep, "_DAEMON_LOST", path)
    result = ep.outcome(received, startup_error, watchfrr_rc)
    assert (result.message, result.code) == (message, code)


def test_unreadable_sentinel_still_means_daemon_lost(tmp_path, monkeypatch):
    path = tmp_path / "garuda-daemon-lost"
    path.mkdir()
    monkeypatch.setattr(ep, "_DAEMON_LOST", path)
    result = ep.outcome([TERM], None, None)
    assert (result.kind, result.code) == ("daemon lost", 1)


def test_termination_message_is_written_and_unwritable_path_is_logged(
    tmp_path, monkeypatch, capsys
):
    """The kubelet shows the file as lastState.terminated.message; without a
    writable path (plain docker) the entrypoint logs and carries on."""
    path = tmp_path / "termination-log"
    monkeypatch.setattr(ep, "_TERMINATION_LOG", path)
    ep.write_termination_message("daemon lost: zebra")
    assert path.read_text() == "daemon lost: zebra"
    monkeypatch.setattr(ep, "_TERMINATION_LOG", tmp_path / "missing" / "termination-log")
    ep.write_termination_message("stopped: SIGTERM")
    assert "cannot write" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# main(): the lifecycle end to end with fake children
# ---------------------------------------------------------------------------

_SIGNALS = (signal.SIGUSR1, signal.SIGTERM, signal.SIGINT)


class _Child:
    """A fake child: records every signal; ``wait`` must be bounded."""

    def __init__(self, name: str, log: list[str]) -> None:
        self.name = name
        self.pid = 4000 + len(log)
        self.log = log
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.log.append(f"TERM {self.name}")

    def kill(self) -> None:
        self.log.append(f"KILL {self.name}")

    def wait(self, timeout: float | None = None) -> int:
        assert timeout is not None, "every wait must be bounded"
        if self.returncode is None:
            raise subprocess.TimeoutExpired(self.name, timeout)
        return self.returncode


class _Watchfrr(_Child):
    """watchfrr whose ``wait`` runs ``on_wait`` once (the scenario's event)."""

    def __init__(self, log: list[str], on_wait: Any = None) -> None:
        super().__init__("watchfrr", log)
        self.on_wait = on_wait

    def wait(self, timeout: float | None = None) -> int:
        if self.on_wait is not None:
            event, self.on_wait = self.on_wait, None
            event(self)
        return super().wait(timeout)


@pytest.fixture
def lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """main() with every boundary faked except the signal handling and outcome."""
    saved = {s: signal.getsignal(s) for s in _SIGNALS}
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    conf = tmp_path / "frr.conf"
    conf.write_text("interface border\n  ip address 169.254.1.1/32\n!\n")
    ns = SimpleNamespace(
        log=[],
        spawned={},
        events=[],
        sentinel=run_dir / "garuda-daemon-lost",
        termination=tmp_path / "termination-log",
        state=liveness.Liveness(),
        watchfrr=None,
        daemons=["mgmtd", "zebra", "ospfd", "staticd"],
        startup_error=None,
    )
    monkeypatch.setattr(ep, "_RUN_DIR", run_dir)
    monkeypatch.setattr(ep, "_DAEMON_LOST", ns.sentinel)
    monkeypatch.setattr(ep, "_TERMINATION_LOG", ns.termination)
    monkeypatch.setattr(ep, "_FRR_CONF", conf)
    monkeypatch.setattr(ep, "get_backbone_ip", lambda _steps, iface="backbone": "192.0.2.1")
    monkeypatch.setattr(liveness, "state", ns.state)
    monkeypatch.setattr(ep.probes, "start", lambda: ns.events.append("probes"))
    monkeypatch.setattr(ep.garp, "start", lambda config: ns.events.append(("garp", config)))

    def start_frr(_steps: Steps) -> list[str]:
        ns.events.append("start_frr")
        if callable(ns.startup_error):
            ns.startup_error()
        if ns.startup_error is not None:
            raise ns.startup_error
        return ns.daemons

    def spawn(name: str, argv: list[str], env: dict[str, str] | None = None) -> Any:
        ns.events.append(name)
        ns.spawned[name] = (argv, env, ns.state.phase)
        return ns.watchfrr if name == "watchfrr" else _Child(name, ns.log)

    monkeypatch.setattr(ep, "start_frr", start_frr)
    monkeypatch.setattr(ep, "spawn", spawn)

    def run(*args: str) -> int:
        with pytest.raises(SystemExit) as exc:
            main(list(args or ["--skip-render"]))
        return int(exc.value.code or 0)

    ns.run = run
    yield ns
    for signum, handler in saved.items():
        signal.signal(signum, handler)


def _lose(daemon: str, sentinel: Path) -> Any:
    """The hook's action: write the sentinel, then SIGUSR1 to the entrypoint."""

    def event(_proc: _Child) -> None:
        sentinel.write_text(f"{daemon}\n")
        os.kill(os.getpid(), signal.SIGUSR1)

    return event


def test_daemon_loss_after_startup_exits_1_with_the_termination_message(lifecycle):
    """The incident path: the hook reports zebra lost; the exit is 1, the kubelet
    gets "daemon lost: zebra", and no child is signalled (the runtime kills them)."""
    lifecycle.watchfrr = _Watchfrr(lifecycle.log, _lose("zebra", lifecycle.sentinel))
    assert lifecycle.run() == 1
    assert lifecycle.termination.read_text() == "daemon lost: zebra"
    assert lifecycle.log == []
    assert lifecycle.state.phase == "ending"


def test_startup_order_probes_first_spawn_ends_startup(lifecycle):
    """Probe server first; startup ends at the watchfrr spawn, which gets the
    hook with the sentinel and the entrypoint's own pid (never 1), and its
    daemons are the ones the probes check; the alias announcement starts after it."""
    lifecycle.watchfrr = _Watchfrr(lifecycle.log, _lose("zebra", lifecycle.sentinel))
    lifecycle.run()
    conf = ep._FRR_CONF.read_text()
    assert lifecycle.events == [
        "probes",
        "vty_bridge",
        "start_frr",
        "watchfrr",
        ("garp", conf),
    ]
    assert lifecycle.state.daemons == tuple(lifecycle.daemons)
    argv, env, phase = lifecycle.spawned["watchfrr"]
    assert phase == "starting"
    assert argv == [
        "/usr/lib/frr/watchfrr",
        "--min-restart-interval",
        "5",
        "-r",
        f"/usr/local/bin/garuda-watchfrr-restart %s {lifecycle.sentinel}",
        *lifecycle.daemons,
    ]
    assert env["GARUDA_FRR_ENTRYPOINT_PID"] == str(os.getpid())


def test_watchfrr_exiting_by_itself_exits_1(lifecycle):
    """watchfrr gone means nothing supervises FRR: exit 1 even if its code is 0."""

    def exit_0(proc: _Child) -> None:
        proc.returncode = 0

    lifecycle.watchfrr = _Watchfrr(lifecycle.log, exit_0)
    assert lifecycle.run() == 1
    assert lifecycle.termination.read_text() == "watchfrr exited: code 0"


def test_term_after_startup_is_an_orderly_stop(lifecycle):
    lifecycle.watchfrr = _Watchfrr(lifecycle.log, lambda _p: os.kill(os.getpid(), signal.SIGTERM))
    assert lifecycle.run() == 0
    assert lifecycle.termination.read_text() == "stopped: SIGTERM"
    assert lifecycle.log == []


def test_startup_failure_exits_1_and_never_spawns_watchfrr(lifecycle):
    lifecycle.startup_error = StartupFailedError("vtysh -b -d ospfd exited 1")
    assert lifecycle.run() == 1
    assert "watchfrr" not in lifecycle.spawned
    assert lifecycle.log == []
    assert lifecycle.termination.read_text() == "startup failed: vtysh -b -d ospfd exited 1"
    assert lifecycle.state.phase == "ending"


def test_term_during_startup_exits_0(lifecycle):
    """A TERM recorded during startup stops it (the step runner raises) and is
    an orderly stop: exit 0, watchfrr never spawned."""

    def term_then_stop() -> None:
        os.kill(os.getpid(), signal.SIGTERM)
        raise StopRequestedError

    lifecycle.startup_error = term_then_stop
    assert lifecycle.run() == 0
    assert "watchfrr" not in lifecycle.spawned
    assert lifecycle.termination.read_text() == "stopped: SIGTERM"


def test_cli_serves_the_probe_app_on_9179(tmp_path, monkeypatch):
    """Regression (!36 note 52175): only constants and route maps were tested,
    so the probe server could serve the wrong app or not start at all. The
    real CLI's probe server binds 0.0.0.0:9179 and answers during startup:
    /readyz 503 and /livez 200. The server is closed afterwards, so no
    listener on 9179 outlives the test."""
    saved = {s: signal.getsignal(s) for s in _SIGNALS}
    servers: list[Any] = []

    def serve(app: Any, **kw: Any) -> None:
        def create(app: Any, **kw: Any) -> Any:
            servers.append(waitress.create_server(app, **kw))
            return servers[-1]

        waitress.serve(app, _server=create, _quiet=True, **kw)

    monkeypatch.setattr(probes, "serve", serve)
    monkeypatch.setattr(liveness, "state", liveness.Liveness())
    monkeypatch.setattr(ep, "get_backbone_ip", lambda _steps, iface="backbone": "192.0.2.1")
    monkeypatch.setattr(ep, "_TERMINATION_LOG", tmp_path / "termination-log")
    monkeypatch.setattr(ep, "_DAEMON_LOST", tmp_path / "garuda-daemon-lost")
    monkeypatch.setattr(ep, "spawn", lambda name, argv, env=None: _Child(name, []))
    answers: dict[str, int] = {}

    def start_frr(_steps: Steps) -> list[str]:
        deadline = time.monotonic() + 10
        for path in ("/readyz", "/livez"):
            while path not in answers:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:9179{path}", timeout=2) as resp:
                        answers[path] = resp.status
                except urllib.error.HTTPError as exc:
                    answers[path] = exc.code
                except OSError:
                    assert time.monotonic() < deadline, "nothing listens on 9179"
                    time.sleep(0.05)
        raise StartupFailedError("probe check done")

    monkeypatch.setattr(ep, "start_frr", start_frr)
    try:
        with pytest.raises(SystemExit):
            main(["--skip-render"])
    finally:
        for signum, handler in saved.items():
            signal.signal(signum, handler)
        for server in servers:
            server.close()
            server.task_dispatcher.shutdown()
        for thread in threading.enumerate():
            if thread.name == "probe-server":
                thread.join(timeout=5)
    assert answers == {"/readyz": 503, "/livez": 200}
    assert [(srv.effective_host, srv.effective_port) for srv in servers] == [("0.0.0.0", "9179")]
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", 9179), timeout=2).close()
    assert not [t for t in threading.enumerate() if t.name == "probe-server"]


# ---------------------------------------------------------------------------
# main(): every startup failure takes the outcome path; never spawn late
# ---------------------------------------------------------------------------


def test_address_failure_before_the_steps_gets_a_termination_message(lifecycle, monkeypatch):
    """Regression (!38 review): address discovery, rendering and validation
    exited with their own sys.exit(1) and wrote no termination message."""

    def no_address(_steps: Steps, iface: str = "backbone") -> str:
        msg = f"cannot resolve the {iface} address: ip exited 1"
        raise StartupFailedError(msg)

    monkeypatch.setattr(ep, "get_backbone_ip", no_address)
    assert lifecycle.run() == 1
    assert lifecycle.termination.read_text() == (
        "startup failed: cannot resolve the backbone address: ip exited 1"
    )
    assert lifecycle.spawned == {}


def test_render_failure_gets_a_termination_message(lifecycle, monkeypatch):
    def bad_render() -> str:
        msg = "invalid router-id (must be IPv4 dotted-quad): 'x'"
        raise ep.render.RenderError(msg)

    monkeypatch.setattr(ep.render, "render_all_from_env", bad_render)
    assert lifecycle.run("--validate-only") == 1
    assert lifecycle.termination.read_text().startswith("startup failed: render failed: invalid")


def test_no_watchfrr_spawn_after_a_stop_seen_at_the_end_of_startup(lifecycle, monkeypatch):
    """A TERM recorded while the last step completed: watchfrr is never spawned."""

    def term_quietly(_steps: Steps) -> list[str]:
        os.kill(os.getpid(), signal.SIGTERM)
        return lifecycle.daemons

    monkeypatch.setattr(ep, "start_frr", term_quietly)
    assert lifecycle.run() == 0
    assert "watchfrr" not in lifecycle.spawned
    assert lifecycle.termination.read_text() == "stopped: SIGTERM"


# ---------------------------------------------------------------------------
# A late TERM cannot mask watchfrr's exit; handlers drop readiness at once
# ---------------------------------------------------------------------------


def test_term_after_watchfrr_exited_unseen_is_still_watchfrr_exited(lifecycle):
    """Regression (!38 review): watchfrr exits, then a TERM arrives before the
    loop sees the exit. Its status is polled before any shutdown signal, so
    the outcome is "watchfrr exited", not an orderly stop."""
    watchfrr = _Watchfrr(lifecycle.log)

    def exit_then_term(timeout: float | None = None) -> int:
        watchfrr.returncode = 0
        os.kill(os.getpid(), signal.SIGTERM)
        raise subprocess.TimeoutExpired("watchfrr", timeout or 0)

    watchfrr.wait = exit_then_term
    lifecycle.watchfrr = watchfrr
    assert lifecycle.run() == 1
    assert lifecycle.termination.read_text() == "watchfrr exited: code 0"
    assert lifecycle.log == []


@pytest.mark.parametrize("signum", [signal.SIGUSR1, signal.SIGTERM])
def test_signal_handler_drops_readiness_before_the_loop_iterates(lifecycle, signum):
    """Regression (!38 review): /readyz stayed 200 after a known end until the
    supervision loop came round. The handler itself publishes the end."""
    seen: dict[str, bool] = {}

    def signal_while_ready(_proc: _Child) -> None:
        seen["before"] = lifecycle.state.phase
        os.kill(os.getpid(), signum)
        seen["after"] = lifecycle.state.phase

    lifecycle.watchfrr = _Watchfrr(lifecycle.log, signal_while_ready)
    lifecycle.run()
    assert seen == {"before": "running", "after": "ending"}


def test_watchfrr_exit_seen_by_the_loop_drops_readiness(monkeypatch):
    state = liveness.Liveness()
    state.startup_ended(["zebra"])
    monkeypatch.setattr(liveness, "state", state)
    watchfrr = _Child("watchfrr", [])
    watchfrr.returncode = 3
    assert ep.wait_for_end(watchfrr, []) == 3
    assert state.phase == "ending"


def test_any_exception_in_prepare_is_a_startup_failure_with_a_message(lifecycle, monkeypatch):
    """Regression (!38 owner review): only StartupFailedError and OSError took
    the outcome path; an undecodable profile file (UnicodeDecodeError, a
    ValueError) escaped with a traceback and no termination message."""

    def undecodable() -> str:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(ep.render, "render_all_from_env", undecodable)
    assert lifecycle.run("--validate-only") == 1
    assert lifecycle.termination.read_text().startswith("startup failed: UnicodeDecodeError: ")
    assert lifecycle.state.phase == "ending"


# ---------------------------------------------------------------------------
# No end stops a daemon or waits for anything: the runtime kills what is left
# ---------------------------------------------------------------------------

# A detached fake daemon (own session, pid file written last), as daemon_start
# leaves a real one.
_FAKE_DAEMON = """
import os, sys, time
pid_file = sys.argv[2]
os.setsid()
with open(pid_file + ".tmp", "w") as f:
    f.write(str(os.getpid()))
os.rename(pid_file + ".tmp", pid_file)
time.sleep(300)
"""

_REAL_START_FRR = ep.start_frr
_REAL_KILL = os.kill


@pytest.fixture
def daemons(frr, lifecycle, monkeypatch):
    """main() with the real startup steps starting fake detached daemons.

    Records the pid argument of every kill, killpg, waitpid, waitid,
    pidfd_open and pidfd_send_signal call (``touched``) and, when the outcome
    is decided, the time and the started daemons (``at_outcome``)."""
    script = frr.dir / "fake_daemon.py"
    script.write_text(_FAKE_DAEMON)
    monkeypatch.setenv("STUB_FAKE_DAEMON", str(script))
    monkeypatch.setattr(ep, "start_frr", _REAL_START_FRR)
    lifecycle.touched = []

    def started() -> dict[str, int]:
        pids = frr.dir / "daemon-pids"
        lines = pids.read_text().splitlines() if pids.exists() else []
        return {name: int(pid) for name, pid in (line.split() for line in lines)}

    def spy(module: Any, name: str) -> None:
        real = getattr(module, name)

        def record(target: int, *args: Any) -> Any:
            lifecycle.touched.append(target)
            return real(target, *args)

        monkeypatch.setattr(module, name, record)

    for module, name in [
        (os, "kill"),
        (os, "killpg"),
        (os, "waitpid"),
        (os, "pidfd_open"),
        (signal, "pidfd_send_signal"),
    ]:
        spy(module, name)
    real_waitid = os.waitid
    monkeypatch.setattr(
        os,
        "waitid",
        lambda idtype, id_, *a: lifecycle.touched.append(id_) or real_waitid(idtype, id_, *a),
    )
    real_outcome = ep.outcome

    def outcome_spy(*args: Any) -> Any:
        lifecycle.at_outcome = (time.monotonic(), started())
        return real_outcome(*args)

    monkeypatch.setattr(ep, "outcome", outcome_spy)
    yield lifecycle
    for pid in started().values():
        with contextlib.suppress(ProcessLookupError):
            _REAL_KILL(pid, signal.SIGKILL)


def _assert_left_to_the_runtime(daemons: SimpleNamespace, names: list[str]) -> None:
    """The named daemons were started, none was signalled or waited for, all
    still run after the exit, and no child got a signal."""
    _at, started = daemons.at_outcome
    assert sorted(started) == sorted(names)
    assert not set(started.values()) & set(daemons.touched)
    assert all(_alive(pid) for pid in started.values())
    assert daemons.log == []


def _term_once_running(frr: SimpleNamespace, termed: list[float]) -> None:
    deadline = time.monotonic() + 10
    while not (frr.dir / "step-running").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    termed.append(time.monotonic())
    _REAL_KILL(os.getpid(), signal.SIGTERM)


def test_term_during_a_stuck_step_exits_promptly_leaving_everything(daemons, frr, monkeypatch):
    """TERM while ospfd's start hangs: exit 0 within one poll of the TERM; the
    started daemons and the stuck step are neither signalled nor waited for.
    Without CAP_KILL the entrypoint could not stop the daemons anyway."""
    monkeypatch.setenv("STUB_START_HANG", "ospfd")
    termed: list[float] = []
    threading.Thread(target=_term_once_running, args=(frr, termed), daemon=True).start()
    assert daemons.run() == 0
    assert daemons.termination.read_text() == "stopped: SIGTERM"
    assert daemons.at_outcome[0] - termed[0] <= ep._POLL_SECONDS + _SLACK
    _assert_left_to_the_runtime(daemons, ["mgmtd", "zebra"])
    assert _alive(_pid(frr.dir / "sleep.pid"))


@pytest.mark.parametrize(
    ("event", "message"),
    [
        ("loss", "daemon lost: all"),
        ("term", "stopped: SIGTERM"),
    ],
)
def test_an_end_after_startup_never_touches_a_daemon(daemons, event, message):
    """A daemon loss or a TERM after startup: the outcome is decided and the
    entrypoint exits without signalling or waiting for any daemon or child."""

    def act(_proc: _Child) -> None:
        if event == "loss":
            daemons.sentinel.write_text("all\n")
        _REAL_KILL(os.getpid(), signal.SIGUSR1 if event == "loss" else signal.SIGTERM)

    daemons.watchfrr = _Watchfrr(daemons.log, act)
    assert daemons.run() == (1 if event == "loss" else 0)
    assert daemons.termination.read_text() == message
    _assert_left_to_the_runtime(daemons, ["mgmtd", "zebra", "ospfd", "staticd"])


# ---------------------------------------------------------------------------
# The startup budget: one timer, enforced whatever the main thread is doing
# ---------------------------------------------------------------------------

_CHILD = Path(__file__).with_name("_budget_child.py")
_CHILD_BUDGET = 2
_EPSILON = 0.5
"""Allowance after the deadline: the timer fires, writes the message, exits."""


def _run_child(scenario: str, tmp_path: Path) -> tuple[int, float, str]:
    """Run ``_budget_child.py``; its exit code, seconds from its start to the
    exit, and its termination message (empty when none was written)."""
    src = Path(__file__).resolve().parents[2] / "image" / "src"
    env = {**os.environ, "PYTHONPATH": f"{src}{os.pathsep}{os.environ.get('PYTHONPATH', '')}"}
    proc = subprocess.run(
        [sys.executable, str(_CHILD), scenario, str(tmp_path)],
        env=env,
        timeout=4 * _CHILD_BUDGET + 10,
        check=False,
    )
    ended = time.monotonic()
    started = float((tmp_path / "start").read_text())
    log = tmp_path / "termination-log"
    return proc.returncode, ended - started, log.read_text() if log.exists() else ""


@pytest.mark.parametrize(
    ("scenario", "step"),
    [("fifo", "rendering"), ("subprocess", "ip addr show backbone")],
    ids=["fifo-read", "subprocess"],
)
def test_startup_blocked_anywhere_exits_1_by_the_deadline(tmp_path, scenario, step):
    """Regression (!38 note 52340): the deadline was checked by the main thread
    doing the work, so blocking I/O outside a step (here a FIFO read while
    rendering) never reached a check and /livez stayed 200 past 120 s.

    Code: image/src/garuda_frr/entrypoint.py::expire_startup, ::main
    Assertion: exit 1 between the deadline and the deadline plus ``_EPSILON``,
    with "startup failed: startup budget of <n>s exhausted at <step>".
    """
    try:
        rc, elapsed, message = _run_child(scenario, tmp_path)
    finally:
        pid_file = tmp_path / "ip.pid"
        if pid_file.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(_pid(pid_file), signal.SIGKILL)
    assert rc == 1
    assert message == f"startup failed: startup budget of {_CHILD_BUDGET}s exhausted at {step}"
    assert _CHILD_BUDGET <= elapsed <= _CHILD_BUDGET + _EPSILON


@pytest.mark.parametrize(
    ("scenario", "message"),
    [
        (
            "broken-stderr",
            f"startup failed: startup budget of {_CHILD_BUDGET}s exhausted at the probe server",
        ),
        ("failing-message", ""),
    ],
    ids=["broken-stderr", "failing-message"],
)
def test_expired_budget_exits_1_by_the_deadline_when_reporting_fails(tmp_path, scenario, message):
    """Regression (!38 note 52404): the timer wrote its diagnostics before
    ``os._exit``; a ``BrokenPipeError`` on stderr unwound it without exiting,
    and the main thread then blocked for good on the lock the timer held.

    Code: image/src/garuda_frr/entrypoint.py::expire_startup
    Assertion: exit 1 between the deadline and the deadline plus ``_EPSILON``
    whatever the reports raise; a broken stderr does not cost the
    termination message.
    """
    rc, elapsed, written = _run_child(scenario, tmp_path)
    assert rc == 1
    assert written == message
    assert _CHILD_BUDGET <= elapsed <= _CHILD_BUDGET + _EPSILON


def test_startup_ending_just_before_the_deadline_is_not_ended_by_it(tmp_path):
    """Startup that ends 0.5 s before the deadline keeps running past it: the
    timer, firing afterwards, must lose to the startup end. The child stops
    itself with SIGTERM at twice the budget, an orderly stop."""
    rc, elapsed, message = _run_child("in-time", tmp_path)
    assert (rc, message) == (0, "stopped: SIGTERM")
    assert elapsed >= 2 * _CHILD_BUDGET


class _TimerExitError(BaseException):
    """Stands in for the winning timer's ``os._exit(1)``, which would end pytest."""


class _HungError(BaseException):
    """The main thread blocked; a BaseException so ``main``'s handlers pass it."""


@pytest.mark.parametrize("startup_failed", [False, True], ids=["startup-end", "main-thread-end"])
def test_main_thread_leaves_the_outcome_to_the_budget_that_won(
    lifecycle, monkeypatch, startup_failed
):
    """Once the timer won, the main thread must neither end startup (Ready,
    the alias announcement) nor write its own outcome: it waits for the
    timer's exit.

    Code: image/src/garuda_frr/entrypoint.py::main, ::_await_budget_exit
    Method: the budget expires while ``start_frr`` runs, which then returns
    (the startup end follows) or fails (the main thread's own end follows);
    the wait for the timer raises instead of exiting the test runner, and an
    alarm turns a blocked main thread into a failure.
    """

    def start_frr_past_the_deadline(_steps: Steps) -> list[str]:
        assert lifecycle.state.expire()
        if startup_failed:
            msg = "vtysh -b -d ospfd exited 1"
            raise StartupFailedError(msg)
        return lifecycle.daemons

    def timer_exits(_budget: threading.Timer) -> None:
        raise _TimerExitError

    monkeypatch.setattr(ep, "start_frr", start_frr_past_the_deadline)
    monkeypatch.setattr(ep, "_await_budget_exit", timer_exits)

    def hung(_signum: int, _frame: object) -> None:
        raise _HungError

    previous = signal.signal(signal.SIGALRM, hung)
    signal.alarm(10)  # a blocked main thread fails the test instead of hanging the suite
    try:
        with pytest.raises(_TimerExitError):
            main(["--skip-render"])
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert not lifecycle.termination.exists()
    assert (lifecycle.state.phase, lifecycle.state.daemons) == ("ending", ())
    assert not any(isinstance(event, tuple) for event in lifecycle.events), "no garp after expiry"
