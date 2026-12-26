"""Gratuitous ARP announcements for addresses FRR installs on interfaces.

After a border-router pod is recreated the node keeps the previous pod's MAC
for the configured border alias (for example ``169.254.1.1/32``) and sends its
replies and unicast ARP probes to that dead MAC, so the LAN return path is
lost until the neighbour entry ages out. The kernel only announces the CNI
addresses; an address zebra adds later gets no gratuitous ARP. Once the
address is present on its interface, one announcement from the new pod
corrects the node immediately (garuda#213).

Addresses are discovered from the rendered FRR config: every ``ip address
A.B.C.D[/N]`` line under an ``interface X`` stanza. Those are exactly the
addresses this sidecar asks FRR to add; the CNI/IPAM address of ``backbone``
is not configured in frr.conf and is therefore not announced. OSPF-only
stanzas such as ``dummy0`` carry no ``ip address`` and are skipped as well.
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from collections.abc import Callable

import click

# Bounded wait for zebra to install the configured addresses. FRR applies them
# within a few seconds of start; the bound only caps the pathological case.
WAIT_SECONDS = 60.0
_POLL_SECONDS = 1.0
# One announcement per second, three in total, matches the sequence validated
# on the stand in garuda#213.
ARPING_COUNT = 3
ARPING_TIMEOUT = 4

_INTERFACE_RE = re.compile(r"^interface (\S+)$")
_IP_ADDRESS_RE = re.compile(r"^\s+ip address (\d{1,3}(?:\.\d{1,3}){3})(?:/\d{1,2})?\s*$")


def _log(message: str) -> None:
    """Write one line to stderr like the entrypoint's own ``frr-sidecar:`` lines.

    The entrypoint process configures no logging, so a module logger would be
    swallowed by the default last-resort handler; click.echo is what the rest
    of the entrypoint already uses.
    """
    click.echo(f"frr-sidecar: {message}", err=True)


def parse_configured_addresses(config: str) -> list[tuple[str, str]]:
    """Return ``(interface, address)`` pairs for every ``ip address`` under ``interface``.

    FRR syntax is indentation-based: an ``ip address`` line belongs to the
    nearest preceding ``interface`` line at column 0. Any other column-0 line
    (``router ospf``, ``address-family`` ...) closes the stanza, so
    same-named sub-commands elsewhere are never picked up. Only IPv4 is
    announced; IPv6 uses NDP and is ignored.
    """
    pairs: list[tuple[str, str]] = []
    iface: str | None = None
    for line in config.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("!"):
            continue
        if not line[0].isspace():
            match = _INTERFACE_RE.match(stripped)
            iface = match.group(1) if match else None
            continue
        match = _IP_ADDRESS_RE.match(line)
        if match and iface is not None and (iface, match.group(1)) not in pairs:
            pairs.append((iface, match.group(1)))
    return pairs


def addresses_on_iface(iface: str) -> set[str]:
    """Return the IPv4 addresses currently installed on ``iface`` (empty if absent)."""
    result = subprocess.run(
        ["ip", "-o", "-4", "addr", "show", "dev", iface],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    return set(re.findall(r"\binet (\d{1,3}(?:\.\d{1,3}){3})/", result.stdout))


def send_gratuitous_arp(
    iface: str, address: str, run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run
) -> bool:
    """Announce ``address`` on ``iface`` with BusyBox arping; True when it exited 0.

    ``-U`` sends an unsolicited (gratuitous) ARP request for ``address`` with
    ``address`` as sender, which makes neighbours replace a cached MAC for it.
    Non-zero exit (interface missing, source address not bindable) is
    reported to the caller, not raised.
    """
    result = run(
        [
            "busybox",
            "arping",
            "-U",
            "-I",
            iface,
            "-s",
            address,
            "-c",
            str(ARPING_COUNT),
            "-w",
            str(ARPING_TIMEOUT),
            address,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=ARPING_TIMEOUT + 5,
    )
    return result.returncode == 0


def announce_addresses(
    pairs: list[tuple[str, str]],
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Announce each pair as soon as it appears on its interface; log, never raise.

    Runs on a daemon thread so it never blocks FRR start or signal handling.
    Every pair shares one deadline: an address that never appears is logged
    when the bound passes and does not delay the others, which are announced
    the moment the kernel reports them. Each pair is handled independently,
    so a failing ``ip``/``arping`` call for one (non-zero exit, ``OSError``,
    ``TimeoutExpired``) is logged and the remaining pairs still get announced.
    """
    deadline = clock() + WAIT_SECONDS
    pending = list(pairs)
    while pending:
        for pair in pending[:]:
            iface, address = pair
            try:
                if address not in addresses_on_iface(iface):
                    continue
                if send_gratuitous_arp(iface, address, run=run):
                    _log(f"garp: announced {address} on {iface}")
                else:
                    _log(f"garp: arping failed for {address} on {iface}")
            except (OSError, subprocess.TimeoutExpired) as exc:
                _log(f"garp: {address}/{iface}: {exc}")
            pending.remove(pair)
        if not pending or clock() >= deadline:
            break
        sleep(_POLL_SECONDS)
    for iface, address in pending:
        _log(f"garp: {address}/{iface} never appeared within {int(WAIT_SECONDS)}s; not announced")


def start(config: str) -> threading.Thread:
    """Start a daemon thread announcing the addresses configured in ``config``."""
    thread = threading.Thread(
        target=announce_addresses, args=(parse_configured_addresses(config),), name="garp"
    )
    thread.daemon = True
    thread.start()
    return thread
