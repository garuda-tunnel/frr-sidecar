"""garuda-frr-entrypoint — container entrypoint orchestrator.

Replaces the legacy bash entrypoint.sh. Responsibilities:
  1. Read BACKBONE_IP from the backbone interface (Python parse of `ip -j addr show`).
  2. Render frr.conf via garuda_frr.render (function call, no subprocess hop).
  3. Validate via `vtysh -CC` subprocess.
  4. Spawn transit_watcher and vty_bridge as managed child processes (Popen).
  5. Run the FRR supervisor (watchfrr) as a managed child, with a restart hook
     that ends the container on any restart request after startup instead of
     restarting in place (garuda/frr-sidecar#26).
  6. Announce the addresses FRR installs with gratuitous ARP (garuda_frr.garp,
     background thread) so a recreated pod's neighbours drop the old MAC.
  7. Signal handlers only record what happened and forward SIGTERM to watchfrr;
     the main thread terminates children in deterministic order (transit_watcher,
     vty_bridge, watchfrr) once watchfrr has exited. A handler that shut things
     down itself would re-enter Popen.wait() while the main thread is inside it.
  8. Exit 1 when a daemon was lost (restart hook sent SIGUSR1 to the pid the
     entrypoint gave it in GARUDA_FRR_ENTRYPOINT_PID — never assumed to be 1,
     pods with shareProcessNamespace have `pause` there), 0 on an orderly stop,
     otherwise watchfrr's own exit code.

Why Python (vs the previous bash entrypoint.sh):
  - bash trap discarded by `exec`; replacing with `& wait $!` worked but is fragile.
  - subprocess.Popen + signal.signal gives deterministic, testable signal handling.
  - render() callable directly instead of subprocess + stdout redirect.
  - single Python toolchain in the image (parity with render, vty_bridge, transit_watcher).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import click

from garuda_frr import garp, render

# Same launch as /usr/lib/frr/docker-start (daemon_list reads /etc/frr/daemons),
# plus the fail-fast restart hook. watchfrr's default --min-restart-interval 60
# would postpone the zebra-triggered restart during the container's first minute.
_DAEMON_LOST = Path("/var/run/frr/garuda-daemon-lost")
_WATCHFRR = (
    "source /usr/lib/frr/frrcommon.sh && "
    'log_success_msg() { echo "$@"; } && log_warning_msg() { echo "$@" >&2; } && '
    'log_failure_msg() { echo "$@" >&2; } && '
    "exec /usr/lib/frr/watchfrr --min-restart-interval 5 "
    "-r '/usr/local/bin/garuda-watchfrr-restart %s' $(daemon_list)"
)


def get_backbone_ip(iface: str = "backbone") -> str:
    """Parse `ip -j addr show <iface>` JSON for the first IPv4 address.

    Exits with code 1 on failure so kubelet retries the container
    (per AGENTS.md: if backbone interface is absent, entrypoint MUST exit non-zero).
    """
    try:
        result = subprocess.run(
            ["ip", "-j", "addr", "show", iface],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        data = json.loads(result.stdout)
        return data[0]["addr_info"][0]["local"]
    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        json.JSONDecodeError,
        IndexError,
        KeyError,
    ) as e:
        click.echo(f"FATAL: cannot resolve {iface} IP: {e}", err=True)
        sys.exit(1)


def render_and_write_frr_conf() -> None:
    """Render frr.conf via garuda_frr.render and write to /etc/frr/frr.conf."""
    conf = render.render_all_from_env()
    Path("/etc/frr").mkdir(parents=True, exist_ok=True)
    Path("/etc/frr/frr.conf").write_text(conf)


def validate_frr_conf() -> None:
    """Run `vtysh -CC /etc/frr/frr.conf`. Exit 1 on failure."""
    try:
        subprocess.run(["vtysh", "-CC", "/etc/frr/frr.conf"], check=True, timeout=10)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        click.echo(f"FATAL: vtysh -CC failed: {e}", err=True)
        sys.exit(1)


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


WATCHFRR_KILL_SECONDS = 10.0
"""After a stop or loss was requested: TERM to watchfrr, then KILL if it is still here."""

_STOP_SIGNALS = frozenset({signal.SIGTERM, signal.SIGINT})


def exit_code(watchfrr_rc: int | None, daemon_lost: bool, stopping: bool) -> int:
    """Pick the container's exit code; a lost daemon outranks an orderly stop."""
    if daemon_lost:
        return 1
    if stopping:
        return 0
    assert watchfrr_rc is not None
    return watchfrr_rc if watchfrr_rc >= 0 else 128 - watchfrr_rc


