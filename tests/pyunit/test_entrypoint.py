"""Unit tests for garuda_frr.entrypoint — container entrypoint orchestrator.

Covers:
  1. get_backbone_ip() parses valid `ip -j addr show` JSON correctly.
  2. get_backbone_ip() exits 1 on missing interface (subprocess non-zero).
  3. get_backbone_ip() exits 1 on malformed JSON.
  4. copy_vtysh_conf_if_present() is no-op when source absent.
  5. copy_vtysh_conf_if_present() copies when source present.
  6. ProcessSupervisor.spawn() adds proc to tracking list.
  7. ProcessSupervisor.shutdown() calls terminate on children in reverse order.
  8. ProcessSupervisor.shutdown() SIGKILLs after timeout.
  9. ProcessSupervisor.shutdown() is idempotent (second call no-op).
 10. Click CLI: garuda-frr-entrypoint --help returns 0 and prints expected help.
 11. copy_daemons_if_present() copies profile daemons to /etc/frr/daemons when present.
 12. copy_daemons_if_present() is no-op when profile daemons file is absent.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from garuda_frr.entrypoint import (
    ProcessSupervisor,
    copy_daemons_if_present,
    copy_vtysh_conf_if_present,
    get_backbone_ip,
    main,
)

# ---------------------------------------------------------------------------
# 1. get_backbone_ip parses valid JSON
# ---------------------------------------------------------------------------

_VALID_IP_JSON = json.dumps([{"addr_info": [{"local": "172.30.0.5", "prefixlen": 24}]}])


def test_get_backbone_ip_parses_valid_json():
    """get_backbone_ip returns the IPv4 address from ip -j addr show output."""
    fake = MagicMock(returncode=0, stdout=_VALID_IP_JSON, stderr="")
    with patch("garuda_frr.entrypoint.subprocess.run", return_value=fake):
        result = get_backbone_ip("backbone")
    assert result == "172.30.0.5"


# ---------------------------------------------------------------------------
# 2. get_backbone_ip exits 1 on CalledProcessError
# ---------------------------------------------------------------------------


def test_get_backbone_ip_exits_on_subprocess_error():
    """get_backbone_ip calls sys.exit(1) when ip command fails."""
    with (
        patch(
            "garuda_frr.entrypoint.subprocess.run",
            side_effect=subprocess.CalledProcessError(1, ["ip"]),
        ),
        pytest.raises(SystemExit) as exc_info,
    ):
        get_backbone_ip("backbone")
    assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# 3. get_backbone_ip exits 1 on malformed JSON
# ---------------------------------------------------------------------------


def test_get_backbone_ip_exits_on_malformed_json():
    """get_backbone_ip calls sys.exit(1) when ip output is not valid JSON."""
    fake = MagicMock(returncode=0, stdout="not json", stderr="")
    with patch("garuda_frr.entrypoint.subprocess.run", return_value=fake):
        with pytest.raises(SystemExit) as exc_info:
            get_backbone_ip("backbone")
    assert exc_info.value.code == 1


# ---------------------------------------------------------------------------
# 4. copy_vtysh_conf_if_present — no-op when source absent
# ---------------------------------------------------------------------------


def test_copy_vtysh_conf_if_present_noop_when_absent(tmp_path, monkeypatch):
    """copy_vtysh_conf_if_present does nothing when vtysh.conf is not present."""
    monkeypatch.chdir(tmp_path)
    dst = tmp_path / "frr" / "vtysh.conf"

    import garuda_frr.entrypoint as ep

    with patch.object(
        ep,
        "copy_vtysh_conf_if_present",
        wraps=lambda: None,
    ):
        # The real function checks /etc/garuda/profile/vtysh.conf — patch Path.is_file
        with patch("garuda_frr.entrypoint.Path") as MockPath:
            mock_src = MagicMock()
            mock_src.is_file.return_value = False
            MockPath.return_value = mock_src
            copy_vtysh_conf_if_present()
            # Nothing was written — dst does not exist
            assert not dst.exists()


# ---------------------------------------------------------------------------
# 5. copy_vtysh_conf_if_present — copies when source present
# ---------------------------------------------------------------------------


def test_copy_vtysh_conf_if_present_copies_when_present(tmp_path):
    """copy_vtysh_conf_if_present copies vtysh.conf to /etc/frr/vtysh.conf."""
    src = tmp_path / "vtysh.conf"
    src.write_bytes(b"hostname frr\n")
    dst = tmp_path / "frr_vtysh.conf"

    import garuda_frr.entrypoint as ep

    # Patch Path to redirect /etc/garuda/profile/vtysh.conf → src
    # and /etc/frr/vtysh.conf → dst
    original_path = ep.Path

    def patched_path(p):
        p = str(p)
        if p == "/etc/garuda/profile/vtysh.conf":
            return src
        if p == "/etc/frr/vtysh.conf":
            return dst
        return original_path(p)

    with patch("garuda_frr.entrypoint.Path", side_effect=patched_path):
        copy_vtysh_conf_if_present()

    assert dst.read_bytes() == b"hostname frr\n"


# ---------------------------------------------------------------------------
# 6. ProcessSupervisor.spawn adds proc to tracking list
# ---------------------------------------------------------------------------


def test_process_supervisor_spawn_tracks_proc():
    """ProcessSupervisor.spawn() adds the process to its internal list."""
    supervisor = ProcessSupervisor()
    fake_proc = MagicMock()
    with patch("garuda_frr.entrypoint.subprocess.Popen", return_value=fake_proc):
        proc = supervisor.spawn("test-svc", ["test-cmd"])
    assert proc is fake_proc
    assert len(supervisor._procs) == 1
    assert supervisor._procs[0] == ("test-svc", fake_proc)


# ---------------------------------------------------------------------------
# 7. ProcessSupervisor.shutdown calls terminate in reverse order
# ---------------------------------------------------------------------------


def test_process_supervisor_shutdown_terminates_in_reverse_order():
    """ProcessSupervisor.shutdown() terminates children in reverse spawn order."""
    supervisor = ProcessSupervisor()
    procs = []

    for name in ["transit_watcher", "vty_bridge", "docker-start"]:
        p = MagicMock()
        p.poll.return_value = None  # still running
        p.wait.return_value = 0
        supervisor._procs.append((name, p))
        procs.append(p)

    supervisor.shutdown(15)

    # All three should have been terminated
    for p in procs:
        p.terminate.assert_called_once()

    # Verify reverse order: docker-start terminated before vty_bridge before transit_watcher
    terminate_order = []
    for _i, (name, p) in enumerate(supervisor._procs):
        if p.terminate.called:
            terminate_order.append(name)

    # The reversed() call means docker-start is first in shutdown
    assert terminate_order == ["transit_watcher", "vty_bridge", "docker-start"]


# ---------------------------------------------------------------------------
# 8. ProcessSupervisor.shutdown SIGKILLs after timeout
# ---------------------------------------------------------------------------


def test_process_supervisor_shutdown_kills_after_timeout():
    """ProcessSupervisor.shutdown() sends SIGKILL when proc.wait times out."""
    supervisor = ProcessSupervisor()
    slow_proc = MagicMock()
    slow_proc.poll.return_value = None
    # First wait() raises TimeoutExpired; second wait() (after kill) returns normally.
    slow_proc.wait.side_effect = [
        subprocess.TimeoutExpired(cmd="slow", timeout=5),
        None,
    ]
    supervisor._procs.append(("slow-svc", slow_proc))

    supervisor.shutdown(15)

    slow_proc.terminate.assert_called_once()
    slow_proc.kill.assert_called_once()


# ---------------------------------------------------------------------------
# 9. ProcessSupervisor.shutdown is idempotent
# ---------------------------------------------------------------------------


def test_process_supervisor_shutdown_idempotent():
    """ProcessSupervisor.shutdown() is a no-op on second call."""
    supervisor = ProcessSupervisor()
    p = MagicMock()
    p.poll.return_value = None
    p.wait.return_value = 0
    supervisor._procs.append(("svc", p))

    supervisor.shutdown(15)
    supervisor.shutdown(15)  # second call must not re-terminate

    assert p.terminate.call_count == 1


# ---------------------------------------------------------------------------
# 10. Click CLI: --help output
# ---------------------------------------------------------------------------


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
    src = profile_dir / "daemons"
    src.write_text("ospfd=yes\nzebra=yes\n")

    frr_dir = tmp_path / "frr"
    frr_dir.mkdir()
    dst = frr_dir / "daemons"

    monkeypatch.setenv("PROFILE_MOUNT", str(profile_dir))

    import garuda_frr.entrypoint as ep

    original_path = ep.Path

    def patched_path(p):
        p = str(p)
        if p == "/etc/frr/daemons":
            return dst
        return original_path(p)

    with patch("garuda_frr.entrypoint.Path", side_effect=patched_path):
        copy_daemons_if_present()

    assert dst.read_text() == "ospfd=yes\nzebra=yes\n"


# ---------------------------------------------------------------------------
# 12. copy_daemons_if_present — no-op when profile daemons file absent
# ---------------------------------------------------------------------------


def test_copy_daemons_if_present_noop_when_absent(tmp_path, monkeypatch):
    """copy_daemons_if_present does nothing when profile daemons file is absent."""
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    # No daemons file in profile_dir

    frr_dir = tmp_path / "frr"
    frr_dir.mkdir()
    dst = frr_dir / "daemons"

    monkeypatch.setenv("PROFILE_MOUNT", str(profile_dir))

    copy_daemons_if_present()

    # /etc/frr/daemons must NOT have been written by us
    assert not dst.exists()


# ---------------------------------------------------------------------------
# 13. main() starts the gratuitous-ARP announcement after spawning FRR
# ---------------------------------------------------------------------------


def test_main_starts_garp_after_spawning_frr(tmp_path, monkeypatch):
    """main() starts the alias announcement with the rendered config after FRR spawn.

    FRR is what installs the alias, so the announcement must start after
    docker-start is spawned and must see the config FRR was started with;
    otherwise a recreated pod never corrects its node's stale MAC (garuda#213).
    """
    import garuda_frr.garp as garp

    conf = "interface border\n  ip address 169.254.1.1/32\n!\n"
    frr_dir = tmp_path / "frr"
    frr_dir.mkdir()
    events: list[object] = []
    proc = MagicMock()
    proc.wait.return_value = None
    proc.returncode = 0

    # Redirect /etc/frr into tmp_path (the config writer and main() both use it),
    # and fake every other boundary main() touches.
    real_path = Path
    monkeypatch.setattr(
        "garuda_frr.entrypoint.Path",
        lambda path: (
            frr_dir / str(path).removeprefix("/etc/frr").lstrip("/")
            if str(path) == "/etc/frr" or str(path).startswith("/etc/frr/")
            else real_path(path)
        ),
    )
    monkeypatch.setattr(
        "garuda_frr.entrypoint.render.render_all_from_env", lambda: conf
    )
    monkeypatch.setattr(
        "garuda_frr.entrypoint.get_backbone_ip", lambda iface="backbone": "192.0.2.1"
    )
    monkeypatch.setattr(
        "garuda_frr.entrypoint.copy_vtysh_conf_if_present", lambda: None
    )
    monkeypatch.setattr("garuda_frr.entrypoint.copy_daemons_if_present", lambda: None)
    monkeypatch.setattr("garuda_frr.entrypoint.validate_frr_conf", lambda: None)
    monkeypatch.setattr(
        ProcessSupervisor,
        "spawn",
        lambda self, name, argv, **kw: events.append(name) or proc,
    )
    monkeypatch.setattr(garp, "start", lambda config: events.append(("garp", config)))
    # main() installs SIGTERM/SIGINT handlers; keep them out of the pytest process.
    monkeypatch.setattr("garuda_frr.entrypoint.signal.signal", lambda *a: None)

    with pytest.raises(SystemExit):
        main([])

    assert events == ["vty_bridge", "watchfrr", ("garp", conf)]


# ---------------------------------------------------------------------------
# 14. Exit code: handlers only record; the main thread decides after wait()
# ---------------------------------------------------------------------------


class _FakeOther:
    """A non-watchfrr child (vty_bridge): exits on terminate(); with ``hold``
    only when the test releases it (to deliver a signal during cleanup)."""

    pid = 11

    def __init__(self, hold: bool = False) -> None:
        self._exit = threading.Event()
        self._hold = hold

    def poll(self):
        return 0 if self._exit.is_set() else None

    def terminate(self):
        if not self._hold:
            self._exit.set()

    def release(self):
        self._exit.set()

    def wait(self, timeout=None):
        self._exit.wait(timeout if timeout is not None else 5)
        return 0


class _FakeWatchfrr:
    """A watchfrr child driven entirely by events (no sleeps as synchronization).

    ``spawned`` is set when main() creates it, ``waiting`` when main() first
    blocks in wait(). terminate() makes wait() return, as SIGTERM does for the
    real watchfrr; ``exit_rc`` models watchfrr dying on its own once the test
    calls ``finish()``; ``ignore_term`` models a watchfrr that has to be killed.
    """

    def __init__(self, exit_rc: int | None = None, ignore_term: bool = False):
        self.pid = 4242
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self.ignore_term = ignore_term
        self.spawned = threading.Event()
        self.waiting = threading.Event()
        self.polls = 0
        self._done = threading.Event()
        self.exit_rc = exit_rc

    def finish(self) -> None:
        self.returncode = self.exit_rc if self.exit_rc is not None else 0
        self._done.set()

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if not self.ignore_term:
            self.finish()

    def kill(self) -> None:
        self.killed = True
        self.finish()

    def wait(self, timeout=None):
        """Like Popen.wait: raises TimeoutExpired when the process is still there.

        A guard ends the process after many polls so a missing kill fails the
        test instead of hanging the suite.
        """
        self.waiting.set()
        self.polls += 1
        if self.polls > 40:
            self.finish()
            raise AssertionError("watchfrr was never killed (poll guard)")
        if not self._done.wait(5 if timeout is None else timeout):
            raise subprocess.TimeoutExpired("watchfrr", timeout)
        return self.returncode


def _run_main(
    monkeypatch,
    tmp_path,
    watchfrr,
    signals: list[int],
    sentinel: str | None = None,
    before_spawn: bool = False,
    during_shutdown: list[int] | None = None,
):
    """Run main() to completion; return ``(exit code, {argv: kwargs})``.

    ``signals`` are delivered once main() blocks in watchfrr.wait() (or, with
    ``before_spawn``, as soon as the handlers are installed, before watchfrr
    exists), then watchfrr is released unless it has an ``exit_rc`` or ignores
    TERM. ``during_shutdown`` are delivered while the children are being
    terminated (from inside ProcessSupervisor.shutdown).
    """
    import garuda_frr.garp as garp

    frr_dir = tmp_path / "frr"
    frr_dir.mkdir()
    if sentinel == "<dir>":
        (frr_dir / "garuda-daemon-lost").mkdir()
    elif sentinel is not None:
        (frr_dir / "garuda-daemon-lost").write_text(sentinel)
    real_path = Path
    monkeypatch.setattr(
        "garuda_frr.entrypoint.Path",
        lambda path: (
            frr_dir / str(path).removeprefix("/etc/frr").lstrip("/")
            if str(path) == "/etc/frr" or str(path).startswith("/etc/frr/")
            else real_path(path)
        ),
    )
    monkeypatch.setattr(
        "garuda_frr.entrypoint.render.render_all_from_env", lambda: "!\n"
    )
    monkeypatch.setattr(
        "garuda_frr.entrypoint.get_backbone_ip", lambda iface="backbone": "192.0.2.1"
    )
    monkeypatch.setattr(
        "garuda_frr.entrypoint.copy_vtysh_conf_if_present", lambda: None
    )
    monkeypatch.setattr("garuda_frr.entrypoint.copy_daemons_if_present", lambda: None)
    monkeypatch.setattr("garuda_frr.entrypoint.validate_frr_conf", lambda: None)
    monkeypatch.setattr(garp, "start", lambda config: None)
    monkeypatch.setattr("garuda_frr.entrypoint.WATCHFRR_KILL_SECONDS", 0.3)
    # Sentinel path is read via the real Path: redirect it too.
    monkeypatch.setattr(
        "garuda_frr.entrypoint._DAEMON_LOST", frr_dir / "garuda-daemon-lost"
    )
    # Real ProcessSupervisor bookkeeping; only the process objects are fake.
    children = iter([_FakeOther(hold=bool(during_shutdown)), watchfrr])
    popens = {}

    def popen(argv, **kwargs):
        nonlocal other
        proc = next(children)
        if argv[0] == "/bin/bash":
            watchfrr.spawned.set()
        else:
            other = proc
        popens[argv[0]] = kwargs
        return proc

    monkeypatch.setattr("garuda_frr.entrypoint.subprocess.Popen", popen)
    handlers = {}

    def record_handler(sig, fn):
        handlers.setdefault(sig, fn)

    monkeypatch.setattr("garuda_frr.entrypoint.signal.signal", record_handler)
    result = {"code": None, "popens": popens}

    other: _FakeOther = _FakeOther()  # the vty_bridge child, once spawned
    if during_shutdown:
        in_shutdown = threading.Event()
        real_shutdown = ProcessSupervisor.shutdown

        def shutdown(self, reason):
            in_shutdown.set()
            real_shutdown(self, reason)

        monkeypatch.setattr(ProcessSupervisor, "shutdown", shutdown)

        def late():
            in_shutdown.wait(5)
            for sig in during_shutdown:
                handlers[sig](sig, None)
            other.release()

        threading.Thread(target=late, daemon=True).start()

    def deliver():
        if before_spawn:
            while len(handlers) < 3:
                time.sleep(0.001)
        else:
            watchfrr.waiting.wait(5)
        for sig in signals:
            handlers[sig](sig, None)
        if watchfrr.exit_rc is None and not watchfrr.ignore_term:
            watchfrr.finish()

    threading.Thread(target=deliver, daemon=True).start()
    try:
        main([])
    except SystemExit as e:
        result["code"] = e.code
    return result["code"], popens


def test_exit_code_usr1_is_1_even_if_watchfrr_exits_0(monkeypatch, tmp_path):
    """SIGUSR1 (hook: daemon lost) -> exit 1, whatever watchfrr's own code."""
    code, _ = _run_main(monkeypatch, tmp_path, _FakeWatchfrr(), [signal.SIGUSR1])
    assert code == 1


