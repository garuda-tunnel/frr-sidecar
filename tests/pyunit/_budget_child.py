"""Child process for the startup budget tests in test_entrypoint.py.

The budget timer ends the process with ``os._exit``, which would end the test
runner too, so ``main`` runs here. Usage: ``_budget_child.py SCENARIO DIR``.
The budget is ``BUDGET`` seconds; every boundary but the scenario's step is
faked. Before ``main`` the child writes its ``time.monotonic()`` (one clock
for all processes on Linux) to ``DIR/start``.

Scenarios:
- ``fifo``: rendering reads the intent file, a FIFO nobody writes (blocking
  I/O on the main thread that no step poll reaches);
- ``subprocess``: the backbone address lookup runs an ``ip`` that never exits
  (its pid in ``DIR/ip.pid``);
- ``in-time``: startup ends 0.5 s before the deadline; supervision then runs
  past the deadline and the child sends itself SIGTERM at twice the budget;
- ``broken-stderr``: the backbone address lookup points stderr (fd 2) at a
  pipe with no reader, so every write raises ``BrokenPipeError``, and blocks;
- ``failing-message``: the backbone address lookup makes the termination
  message writer raise ``RuntimeError``, and blocks.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import garuda_frr.entrypoint as ep
from garuda_frr import liveness

BUDGET = 2

scenario, work = sys.argv[1], Path(sys.argv[2])
liveness.STARTUP_SECONDS = BUDGET
ep._TERMINATION_LOG = work / "termination-log"
ep._DAEMON_LOST = work / "garuda-daemon-lost"
ep._FRR_CONF = work / "frr.conf"
ep._FRR_CONF.write_text("router ospf\n")
ep.probes.start = lambda: None
ep.garp.start = lambda _conf: None
ep.spawn = lambda _name, _argv, env=None: _Watchfrr()  # type: ignore[assignment]
start = time.monotonic()


def _address(_steps: ep.Steps, iface: str = "backbone") -> str:
    return "192.0.2.1"


class _Watchfrr:
    """watchfrr that keeps running; sends SIGTERM to the child at twice the budget."""

    def poll(self) -> int | None:
        return None

    def wait(self, timeout: float | None = None) -> int:
        time.sleep(timeout or 0)
        if time.monotonic() > start + 2 * BUDGET:
            os.kill(os.getpid(), signal.SIGTERM)
        raise subprocess.TimeoutExpired("watchfrr", timeout or 0)


args = ["--skip-render"]
if scenario == "fifo":
    os.mkfifo(work / "annotations")
    os.environ["INTENT_MOUNT"] = str(work)
    ep.get_backbone_ip = _address
    args = []
elif scenario == "subprocess":
    fake = work / "ip"
    fake.write_text(f"#!/bin/sh\necho $$ > {work / 'ip.pid'}\nexec sleep 30\n")
    fake.chmod(0o755)
    os.environ["PATH"] = f"{work}{os.pathsep}{os.environ['PATH']}"
elif scenario in {"broken-stderr", "failing-message"}:

    def _fail_writer(_message: str) -> None:
        raise RuntimeError(scenario)

    def _blocked_address(_steps: ep.Steps, iface: str = "backbone") -> str:
        if scenario == "broken-stderr":
            read_end, write_end = os.pipe()
            os.close(read_end)
            os.dup2(write_end, sys.stderr.fileno())
        else:
            ep.write_termination_message = _fail_writer
        time.sleep(30)
        return "192.0.2.1"

    ep.get_backbone_ip = _blocked_address
else:
    ep.get_backbone_ip = _address

    def _start_frr(_steps: ep.Steps) -> list[str]:
        time.sleep(max(0.0, start + BUDGET - 0.5 - time.monotonic()))
        return ["zebra"]

    ep.start_frr = _start_frr

(work / "start").write_text(repr(start))
ep.main(args)
