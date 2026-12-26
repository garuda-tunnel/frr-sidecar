"""garuda-frr-entrypoint: render the FRR configuration, start FRR, supervise it.

The entrypoint owns the whole FRR lifecycle: the probe server, startup within
its budget, the watchfrr spawn, supervision and one outcome (exit code and
termination message). It never stops the FRR daemons or waits for any
process on the way out: it exits, and the container runtime kills what is
left. The contract is documented once, in ``image/README.md`` ("FRR
lifecycle"); this module implements it:

- ``main`` runs the steps in contract order;
- ``prepare``, ``start_frr`` and ``Steps`` are startup (each external step in
  its own process group, interrupted by a stop signal);
- ``expire_startup`` is the startup budget, a timer started with the
  entrypoint: the only owner of the deadline;
- ``wait_for_end`` is supervision after the watchfrr spawn;
- ``outcome`` turns the final state into the exit code and the message.

Signal handlers record the signal and drop readiness; the main thread acts.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import NoReturn

import click

from garuda_frr import garp, liveness, probes, render

_RUN_DIR = Path("/var/run/frr")
_DAEMON_LOST = _RUN_DIR / "garuda-daemon-lost"
_TERMINATION_LOG = Path("/dev/termination-log")
_FRR_CONF = Path("/etc/frr/frr.conf")
_WATCHFRR = "/usr/lib/frr/watchfrr"
_HOOK = "/usr/local/bin/garuda-watchfrr-restart"

# Upstream's daemon helpers, with the log functions frrcommon.sh expects from
# its caller (as docker-start provides them). The step's own command follows.
_FRRCOMMON = (
    ". /usr/lib/frr/frrcommon.sh || exit 1\n"
    'log_success_msg() { echo "$@"; }\n'
    'log_warning_msg() { echo "$@" >&2; }\n'
    'log_failure_msg() { echo "$@" >&2; }\n'
)
# daemon_list declares its own locals `enabled` and `disabled`; it must be
# given upstream's caller names (all_stop) or the results vanish.
_DAEMON_LIST = (
    "daemon_list enabled_daemons disabled_daemons || exit 1\n"
    'printf "%s\\n" "$enabled_daemons" "$disabled_daemons" "$DAEMONS"\n'
)

_POLL_SECONDS = 0.2
"""Supervision and step poll; also the bound on noticing a stop signal during a
step, a watchfrr exit or a sentinel written without a signal."""

_STOP_SIGNALS = frozenset({signal.SIGTERM, signal.SIGINT})

DAEMON_LOST = "daemon lost"
STARTUP_FAILED = "startup failed"
WATCHFRR_EXITED = "watchfrr exited"
STOPPED = "stopped"


def get_backbone_ip(steps: Steps, iface: str = "backbone") -> str:
    """First IPv4 address of ``iface``, from ``ip -j addr show``, as a startup step.

    Raises ``StartupFailedError`` when there is none: the container must not
    run without its backbone interface (the kubelet restarts it).
    """
    argv = ["ip", "-j", "addr", "show", iface]
    rc, out = steps.run(f"ip addr show {iface}", argv, capture=True)
    if rc != 0:
        msg = f"cannot resolve the {iface} address: ip exited {rc}"
        raise StartupFailedError(msg)
    try:
        return str(json.loads(out)[0]["addr_info"][0]["local"])
    except (ValueError, IndexError, KeyError, TypeError) as exc:
        msg = f"cannot resolve the {iface} address: {exc!r}"
        raise StartupFailedError(msg) from exc


def render_and_write_frr_conf() -> None:
    """Render frr.conf via garuda_frr.render and write it; raises ``StartupFailedError``."""
    try:
        conf = render.render_all_from_env()
    except render.RenderError as exc:
        msg = f"render failed: {exc}"
        raise StartupFailedError(msg) from exc
    _FRR_CONF.parent.mkdir(parents=True, exist_ok=True)
    _FRR_CONF.write_text(conf)


def validate_frr_conf(steps: Steps) -> None:
    """``vtysh -CC`` on the rendered frr.conf as a startup step; raises ``StartupFailedError``."""
    rc, _ = steps.run("vtysh -CC", ["vtysh", "-CC", str(_FRR_CONF)])
    if rc != 0:
        msg = f"vtysh -CC {_FRR_CONF} exited {rc}"
        raise StartupFailedError(msg)


def copy_vtysh_conf_if_present() -> None:
    """Copy /etc/garuda/profile/vtysh.conf to /etc/frr/vtysh.conf if present."""
    src = Path("/etc/garuda/profile/vtysh.conf")
    if src.is_file():
        Path("/etc/frr/vtysh.conf").write_bytes(src.read_bytes())


def copy_daemons_if_present() -> None:
    """Copy /etc/garuda/profile/daemons to /etc/frr/daemons if present.

    Restores the step dropped when entrypoint.sh was replaced by this module.
    Without this, /etc/frr/daemons stays the base-image default (ospfd=no) and
    OSPF never starts regardless of capabilities.
    """
    profile_mount = os.environ.get("PROFILE_MOUNT", "/etc/garuda/profile")
    src = Path(profile_mount) / "daemons"
    if src.is_file():
        Path("/etc/frr/daemons").write_bytes(src.read_bytes())
        click.echo(f"frr-sidecar: copied {src} -> /etc/frr/daemons", err=True)


class StartupFailedError(Exception):
    """Startup cannot complete; the message is the termination detail."""


class StopRequestedError(Exception):
    """SIGTERM or SIGINT arrived during startup."""


def frr_step(command: str, *args: str) -> list[str]:
    """argv running ``command`` (positional ``args`` as ``$1``...) after sourcing frrcommon.sh."""
    return ["/bin/bash", "-c", _FRRCOMMON + command, "frr", *args]


class Steps:
    """Runs startup steps against the recorded signals; names the current step.

    Each step runs in its own process group. On a stop signal
    ``StopRequestedError`` is raised at once, within one poll; the running step
    is neither killed nor waited for (the container runtime kills it when the
    entrypoint exits). Stop is checked before and after every step. The
    budget is not checked here: ``expire_startup`` owns it and reads
    ``current`` for its message.
    """

    def __init__(self, received: list[int]) -> None:
        self._received = received
        self.current = "the probe server"
        """What startup is doing now, for the budget message; ``check`` sets it."""

    def _stop(self) -> None:
        if _STOP_SIGNALS & set(self._received):
            raise StopRequestedError

    def check(self, name: str) -> None:
        """Record ``name`` as what comes next; raise if a stop was recorded."""
        self.current = name
        self._stop()

    def run(self, name: str, argv: Sequence[str], *, capture: bool = False) -> tuple[int, str]:
        """Run one step; return its exit code and, with ``capture``, its stdout."""
        self.check(name)
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE if capture else None,
            text=True,
            start_new_session=True,
        )
        while True:
            try:
                out, _ = proc.communicate(timeout=_POLL_SECONDS)
            except subprocess.TimeoutExpired:
                if not _STOP_SIGNALS & set(self._received):
                    continue
                click.echo(
                    f"frr-sidecar: abandoning startup step {name} (pid {proc.pid})", err=True
                )
                raise StopRequestedError from None
            self._stop()
            return proc.returncode, out or ""


def clear_run_dir() -> None:
    """Delete the FRR run dir's contents: no pid file, socket or sentinel survives."""
    try:
        entries = list(_RUN_DIR.iterdir())
    except FileNotFoundError:
        return
    for entry in entries:
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def start_frr(steps: Steps) -> list[str]:
    """Start every enabled daemon and apply its configuration; return the daemons.

    Startup steps after the probe server, in contract order (image/README.md).
    Raises ``StartupFailedError`` naming what failed.
    """
    steps.check("clearing /var/run/frr")
    clear_run_dir()
    rc, out = steps.run("daemon_list", frr_step(_DAEMON_LIST), capture=True)
    lines = out.splitlines()
    if rc != 0 or len(lines) < 3:
        msg = f"daemon_list failed (exit {rc})"
        raise StartupFailedError(msg)
    enabled, disabled, known = (line.split() for line in lines[-3:])
    multi = [d for d in enabled if "-" in d]
    if multi:
        msg = f"multi-instance daemons are not supported: {' '.join(multi)}"
        raise StartupFailedError(msg)
    unprepared = [d for d in known if d not in enabled and d not in disabled]
    if unprepared:
        msg = f"daemon_prep failed for {' '.join(unprepared)}"
        raise StartupFailedError(msg)
    if not _FRR_CONF.is_file():
        msg = f"{_FRR_CONF} is missing"
        raise StartupFailedError(msg)
    for daemon in enabled:
        rc, _ = steps.run(f"daemon_start {daemon}", frr_step('daemon_start --all "$1"', daemon))
        if rc != 0:
            msg = f"daemon_start {daemon} exited {rc}"
            raise StartupFailedError(msg)
    for daemon in enabled:
        rc, _ = steps.run(f"vtysh -b -d {daemon}", frr_step('vtysh_b "$1"', daemon))
        if rc != 0:
            msg = f"vtysh -b -d {daemon} exited {rc}"
            raise StartupFailedError(msg)
    return enabled