def daemon_lost_reason(received: list[int]) -> str:
    """Why the container ends, or ``""``: SIGUSR1 from the hook or the sentinel
    file. The sentinel's mere existence counts; its content only decorates the
    log, so an unreadable one (a directory, permissions) must not raise here."""
    if _DAEMON_LOST.exists():
        try:
            lost = _DAEMON_LOST.read_text().strip()
        except OSError as exc:
            click.echo(f"frr-sidecar: cannot read {_DAEMON_LOST}: {exc}", err=True)
            lost = ""
        return (
            f"FATAL: FRR {lost or 'daemon lost'}; ending the container so the kubelet restarts it"
        )
    return "FATAL: FRR daemon lost (SIGUSR1); ending the container so the kubelet restarts it"


class ProcessSupervisor:
    """Track child processes and shut them down in reverse spawn order on signal."""

    def __init__(self) -> None:
        self._procs: list[tuple[str, subprocess.Popen]] = []
        self._shutting_down = False

    def spawn(self, name: str, argv: list[str], **kwargs) -> subprocess.Popen:
        proc = subprocess.Popen(argv, **kwargs)
        self._procs.append((name, proc))
        return proc

    def get(self, name: str) -> subprocess.Popen | None:
        for proc_name, proc in self._procs:
            if proc_name == name:
                return proc
        return None

    def shutdown(self, reason: str) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        click.echo(f"frr-sidecar: {reason}; terminating children", err=True)
        # Terminate in reverse spawn order: watchfrr last,
        # vty_bridge before, transit_watcher before that.
        for name, proc in reversed(self._procs):
            if proc.poll() is None:
                click.echo(f"frr-sidecar: terminating {name} pid={proc.pid}", err=True)
                proc.terminate()
        # Wait up to 5s for each, then SIGKILL.
        deadline = time.time() + 5.0
        for name, proc in reversed(self._procs):
            timeout = max(0.1, deadline - time.time())
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                click.echo(
                    f"frr-sidecar: {name} did not exit in time, sending SIGKILL",
                    err=True,
                )
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    click.echo(f"frr-sidecar: {name} not reaped after SIGKILL", err=True)


def reason_for(received: list[int], rc: int | None) -> str:
    """Log line for the shutdown: why the container ends."""
    if signal.SIGUSR1 in received or _DAEMON_LOST.exists():
        return daemon_lost_reason(received)
    if _STOP_SIGNALS & set(received):
        return "stop signal received"
    return f"watchfrr exited with code {rc}"


