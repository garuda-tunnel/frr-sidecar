# Fixtures

Recorded from `quay.io/frrouting/frr:10.7.1` (via the garuda-frr-sidecar image
built from this repository) on 2026-12-24: two sidecars on a docker bridge
network `10.200.0.0/24`, router ids `10.200.0.11` and `10.200.0.12`, each
redistributing six `/32` addresses on `lo` (`10.201.0.0/31`, `10.201.1.0/31`).
This file captured the view of the first sidecar. The schemas are FRR's; do not
edit them by hand.

| File | Command | Content |
|---|---|---|
| `ospf_route.json` | `show ip ospf route json` | 1 network route, 1 router entry (`routeType "R "`, keyed by router id), 6 external `N E2` routes |
| `rib.json` | `show ip route json` | 14 prefixes; connected/local for own addresses, `ospf` selected+installed for the peer's 6 |
| `show_watchfrr_starting.txt` | `show watchfrr` | recorded 2026-12-25 during container startup: the initial `restart all` still running (`    global restart running, pid N`), all four daemons `Down` |
| `show_watchfrr_all_up_restarting.txt` | `show watchfrr` | recorded 2026-12-25 from the slow-start scenario at the cut-over: every daemon `Up` but staticd's `      restart running, pid N` still reported; must not mark startup complete |
| `show_watchfrr_all_up.txt` | `show watchfrr` | recorded 2026-12-25 from the same image after startup: every daemon `Up`, no restart line |

`show watchfrr` has no JSON form in 10.7.1 (`show watchfrr json` is an unknown
command); its daemon lines are `  <name padded to 20> <state>` with state one
of Init, Down, Connecting, Up, Unresponsive, optionally followed by
`/Ignoring Timeout` (`watchfrr_status` in `watchfrr/watchfrr.c`), plus
restart-in-progress lines: `    global restart running, pid N` (indent 4, the
initial `restart all`) and per daemon `      restart running, pid N` /
`      restarting in N seconds` (indent 6, printed after the daemon lines).
The parser and the startup marker are tested against these three recordings
in `test_liveness.py`; a restart in progress keeps the marker absent.

A route zebra did not select carries no `selected` key (only `installed`), as
in the `local` entries here. Tests derive the incident shape (ospfd 12 routes,
zebra 3) by combining these recordings; see `test_liveness.py`.
