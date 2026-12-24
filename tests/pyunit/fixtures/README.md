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

A route zebra did not select carries no `selected` key (only `installed`), as
in the `local` entries here. Tests derive the incident shape (ospfd 12 routes,
zebra 3) by combining these recordings; see `test_liveness.py`.
