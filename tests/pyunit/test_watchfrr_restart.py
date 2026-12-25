"""Tests for image/watchfrr-restart.sh, the watchfrr restart hook.

The real script runs with a temp FRR tree: a stub ``frrcommon.sh`` that sets
``V_PATH`` from the test, a stub ``watchfrr.sh`` that records its arguments, and
a stub ``kill`` that records the signal and pid (never signals anything real).
After startup, any restart request from watchfrr, any name, any reason, must
end the container; an in-place restart recreated the incident (#26). Before
startup completes (no ``garuda-all-up`` marker yet) the request gets
upstream's in-place restart instead: watchfrr asks for one while the daemons
come up, and ending the container on that looped a slow node into
CrashLoopBackOff. The entrypoint pid comes from GARUDA_FRR_ENTRYPOINT_PID:
never PID 1, which is `pause` in a pod with shareProcessNamespace.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

HOOK = Path(__file__).parents[2] / "image" / "watchfrr-restart.sh"


@pytest.fixture
def frr_tree(tmp_path: Path) -> dict:
    """Stub FRR tree; returns paths and the log files the stubs write to."""
    lib = tmp_path / "lib"
    lib.mkdir()
    vpath = tmp_path / "run"
    vpath.mkdir()
    (lib / "frrcommon.sh").write_text(f'V_PATH="{vpath}"\n')
    calls = tmp_path / "calls"
    (lib / "watchfrr.sh").write_text('#!/bin/sh\necho "$*" >>"' + str(calls) + '"\n')
    signals = tmp_path / "signals"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    kill_stub = bindir / "kill"
    kill_stub.write_text('#!/bin/sh\necho "kill $*" >>"' + str(signals) + '"\n')
    for f in (lib / "watchfrr.sh", kill_stub):
        f.chmod(0o755)
    return {
        "env": {
            **os.environ,
            "GARUDA_FRR_LIB": str(lib),
            "GARUDA_KILL": str(kill_stub),
            "GARUDA_FRR_ENTRYPOINT_PID": "4242",
        },
        "lib": lib,
        "vpath": vpath,
        "calls": calls,
        "signals": signals,
    }


def run_hook(tree: dict, name: str, **env: str) -> subprocess.CompletedProcess:
    env_ = {**tree["env"], **env}
    for key, value in env.items():
        if value is None:
            env_.pop(key, None)
    return subprocess.run(
        ["/bin/sh", str(HOOK), name],
        env=env_,
        capture_output=True,
        text=True,
        check=False,
    )


def read(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []


def test_first_call_starts_frr_once(frr_tree):
    """The first call claims startup and runs upstream's `watchfrr.sh restart all`."""
    proc = run_hook(frr_tree, "all")
    assert proc.returncode == 0, proc.stderr
    assert read(frr_tree["calls"]) == ["restart all"]
    assert (frr_tree["vpath"] / "garuda-started").is_file()
    assert read(frr_tree["signals"]) == []


@pytest.mark.parametrize("name", ["all", "zebra", "ospfd", "staticd"])
def test_any_later_call_ends_the_container(frr_tree, name):
    """After startup, any restart request writes the sentinel and signals the entrypoint pid."""
    run_hook(frr_tree, "all")
    (frr_tree["vpath"] / "garuda-all-up").touch()
    proc = run_hook(frr_tree, name)
    assert proc.returncode == 0, proc.stderr
    assert read(frr_tree["calls"]) == ["restart all"]  # never a second start
    sentinel = frr_tree["vpath"] / "garuda-daemon-lost"
    assert sentinel.read_text().startswith(f"{name}: ")
    assert read(frr_tree["signals"]) == ["kill -USR1 4242"]
    assert f"FRR daemon {name}" in proc.stderr


# ---------------------------------------------------------------------------
# Startup grace: before garuda-all-up exists, upstream's in-place restart
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["staticd", "zebra", "ospfd", "mgmtd", "all"])
def test_restart_request_before_startup_complete_restarts_in_place(frr_tree, name):
    """Regression: watchfrr asked for a `staticd` restart about 5 s after the
    container started, while the daemons were still coming up on a slow node.
    The hook took it for a post-startup loss and ended the container, which
    looped into CrashLoopBackOff. Without the marker the request is passed to
    upstream's ``watchfrr.sh restart`` with the name watchfrr asked for, and
    nothing is written or signalled."""
    run_hook(frr_tree, "all")
    proc = run_hook(frr_tree, name)
    assert proc.returncode == 0, proc.stderr
    assert read(frr_tree["calls"]) == ["restart all", f"restart {name}"]
    assert not (frr_tree["vpath"] / "garuda-daemon-lost").exists()
    assert read(frr_tree["signals"]) == []
    assert "restarting in place" in proc.stderr
    assert "ending the container" not in proc.stderr