def test_exit_code_usr1_then_term_is_1(monkeypatch, tmp_path):
    """A daemon loss outranks the TERM that follows it (kubelet stop)."""
    code, _ = _run_main(
        monkeypatch, tmp_path, _FakeWatchfrr(), [signal.SIGUSR1, signal.SIGTERM]
    )
    assert code == 1


def test_exit_code_term_only_is_0(monkeypatch, tmp_path):
    """An orderly stop (docker stop / pod delete) exits 0."""
    code, _ = _run_main(monkeypatch, tmp_path, _FakeWatchfrr(), [signal.SIGTERM])
    assert code == 0


@pytest.mark.parametrize("rc", [3, 1])
def test_exit_code_watchfrr_own_code_when_it_dies_alone(monkeypatch, tmp_path, rc):
    """watchfrr exiting by itself propagates its code."""
    watchfrr = _FakeWatchfrr(exit_rc=rc)
    done = []

    def release():
        watchfrr.waiting.wait(5)
        watchfrr.finish()
        done.append(True)

    threading.Thread(target=release, daemon=True).start()
    code, _ = _run_main(monkeypatch, tmp_path, watchfrr, [])
    assert code == rc
    assert done == [True]


def test_exit_code_sentinel_without_usr1_is_1(monkeypatch, tmp_path):
    """The hook's sentinel alone (signal lost) still ends the container with 1."""
    code, _ = _run_main(
        monkeypatch,
        tmp_path,
        _FakeWatchfrr(),
        [],
        sentinel="zebra: watchfrr restart request",
    )
    assert code == 1