def wait_bounded(watchfrr: subprocess.Popen, received: list[int]) -> int | None:
    """Block until watchfrr exits, but never without bound.

    Once a stop or a loss was requested (``received`` non-empty, including a
    signal that arrived before watchfrr existed, or the hook's sentinel when
    its signal never arrived), watchfrr gets TERM if still alive — the handler
    already sent one for signals that arrived later — and is killed if it has
    not exited ``WATCHFRR_KILL_SECONDS`` after that. Even the reap after KILL
    is bounded: a child stuck in the kernel must not keep the container up.
    """
    deadline: float | None = None
    while True:
        if (received or _DAEMON_LOST.exists()) and deadline is None:
            deadline = time.monotonic() + WATCHFRR_KILL_SECONDS
            if watchfrr.poll() is None:
                watchfrr.terminate()
            click.echo(
                "frr-sidecar: stop or loss requested; waiting for watchfrr to exit", err=True
            )
        try:
            watchfrr.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        else:
            return watchfrr.returncode
        if deadline is not None and time.monotonic() >= deadline:
            click.echo(
                f"frr-sidecar: watchfrr ignored SIGTERM for {WATCHFRR_KILL_SECONDS:g}s; killing it",
                err=True,
            )
            watchfrr.kill()
            try:
                return watchfrr.wait(timeout=WATCHFRR_KILL_SECONDS)
            except subprocess.TimeoutExpired:
                click.echo(
                    "frr-sidecar: watchfrr not reaped after SIGKILL; exiting without it",
                    err=True,
                )
                return None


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
    # Stage 1: BACKBONE_IP discovery + export for downstream.
    backbone_ip = get_backbone_ip()
    os.environ["BACKBONE_IP"] = backbone_ip
    click.echo(f"frr-sidecar: BACKBONE_IP={backbone_ip}", err=True)

    # Stage 2: Render + validate.
    if not skip_render:
        render_and_write_frr_conf()
        copy_vtysh_conf_if_present()
        copy_daemons_if_present()
        validate_frr_conf()

    if validate_only:
        click.echo("frr-sidecar: validate-only mode, exiting after validation", err=True)
        sys.exit(0)

    # Stage 3: Process supervisor + signal handlers. Handlers only record the
    # event and make watchfrr exit; the main thread does the rest after
    # watchfrr.wait() returns (never shutdown() or sys.exit() from a handler:
    # that re-enters Popen.wait() while the main thread is inside it).
    supervisor = ProcessSupervisor()
    received: list[int] = []

    def handle_signal(signum: int, _frame: object) -> None:
        received.append(signum)
        proc = supervisor.get("watchfrr")
        if proc is not None and proc.poll() is None:
            proc.terminate()

    signal.signal(signal.SIGUSR1, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    # Stage 4: Spawn children in order: transit_watcher (if PBR enabled),
    # vty_bridge, watchfrr (supervises the FRR daemons).
    if os.environ.get("PBR_TRANSIT_TAG"):
        supervisor.spawn("transit_watcher", ["garuda-transit-watcher"])
    supervisor.spawn("vty_bridge", ["garuda-vty-bridge"])
    # The restart hook (run by watchfrr) signals this pid. It must not assume
    # PID 1: with shareProcessNamespace (Firezone) PID 1 is `pause`, and USR1
    # would tear down the whole pod sandbox.
    watchfrr = supervisor.spawn(
        "watchfrr",
        ["/bin/bash", "-c", _WATCHFRR],
        env={**os.environ, "GARUDA_FRR_ENTRYPOINT_PID": str(os.getpid())},
    )

    # The addresses in frr.conf (border alias) are installed by zebra after it
    # starts; announcing them before that is a no-op, so the thread polls first.
    garp.start(Path("/etc/frr/frr.conf").read_text())

    # Stage 5: Wait for the supervisor (watchfrr supervises FRR daemons). A
    # signal that arrived before watchfrr existed is acted on in wait_bounded.
    # Other children should outlive only as long as watchfrr does;
    # if watchfrr exits, we shut down. Never without bound (wait_bounded).
    rc = wait_bounded(watchfrr, received)
    # Cleanup first, then the exit decision from the final state: the hook may
    # still deliver SIGUSR1 or write the sentinel while the children terminate.
    reason = reason_for(received, rc)
    click.echo(f"frr-sidecar: {reason}; shutting down children", err=True)
    supervisor.shutdown(reason)
    daemon_lost = signal.SIGUSR1 in received or _DAEMON_LOST.exists()
    stopping = daemon_lost or bool(_STOP_SIGNALS & set(received))
    code = exit_code(rc, daemon_lost, stopping)
    click.echo(f"frr-sidecar: exiting {code}", err=True)
    sys.exit(code)