def test_first_call_with_a_daemon_name_before_startup_does_not_start_frr(frr_tree):
    """A daemon-named call without the startup claim never starts FRR: the
    in-place branch restarts that one daemon, it does not run `restart all`."""
    run_hook(frr_tree, "zebra")
    assert read(frr_tree["calls"]) == ["restart zebra"]
    assert not (frr_tree["vpath"] / "garuda-started").exists()
    assert read(frr_tree["signals"]) == []


def test_marker_is_the_boundary(frr_tree):
    """Same request, both sides of the marker: in-place before, container end
    after. The marker is only read; the hook never removes it."""
    vpath = frr_tree["vpath"]
    run_hook(frr_tree, "all")
    run_hook(frr_tree, "staticd")
    (vpath / "garuda-all-up").touch()
    run_hook(frr_tree, "staticd")
    assert read(frr_tree["calls"]) == ["restart all", "restart staticd"]
    assert (vpath / "garuda-all-up").is_file()
    assert read(frr_tree["signals"]) == ["kill -USR1 4242"]
    assert (vpath / "garuda-daemon-lost").read_text().startswith("staticd: ")


def test_hook_forked_during_startup_stays_in_place_if_the_marker_appears_meanwhile(frr_tree):
    """The cut-over: watchfrr forks the hook for a startup restart, and the
    marker is written while that hook is still running. The hook decided once
    at fork time (no marker -> in-place), it never re-reads the marker, and
    the in-place restart it exec's into is the only thing it does. (The
    checker keeps the marker absent while a restart is running, see
    test_liveness.py; this pins the hook's half of the exclusivity.)

    Code: image/watchfrr-restart.sh
    Assertion: the hook waits for ``watchfrr.sh restart`` to finish, writes
    nothing, signals nothing, and exits 0 whatever the marker does meanwhile."""
    run_hook(frr_tree, "all")
    release = frr_tree["vpath"] / "release"
    started = frr_tree["vpath"] / "restart-started"
    # A restart that blocks until `release` exists, and records that it began.
    (frr_tree["lib"] / "watchfrr.sh").write_text(
        '#!/bin/sh\necho "$*" >>"' + str(frr_tree["calls"]) + '"\n'
        ': >"' + str(started) + '"\n'
        'while [ ! -e "' + str(release) + '" ]; do sleep 0.01; done\n'
    )
    hook = subprocess.Popen(
        ["/bin/sh", str(HOOK), "staticd"],
        env=frr_tree["env"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert started.exists(), "the in-place restart never began"
        # Marker appears while the hook (as watchfrr.sh) is still running.
        (frr_tree["vpath"] / "garuda-all-up").touch()
        time.sleep(0.05)
        assert hook.poll() is None, "the hook must still be inside the restart"
        assert not (frr_tree["vpath"] / "garuda-daemon-lost").exists()
    finally:
        release.touch()
        _, err = hook.communicate(timeout=10)
    assert hook.returncode == 0, err
    assert read(frr_tree["calls"]) == ["restart all", "restart staticd"]
    assert read(frr_tree["signals"]) == []
    assert "restarting in place" in err
    assert "ending the container" not in err


def test_signal_goes_to_the_entrypoint_pid_never_pid_1(frr_tree):
    """The target pid is exactly the one the entrypoint passed, not 1 (the
    pod's `pause` when the pid namespace is shared)."""
    run_hook(frr_tree, "all")
    (frr_tree["vpath"] / "garuda-all-up").touch()
    run_hook(frr_tree, "zebra", GARUDA_FRR_ENTRYPOINT_PID="777")
    assert read(frr_tree["signals"]) == ["kill -USR1 777"]
    assert not any(line.endswith(" 1") for line in read(frr_tree["signals"]))


@pytest.mark.parametrize("bad", [None, "", "0", "-1", "1;2", "abc"])
def test_missing_or_garbage_pid_falls_back_to_terminating_watchfrr(frr_tree, bad):
    """Without a usable pid nothing is signalled (never PID 1): the sentinel is
    written, the fallback logs loudly and TERM goes to $PPID = watchfrr, which
    forks this hook directly, so watchfrr.wait() returns in the entrypoint."""
    run_hook(frr_tree, "all")
    (frr_tree["vpath"] / "garuda-all-up").touch()
    # A runner shell prints its pid and runs the hook as a child, standing in
    # for watchfrr: $PPID inside the hook is that shell.
    env = dict(frr_tree["env"])
    if bad is None:
        env.pop("GARUDA_FRR_ENTRYPOINT_PID")
    else:
        env["GARUDA_FRR_ENTRYPOINT_PID"] = bad
    runner = subprocess.Popen(
        [
            "/bin/sh",
            "-c",
            f'echo "runner=$$" >>"{frr_tree["signals"]}"; /bin/sh "$0" zebra',
            str(HOOK),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _out, err = runner.communicate(timeout=10)
    assert (frr_tree["vpath"] / "garuda-daemon-lost").read_text().startswith("zebra: ")
    lines = read(frr_tree["signals"])
    runner_pid = lines[0].split("=")[1]
    assert [line for line in lines if line.startswith("kill ")] == [
        f"kill -TERM {runner_pid}"
    ]
    assert not any(line.endswith(" 1") for line in lines)
    assert "is not a pid" in err


def test_hook_never_signals_pid_1(frr_tree):
    """Regression: the hook hardcoded `kill -USR1 1`; in a shared-pid pod that is
    `pause`, and USR1's default action ends the whole sandbox."""
    run_hook(frr_tree, "all")
    (frr_tree["vpath"] / "garuda-all-up").touch()
    run_hook(frr_tree, "zebra")
    run_hook(frr_tree, "all", GARUDA_FRR_ENTRYPOINT_PID="")
    assert all(not line.endswith(" 1") for line in read(frr_tree["signals"]))


@pytest.mark.parametrize("name", ["zebra", "ospfd", "staticd", "mgmtd", ""])
def test_first_call_with_a_daemon_name_never_starts_frr(frr_tree, name):
    """Only the initial `all` may take the startup branch: any other name, even
    without a claim, never starts FRR. After startup it ends the container
    instead; before it, see the startup-grace tests below."""
    (frr_tree["vpath"] / "garuda-all-up").touch()
    proc = run_hook(frr_tree, name)
    assert read(frr_tree["calls"]) == []
    assert read(frr_tree["signals"]) == ["kill -USR1 4242"]
    assert not (frr_tree["vpath"] / "garuda-started").exists()
    assert "not starting FRR again" in proc.stderr


def test_sentinel_records_pid_file_when_present(frr_tree):
    """The sentinel names the daemon and the pid file content, for the exit log."""
    (frr_tree["vpath"] / "zebra.pid").write_text("4242\n")
    run_hook(frr_tree, "all")
    (frr_tree["vpath"] / "garuda-all-up").touch()
    run_hook(frr_tree, "zebra")
    assert "pid file: 4242" in (frr_tree["vpath"] / "garuda-daemon-lost").read_text()


def test_unwritable_state_dir_still_signals(frr_tree):
    """If the sentinel cannot be written the signal must still go out."""
    run_hook(frr_tree, "all")
    (frr_tree["vpath"] / "garuda-all-up").touch()
    (frr_tree["vpath"] / "garuda-daemon-lost").mkdir()  # a directory: the write fails
    proc = run_hook(frr_tree, "zebra")
    assert proc.returncode == 0
    assert "cannot write" in proc.stderr
    assert read(frr_tree["signals"]) == ["kill -USR1 4242"]


def test_unclaimable_state_dir_on_first_call_fails_loudly(frr_tree):
    """A first call that cannot create the claim must not start FRR silently.

    The claim path is a directory, so `: >` fails for any user (CI runs as
    root, where a read-only dir would not have been enough).
    """
    (frr_tree["vpath"] / "garuda-started").mkdir()
    (frr_tree["vpath"] / "garuda-all-up").touch()
    proc = run_hook(frr_tree, "all")
    assert read(frr_tree["calls"]) == []
    assert read(frr_tree["signals"]) == ["kill -USR1 4242"]
    assert "not starting FRR again" in proc.stderr