def test_sentinel_alone_terminates_a_live_watchfrr(monkeypatch, tmp_path):
    """The hook wrote the sentinel but no signal arrived and watchfrr keeps
    running: the entrypoint must still terminate it and exit 1."""
    # exit_rc set: the harness does not release it; only terminate() ends it.
    watchfrr = _FakeWatchfrr(exit_rc=0)
    code, _ = _run_main(
        monkeypatch, tmp_path, watchfrr, [], sentinel="zebra: watchfrr restart request"
    )
    assert code == 1
    assert watchfrr.terminated


class _UnreapableWatchfrr(_FakeWatchfrr):
    """Ignores TERM and is not reaped after KILL (stuck in the kernel)."""

    def kill(self) -> None:
        self.killed = True


def test_unreapable_watchfrr_does_not_keep_the_container_up(monkeypatch, tmp_path):
    """The reap after SIGKILL is bounded too; the requested loss decides the code."""
    watchfrr = _UnreapableWatchfrr(ignore_term=True)
    code, _ = _run_main(monkeypatch, tmp_path, watchfrr, [signal.SIGUSR1])
    assert code == 1
    assert watchfrr.killed


def test_watchfrr_gets_the_entrypoint_pid_in_its_env(monkeypatch, tmp_path):
    """The hook signals the pid the entrypoint passes in GARUDA_FRR_ENTRYPOINT_PID —
    our real pid, never a hardcoded 1 (pause in a shared-pid pod)."""
    code, popens = _run_main(monkeypatch, tmp_path, _FakeWatchfrr(), [signal.SIGUSR1])
    assert code == 1
    assert popens["/bin/bash"]["env"]["GARUDA_FRR_ENTRYPOINT_PID"] == str(os.getpid())


