# Fixtures

Recorded from `quay.io/frrouting/frr:10.7.1` (via the garuda-frr-sidecar image
built from this repository). The schemas are FRR's; do not edit them by hand.

`ospf_route.json` and `rib.json` were recorded on 2026-12-24: two sidecars on
a docker bridge network `10.200.0.0/24`, router ids `10.200.0.11` and
`10.200.0.12`, each redistributing six `/32` addresses on `lo`
(`10.201.0.0/31`, `10.201.1.0/31`); the view of the first sidecar.

The `*_two_area.json` files were recorded on 2026-12-25 from the lifecycle
redesign's image: R1 (`10.255.0.1`, area 0, `172.30.250.0/24`), R2
(`10.255.0.2`, ABR to area 1 on `172.30.251.0/24`) and R3 (`10.255.0.3`,
area 1, passive `dummy0` `10.203.0.0/24`, `redistribute static` of
`10.204.0.0/24`); the view of R1.

| File | Command | Content |
|---|---|---|
| `ospf_route.json` | `show ip ospf route json` | 1 network route, 1 router entry (`routeType "R "`, keyed by router id), 6 external `N E2` routes |
| `rib.json` | `show ip route json` | 14 prefixes; connected/local for own addresses, `ospf` selected+installed for the peer's 6 |
| `ospf_route_two_area.json` | `show ip ospf route json` | 1 `N`, 2 `N IA`, 1 `N E2`; router entries for the ABR and for the inter-area ASBR (`"IA": true`) |
| `rib_two_area.json` | `show ip route json` | the 3 OSPF prefixes selected+installed, connected/local for own addresses |

A route zebra did not select carries no `selected` key (only `installed`), as
in the `local` entries here. Tests derive the incident shape (ospfd 12 routes,
zebra 3) by removing prefixes from these recordings; see `test_liveness.py` and
`test_probes.py`.
