"""Tests for image/watchfrr-restart.sh, the watchfrr restart hook.

The real script runs under /bin/sh with a ``kill`` stub first in PATH that
records its arguments and signals nothing. Every call means a daemon was lost
(image/README.md, "FRR lifecycle"): the hook writes the daemon name to the
sentinel given as ``$2`` (the channel) and sends SIGUSR1 to
GARUDA_FRR_ENTRYPOINT_PID (a wake-up), never to PID 1 (``pause`` in a pod with
shareProcessNamespace) or to any pid it cannot verify. A failed write or
signal still does the other and exits non-zero.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

HOOK = Path(__file__).parents[2] / "image" / "watchfrr-restart.sh"


@pytest.fixture
def hook(tmp_path: Path) -> SimpleNamespace:
    """PATH with the ``kill`` stub, the sentinel path and the stub's log."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "signals"
    kill_stub = bindir / "kill"
    kill_stub.write_text(f'#!/bin/sh\necho "$*" >>"{log}"\n')
    kill_stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    return SimpleNamespace(env=env, sentinel=tmp_path / "garuda-daemon-lost", log=log)


def run_hook(
    hook: SimpleNamespace, daemon: str, pid: str = "4242"
) -> subprocess.CompletedProcess[str]:
    """Run the hook as watchfrr would."""
    return subprocess.run(
        ["/bin/sh", str(HOOK), daemon, str(hook.sentinel)],
        env={**hook.env, "GARUDA_FRR_ENTRYPOINT_PID": pid},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


def signals(hook: SimpleNamespace) -> list[str]:
    return hook.log.read_text().splitlines() if hook.log.exists() else []


@pytest.mark.parametrize("daemon", ["zebra", "ospfd", "staticd", "mgmtd"])
def test_every_call_writes_the_daemon_and_signals_the_entrypoint(hook, daemon):
    """Any restart request ends the container: sentinel first, then SIGUSR1.

    Regression: an in-place restart after a zebra crash left new and old
    daemons side by side and the pod Ready (garuda/frr-sidecar#26).
    """
    proc = run_hook(hook, daemon)
    assert proc.returncode == 0, proc.stderr
    assert hook.sentinel.read_text() == f"{daemon}\n"
    assert signals(hook) == ["-USR1 4242"]


def test_signal_goes_to_the_given_pid_never_pid_1(hook):
    """Regression: the hook once hardcoded `kill -USR1 1`, which ends a shared-pid pod."""
    run_hook(hook, "zebra", pid="777")
    assert signals(hook) == ["-USR1 777"]


@pytest.mark.parametrize("bad", [None, "", "0", "1x", "-1", "1;2", "abc"])
def test_without_a_usable_pid_the_hook_writes_the_sentinel_and_fails(hook, bad):
    """No pid (or garbage): the sentinel is still written, nothing is signalled
    (no fallback to an unverified pid such as $PPID) and the hook exits non-zero.

    Regression (!38 review): the hook sent SIGTERM to $PPID, assumed to be
    watchfrr but never checked.
    """
    env = dict(hook.env)
    env.pop("GARUDA_FRR_ENTRYPOINT_PID", None)
    if bad is not None:
        env["GARUDA_FRR_ENTRYPOINT_PID"] = bad
    proc = subprocess.run(
        ["/bin/sh", str(HOOK), "zebra", str(hook.sentinel)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert proc.returncode != 0
    assert hook.sentinel.read_text() == "zebra\n"
    assert signals(hook) == []


def test_stale_pid_fails_the_hook_and_keeps_the_sentinel(hook):
    """A pid that no longer runs: the real kill fails, the hook exits non-zero,
    and the sentinel the entrypoint polls for is there."""
    gone = subprocess.Popen(["true"])
    gone.wait()
    env = {k: v for k, v in hook.env.items() if k != "PATH"}
    env["PATH"] = os.environ["PATH"]
    proc = subprocess.run(
        ["/bin/sh", str(HOOK), "ospfd", str(hook.sentinel)],
        env={**env, "GARUDA_FRR_ENTRYPOINT_PID": str(gone.pid)},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert proc.returncode != 0
    assert f"kill -USR1 {gone.pid} failed" in proc.stderr
    assert hook.sentinel.read_text() == "ospfd\n"


def test_unwritable_sentinel_still_signals_and_fails(hook):
    """If the sentinel cannot be written the signal must still go out, and the
    hook exits non-zero."""
    hook.sentinel.mkdir()
    proc = run_hook(hook, "zebra")
    assert proc.returncode != 0
    assert "cannot write" in proc.stderr
    assert signals(hook) == ["-USR1 4242"]
