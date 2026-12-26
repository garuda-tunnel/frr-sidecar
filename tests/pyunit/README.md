# FRR unit tests

Tests exercise the packaged runtime in `image/src/garuda_frr`, including
rendered OSPF configuration, the FRR lifecycle, alias announcements and
transit route changes. The HTTP tests cover the separate command bridge and
the probe endpoints, whose ospfd/zebra comparison runs against recorded FRR
JSON in [fixtures/](fixtures/README.md). They do not prove kernel capabilities or live OSPF convergence; the
gratuitous ARP tests replace `ip` and `arping` with fakes, so the emitted
packet and neighbour update are verified on the stand, not here.
`test_watchfrr_restart.py` runs the real restart hook
(`image/watchfrr-restart.sh`) with a `kill` stub first in `PATH`.
`test_entrypoint.py` runs the startup steps through real bash against a stub
`frrcommon.sh` and drives `main()` with fake children and real signals. The
end tests start fake daemons (detached Python processes) and record every
kill, wait and pidfd call, so a signal or wait on a daemon fails them. The
startup budget ends the process with `os._exit`, so its tests run `main()` in
a child, [_budget_child.py](_budget_child.py), with a 2 s budget.
`test_probes.py` drives the probe handlers against a stubbed vtysh that
records each command and the time left of the request deadline.

From the repository root, install `./image` plus `pytest` (not declared in
`image/pyproject.toml`) into an isolated environment, then run:

```sh
pytest -c image/pyproject.toml tests/pyunit/ -v
```

The pytest configuration supplies the package source path. Test descriptions
should explain the protected behavior and its consequence; short tests may
use a concise docstring without repeating their assertions. Follow the
[organization testing rules](https://github.com/GFN-CIS/coding-agent-public-rules/tree/main/gfn-testing).
