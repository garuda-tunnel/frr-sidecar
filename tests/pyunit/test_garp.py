"""Unit tests for garuda_frr.garp — gratuitous ARP for FRR-installed addresses.

Covers:
  1. parse_configured_addresses() finds ``ip address`` lines under ``interface``.
  2. parse_configured_addresses() ignores OSPF-only stanzas, IPv6 and other blocks.
  3. announce_addresses() announces each alias as soon as it appears.
  4. announce_addresses() shares one bound: an alias that never appears does not
     delay the others and is logged when the bound passes.
  5. announce_addresses() isolates failures per pair (arping non-zero, ``OSError``,
     ``TimeoutExpired``); nothing raises out of the thread.
  6. start() runs the announcement on a daemon thread.

The subprocess boundary (``ip`` and ``busybox arping``) is replaced by fakes and
time by a fake clock; the real packet and the kernel neighbour update are
verified on the stand (garuda#213), not here.
"""

from __future__ import annotations

import subprocess
import threading

import pytest

from garuda_frr import garp

SAMPLE_CONF = """\
frr defaults traditional
!
interface backbone
  ip ospf area 0.0.0.0
  ip ospf hello-interval 5
!
interface dummy0
  ip ospf area 0.0.0.0
  ip ospf passive
!
interface border
  ip address 169.254.1.1/32
!
router ospf
  ospf router-id 10.0.0.1
  ip ospf area 0.0.0.0
!
interface lan2
  ipv6 address fd00::1/64
  ip address 10.2.0.1/24
!
"""


# ---------------------------------------------------------------------------
# 1-2. Alias discovery from the rendered config
# ---------------------------------------------------------------------------


def test_parse_finds_ip_address_under_interface():
    """Every ``ip address`` under an ``interface`` stanza is an address FRR installs.

    These are the aliases the sidecar asks FRR to add; missing one leaves a
    recreated pod's neighbours on the old MAC for that address.
    """
    assert garp.parse_configured_addresses(SAMPLE_CONF) == [
        ("border", "169.254.1.1"),
        ("lan2", "10.2.0.1"),
    ]


def test_parse_ignores_non_address_and_non_interface_commands():
    """OSPF-only stanzas, IPv6 and non-interface blocks never yield an announcement.

    ``ip ospf area`` contains the word ``ip`` but is not an address; announcing
    a wrong address on ``backbone`` would disturb the CNI-managed neighbour entry.
    """
    conf = """\
router ospf
  ip address 10.9.9.9/32
!
interface backbone
  ip ospf area 0.0.0.0
  ipv6 address fd00::1/64
!
"""
    assert garp.parse_configured_addresses(conf) == []


def test_parse_deduplicates_repeated_interface_stanza():
    """The same address declared twice (two snippets) is announced once."""
    conf = "interface border\n  ip address 169.254.1.1/32\n!\ninterface border\n  ip address 169.254.1.1\n"
    assert garp.parse_configured_addresses(conf) == [("border", "169.254.1.1")]


# ---------------------------------------------------------------------------
# Fakes: kernel, command runner, clock, stderr log
# ---------------------------------------------------------------------------


class FakeKernel:
    """Stands in for ``ip -o -4 addr show`` and ``busybox arping``.

    ``appear_on_check`` maps a pair to the 1-based count of ``ip`` checks of
    that interface on which zebra installs it, modelling an address that
    appears some polls after FRR starts. ``fail_ip`` / ``fail_arping`` map a
    pair to an exception the fake raises instead.
    """

    def __init__(
        self,
        appear_on_check: dict,
        fail_ip: dict | None = None,
        fail_arping: dict | None = None,
    ) -> None:
        self.appear_on_check = appear_on_check
        self.fail_ip = fail_ip or {}
        self.fail_arping = fail_arping or {}
        self.checks: dict[str, int] = {}
        self.calls: list[tuple[str, tuple[str, str]]] = []

    def addresses_on_iface(self, iface: str) -> set[str]:
        pair = next(
            (p for p in (*self.appear_on_check, *self.fail_ip) if p[0] == iface), None
        )
        if pair in self.fail_ip:
            raise self.fail_ip[pair]
        count = self.checks[iface] = self.checks.get(iface, 0) + 1
        if pair is not None and self.appear_on_check.get(pair, 10**9) <= count:
            return {pair[1]}
        return set()

    def run(self, argv: list[str], **_kwargs) -> subprocess.CompletedProcess:
        pair = (argv[4], argv[6])
        self.calls.append(("arping", pair))
        if pair in self.fail_arping:
            raise self.fail_arping[pair]
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