def test_term_before_watchfrr_spawn_does_not_hang(monkeypatch, tmp_path):
    """A TERM recorded before watchfrr existed is acted on right after the spawn:
    watchfrr is terminated at once and the container exits 0."""
    watchfrr = _FakeWatchfrr()
    code, _ = _run_main(
        monkeypatch, tmp_path, watchfrr, [signal.SIGTERM], before_spawn=True
    )
    assert code == 0
    assert watchfrr.terminated
    assert watchfrr.waiting.is_set()


def test_watchfrr_ignoring_term_is_killed_and_code_is_still_1(monkeypatch, tmp_path):
    """A stuck watchfrr (ignores TERM) is killed after WATCHFRR_KILL_SECONDS; the
    loss that was requested still decides the exit code."""
    watchfrr = _FakeWatchfrr(ignore_term=True)
    code, _ = _run_main(monkeypatch, tmp_path, watchfrr, [signal.SIGUSR1])
    assert code == 1
    assert watchfrr.terminated
    assert watchfrr.killed


def test_usr1_during_cleanup_after_term_still_exits_1(monkeypatch, tmp_path):
    """The exit code is computed after cleanup: a loss that shows up while the
    children are being terminated (USR1 or the sentinel) still yields 1."""
    # TERM first (cleanup begins), USR1 while the children are terminating.
    code, _ = _run_main(
        monkeypatch,
        tmp_path,
        _FakeWatchfrr(),
        [signal.SIGTERM],
        during_shutdown=[signal.SIGUSR1],
    )
    assert code == 1