def spawn(name: str, argv: list[str], env: dict[str, str] | None = None) -> subprocess.Popen[bytes]:
    """Start one child; it is never signalled or waited for at the end (README "Shutdown")."""
    proc = subprocess.Popen(argv, env=env)
    click.echo(f"frr-sidecar: started {name} pid={proc.pid}", err=True)
    return proc


def wait_for_end(watchfrr: subprocess.Popen[bytes], received: list[int]) -> int | None:
    """Supervise until the container must end; drop readiness; return watchfrr's code.

    The end is a recorded signal (the hook's SIGUSR1, SIGTERM, SIGINT), the
    hook's sentinel, or watchfrr's own exit. watchfrr's code is polled here:
    if it had exited, that is the outcome even when a TERM arrived meanwhile.
    ``None`` while it runs.
    """
    while not received and not _DAEMON_LOST.exists():
        try:
            watchfrr.wait(timeout=_POLL_SECONDS)
        except subprocess.TimeoutExpired:
            continue
        break
    liveness.state.ending()
    return watchfrr.poll()


@dataclass(frozen=True)
class Outcome:
    """Why the container ends: ``kind`` is one of the four documented kinds."""

    kind: str
    detail: str

    @property
    def code(self) -> int:
        """Exit code: 0 for an orderly stop, 1 otherwise."""
        return 0 if self.kind == STOPPED else 1

    @property
    def message(self) -> str:
        """``<kind>: <detail>``, the termination message."""
        return f"{self.kind}: {self.detail}"


