# FRR unit tests

Tests exercise the packaged runtime in `image/src/garuda_frr`, including
rendered OSPF configuration, supervisor shutdown, alias announcements and
transit route changes. The HTTP tests cover the separate command and readiness
endpoints and the cached liveness verdict, which runs against recorded FRR JSON
in [fixtures/](fixtures/README.md). They do not prove kernel capabilities or live OSPF convergence; the
gratuitous ARP tests replace `ip` and `arping` with fakes, so the emitted
packet and neighbour update are verified on the stand, not here.
`test_watchfrr_restart.py` runs the real restart hook (`image/watchfrr-restart.sh`)
against a temporary FRR tree with stubbed `watchfrr.sh` and `kill`: before
the `garuda-all-up` marker a restart request gets upstream's in-place restart,
after it the sentinel and the signal; the
entrypoint tests drive `main()` with event-driven fake children (no sleeps as
synchronization) and a fake clock for the liveness hang, staleness and startup
rules. `conftest.py` points `liveness.ALL_UP_MARKER` at a tmp file and creates
it for every test, so the startup rule stays out of tests written before it;
the startup tests unlink it.

The FRR configuration parser used by tests is local to this directory:
[_frr_config_parser.py](_frr_config_parser.py).

From the repository root, install `./image` plus `pytest` and `ciscoconfparse2`
(not declared in `image/pyproject.toml`) into an isolated environment, then run:

```sh
pytest -c image/pyproject.toml tests/pyunit/ -v
```

The pytest configuration supplies the package source path. Test descriptions
should explain the protected behavior and its consequence; short tests may
use a concise docstring without repeating their assertions. Follow the
[organization testing rules](https://github.com/GFN-CIS/coding-agent-public-rules/tree/main/gfn-testing).