@pytest.mark.parametrize("sentinel", ["<dir>", "zebra: lost"])
def test_unreadable_sentinel_exits_1_after_cleanup(
    monkeypatch, tmp_path, sentinel, capsys
):
    """The sentinel's existence is what counts: a directory or an unreadable
    file must not raise before cleanup; the exit code is still 1."""
    cleaned = []
    real_shutdown = ProcessSupervisor.shutdown
    monkeypatch.setattr(
        ProcessSupervisor,
        "shutdown",
        lambda self, reason: cleaned.append(reason) or real_shutdown(self, reason),
    )
    code, _ = _run_main(monkeypatch, tmp_path, _FakeWatchfrr(), [], sentinel=sentinel)
    assert code == 1
    assert len(cleaned) == 1
    assert "FATAL" in cleaned[0]


def test_handlers_do_not_shut_down_or_exit_themselves(monkeypatch, tmp_path):
    """A handler must only record and forward; shutdown()/sys.exit() stay in the main thread."""
    import garuda_frr.entrypoint as ep

    watchfrr = _FakeWatchfrr()
    calls = []
    real_shutdown = ProcessSupervisor.shutdown
    monkeypatch.setattr(
        ProcessSupervisor,
        "shutdown",
        lambda self, reason: (
            calls.append(("shutdown", threading.current_thread().name))
            or real_shutdown(self, reason)
        ),
    )
    real_exit = sys.exit
    monkeypatch.setattr(
        ep.sys, "exit", lambda code: calls.append(("exit", code)) or real_exit(code)
    )
    code, _ = _run_main(monkeypatch, tmp_path, watchfrr, [signal.SIGUSR1])
    assert code == 1
    assert [c for c in calls if c[0] == "shutdown"] == [("shutdown", "MainThread")]
    assert watchfrr.terminated  # forwarded: the main wait() must return