def _lost_daemon() -> str | None:
    """The daemon named in the hook's sentinel; ``None`` without a sentinel."""
    if not _DAEMON_LOST.exists():
        return None
    try:
        lines = _DAEMON_LOST.read_text().split()
    except OSError as exc:
        click.echo(f"frr-sidecar: cannot read {_DAEMON_LOST}: {exc}", err=True)
        return "unknown daemon (unreadable sentinel)"
    return lines[0][:64] if lines else "unknown daemon (empty sentinel)"


def outcome(received: list[int], startup_error: str | None, watchfrr_rc: int | None) -> Outcome:
    """Decide the container's end from the final state, right before the exit.

    Precedence: a lost daemon (sentinel or SIGUSR1), a startup failure,
    watchfrr's own exit, an orderly stop.
    """
    lost = _lost_daemon()
    if lost is not None or signal.SIGUSR1 in received:
        return Outcome(DAEMON_LOST, lost or "unknown daemon (SIGUSR1 without sentinel)")
    if startup_error is not None:
        return Outcome(STARTUP_FAILED, startup_error)
    if watchfrr_rc is not None:
        return Outcome(WATCHFRR_EXITED, f"code {watchfrr_rc}")
    stops = [signal.Signals(s).name for s in received if s in _STOP_SIGNALS]
    return Outcome(STOPPED, stops[0] if stops else "unknown")


def expire_startup(state: liveness.Liveness, steps: Steps) -> None:
    """The startup budget timer: unless the main thread settled first, exit 1 now.

    Runs once, ``liveness.STARTUP_SECONDS`` after the entrypoint's start, in
    its own thread, so a main thread blocked anywhere (a step, a file read)
    cannot delay it. ``state.expire`` decides under the lock that also guards
    ``startup_ended`` and ``end``; once it won, the main thread can neither
    end startup nor write another outcome (``_await_budget_exit``). Each
    report is best effort against I/O errors (a broken stderr); the exit
    follows whatever they raise.
    """
    if not state.expire():
        return
    try:
        detail = f"startup budget of {liveness.STARTUP_SECONDS}s exhausted at {steps.current}"
        message = f"{STARTUP_FAILED}: {detail}"
        with contextlib.suppress(OSError):
            click.echo(f"frr-sidecar: {message}; exiting 1", err=True)
        with contextlib.suppress(OSError):
            write_termination_message(message)
    finally:
        os._exit(1)