class FakeClock:
    """Deterministic clock/sleep pair: sleep advances time without waiting."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def fake(monkeypatch):
    """Fake kernel + clock, a 3 s bound, and capture of the entrypoint-style log lines."""
    clock = FakeClock()
    kernel = FakeKernel({})
    kernel.clock = clock
    monkeypatch.setattr(garp, "addresses_on_iface", kernel.addresses_on_iface)
    monkeypatch.setattr(garp, "WAIT_SECONDS", 3.0)
    logs: list[str] = []
    monkeypatch.setattr(garp, "_log", logs.append)
    kernel.logs = logs
    return kernel


def announce(kernel: FakeKernel, pairs: list[tuple[str, str]]) -> None:
    garp.announce_addresses(
        pairs, run=kernel.run, clock=kernel.clock.monotonic, sleep=kernel.clock.sleep
    )


# ---------------------------------------------------------------------------
# 3. Announce as soon as it appears
# ---------------------------------------------------------------------------


def test_announce_each_alias_as_soon_as_it_appears(fake):
    """Each alias is announced on the poll that first sees it, and only then.

    A gratuitous ARP sent before zebra installs the address fails to bind and
    the node keeps the dead pod's MAC; this is the garuda#213 startup race.
    """
    fake.appear_on_check = {("border", "169.254.1.1"): 1, ("lan2", "10.2.0.1"): 3}
    announce(
        fake,
        [("border", "169.254.1.1"), ("lan2", "10.2.0.1")],
    )
    assert fake.calls == [
        ("arping", ("border", "169.254.1.1")),  # cycle 1 (t=0)
        ("arping", ("lan2", "10.2.0.1")),  # cycle 3 (t=2), not before
    ]
    assert fake.clock.now == pytest.approx(2.0)
    assert fake.logs == [
        "garp: announced 169.254.1.1 on border",
        "garp: announced 10.2.0.1 on lan2",
    ]


# ---------------------------------------------------------------------------
# 4. Shared bound
# ---------------------------------------------------------------------------


def test_missing_alias_does_not_delay_the_others(fake):
    """An alias that never appears is logged at the bound; the others are not held back.

    The alias is optional per interface; one broken interface must not keep a
    healthy LAN's announcement waiting for the whole bound.
    """
    fake.appear_on_check = {("border", "169.254.1.1"): 2}
    announce(fake, [("border", "169.254.1.1"), ("nosuch", "169.254.9.9")])
    assert fake.calls == [("arping", ("border", "169.254.1.1"))]
    assert fake.clock.now == pytest.approx(3.0)  # bound, not 2 x bound
    assert fake.logs == [
        "garp: announced 169.254.1.1 on border",
        "garp: 169.254.9.9/nosuch never appeared within 3s; not announced",
    ]


def test_first_alias_is_announced_while_another_is_still_missing(fake):
    """The first alias goes out on its first poll; the bound only holds the missing one.

    Record the fake time at each arping: it must be 0 s, not the end of the
    shared bound that the never-appearing alias runs to.
    """
    fake.appear_on_check = {("border", "169.254.1.1"): 1}
    arping_times: list[float] = []

    def run(argv, **kwargs):
        arping_times.append(fake.clock.now)
        return fake.run(argv, **kwargs)

    garp.announce_addresses(
        [("border", "169.254.1.1"), ("nosuch", "169.254.9.9")],
        run=run,
        clock=fake.clock.monotonic,
        sleep=fake.clock.sleep,
    )
    assert arping_times == [0.0]
    assert fake.clock.now == pytest.approx(3.0)


# ---------------------------------------------------------------------------
# 5. Per-pair failure isolation
# ---------------------------------------------------------------------------


def test_arping_failure_does_not_skip_remaining_pairs(fake):
    """A failing arping (non-zero exit) is logged and the remaining aliases still go out.

    arping exits non-zero when the interface vanished or the address is not
    bindable; raising here would kill the thread and skip the rest.
    """
    fake.appear_on_check = {("border", "169.254.1.1"): 1, ("lan2", "10.2.0.1"): 1}
    real_run = fake.run

    def run(argv, **kwargs):
        if argv[4] == "border":
            fake.calls.append(("arping", ("border", "169.254.1.1")))
            return subprocess.CompletedProcess(argv, 2, stdout="", stderr="")
        return real_run(argv, **kwargs)

    garp.announce_addresses(
        [("border", "169.254.1.1"), ("lan2", "10.2.0.1")],
        run=run,
        clock=fake.clock.monotonic,
        sleep=fake.clock.sleep,
    )
    assert fake.logs == [
        "garp: arping failed for 169.254.1.1 on border",
        "garp: announced 10.2.0.1 on lan2",
    ]


@pytest.mark.parametrize(
    "exc",
    [
        OSError("ip: cannot open netlink socket"),
        subprocess.TimeoutExpired(cmd="ip", timeout=5),
    ],
)
def test_ip_failure_is_logged_and_does_not_skip_remaining_pairs(fake, exc):
    """An ``ip`` error/timeout for one pair is logged; the other pair is still announced.

    Every pair is handled independently inside the thread: an uncaught exception
    would be printed and silently end the announcement for every remaining alias.
    """
    fake.appear_on_check = {("lan2", "10.2.0.1"): 1}
    fake.fail_ip = {("border", "169.254.1.1"): exc}
    announce(fake, [("border", "169.254.1.1"), ("lan2", "10.2.0.1")])
    assert fake.calls == [("arping", ("lan2", "10.2.0.1"))]
    assert fake.logs[0].startswith("garp: 169.254.1.1/border: ")
    assert "announced 10.2.0.1 on lan2" in fake.logs[1]


def test_arping_exception_does_not_skip_remaining_pairs(fake):
    """An ``arping`` that raises (e.g. ``TimeoutExpired``) is logged; the rest still go out."""
    fake.appear_on_check = {("border", "169.254.1.1"): 1, ("lan2", "10.2.0.1"): 1}
    fake.fail_arping = {
        ("border", "169.254.1.1"): subprocess.TimeoutExpired("arping", 9)
    }
    announce(fake, [("border", "169.254.1.1"), ("lan2", "10.2.0.1")])
    assert ("arping", ("lan2", "10.2.0.1")) in fake.calls
    assert fake.logs[0].startswith("garp: 169.254.1.1/border: ")
    assert "announced 10.2.0.1 on lan2" in fake.logs[1]


def test_nothing_raises_out_of_the_thread(fake):
    """Every configured pair failing never propagates: the thread has no caller to raise to."""
    fake.appear_on_check = {}
    fake.fail_ip = {("border", "169.254.1.1"): OSError("boom")}
    fake.fail_arping = {("lan2", "10.2.0.1"): subprocess.TimeoutExpired("arping", 9)}
    fake.appear_on_check = {("lan2", "10.2.0.1"): 1}
    announce(fake, [("border", "169.254.1.1"), ("lan2", "10.2.0.1")])
    assert len(fake.logs) == 2


# ---------------------------------------------------------------------------
# 6. start() runs on a daemon thread
# ---------------------------------------------------------------------------


def test_start_runs_announcement_on_daemon_thread(monkeypatch):
    """start() returns a daemon thread, so the announcement never blocks FRR start or signals."""
    seen = {}
    done = threading.Event()

    def fake_announce(pairs):
        seen["pairs"] = pairs
        done.set()

    monkeypatch.setattr(garp, "announce_addresses", fake_announce)
    thread = garp.start("interface border\n  ip address 169.254.1.1/32\n!\n")

    assert done.wait(2)
    assert thread.daemon
    assert seen["pairs"] == [("border", "169.254.1.1")]