def _await_budget_exit(budget: threading.Timer) -> NoReturn:
    """The budget won: its timer owns the outcome and ends the process."""
    budget.join()
    os._exit(1)  # not reached: expire_startup always ends in os._exit(1)


def write_termination_message(message: str) -> None:
    """Best effort: the kubelet reads it as ``lastState.terminated.message``."""
    try:
        _TERMINATION_LOG.write_text(message)
    except OSError as exc:
        click.echo(f"frr-sidecar: cannot write {_TERMINATION_LOG}: {exc}", err=True)


def prepare(steps: Steps, *, skip_render: bool) -> None:
    """Startup step 2: resolve the backbone address, render, copy and validate."""
    backbone_ip = get_backbone_ip(steps)
    os.environ["BACKBONE_IP"] = backbone_ip
    click.echo(f"frr-sidecar: BACKBONE_IP={backbone_ip}", err=True)
    if not skip_render:
        steps.check("rendering")
        render_and_write_frr_conf()
        copy_vtysh_conf_if_present()
        copy_daemons_if_present()
        validate_frr_conf(steps)
    steps.check("the end of rendering")


@click.command()
@click.option(
    "--skip-render",
    is_flag=True,
    help="Skip render and validation; assume /etc/frr/frr.conf is ready.",
)
@click.option(
    "--validate-only",
    is_flag=True,
    help="Render and validate, but do not start FRR.",
)
def main(skip_render: bool, validate_only: bool) -> None:
    """garuda-frr-entrypoint: container entry orchestrator."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    received: list[int] = []

    def record(signum: int, _frame: FrameType | None) -> None:
        received.append(signum)
        liveness.state.ending()

    for signum in (signal.SIGUSR1, signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, record)

    steps = Steps(received)
    budget = threading.Timer(liveness.STARTUP_SECONDS, expire_startup, args=(liveness.state, steps))
    budget.daemon = True
    budget.start()
    if not validate_only:
        probes.start()

    startup_error: str | None = None
    watchfrr_rc: int | None = None
    try:
        prepare(steps, skip_render=skip_render)
        if validate_only:
            click.echo("frr-sidecar: validate-only mode, exiting after validation", err=True)
            sys.exit(0)
        if os.environ.get("PBR_TRANSIT_TAG"):
            spawn("transit_watcher", ["garuda-transit-watcher"])
        spawn("vty_bridge", ["garuda-vty-bridge"])
        daemons = start_frr(steps)
        steps.check("the watchfrr spawn")
        conf = _FRR_CONF.read_text()
        watchfrr = spawn(
            "watchfrr",
            [
                _WATCHFRR,
                "--min-restart-interval",
                "5",
                "-r",
                f"{_HOOK} %s {_DAEMON_LOST}",
                *daemons,
            ],
            env={**os.environ, "GARUDA_FRR_ENTRYPOINT_PID": str(os.getpid())},
        )
        if not liveness.state.startup_ended(daemons):
            _await_budget_exit(budget)
        click.echo("frr-sidecar: startup ended", err=True)
        garp.start(conf)
    except StopRequestedError:
        click.echo("frr-sidecar: stop requested during startup", err=True)
    except StartupFailedError as exc:
        startup_error = str(exc)
        click.echo(f"frr-sidecar: startup failed: {exc}", err=True)
    except Exception as exc:
        # Any other error (an unreadable or undecodable profile file, ...) still
        # takes the outcome path with a termination message (README "Startup").
        startup_error = f"{type(exc).__name__}: {exc}"
        logging.getLogger(__name__).exception("frr-sidecar: startup failed")
    else:
        watchfrr_rc = wait_for_end(watchfrr, received)
    finally:
        budget.cancel()
    # No cleanup: the runtime kills every process left in the container (README "Shutdown").
    if not liveness.state.end():
        _await_budget_exit(budget)
    result = outcome(received, startup_error, watchfrr_rc)
    click.echo(f"frr-sidecar: {result.message}; exiting {result.code}", err=True)
    write_termination_message(result.message)
    sys.exit(result.code)
