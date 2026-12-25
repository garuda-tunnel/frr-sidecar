# FRR sidecar runtime

[Dockerfile](Dockerfile) installs `garuda_frr` from [src/](src/garuda_frr)
using [pyproject.toml](pyproject.toml). Its entrypoint is
`garuda-frr-entrypoint`. The standalone Python files directly under `image/`
are not copied into the image.

## Startup and rendering

[entrypoint.py](src/garuda_frr/entrypoint.py) resolves the `backbone` address,
renders `/etc/frr/frr.conf` and validates it with `vtysh -CC`. It copies
`daemons` from the profile mount when present, then starts the HTTP bridge
and FRR supervisor. `PBR_TRANSIT_TAG` additionally enables the transit watcher.
Missing backbone data or invalid FRR configuration fails startup.

[render.py](src/garuda_frr/render.py) reads a profile template from
`PROFILE_MOUNT/frr.conf.tmpl` (default `/etc/garuda/profile`). Non-empty intent
annotations from `INTENT_MOUNT/annotations` (default `/etc/garuda/intent`)
override environment values. Passive interfaces are excluded from the active
interface list. `EXTRA_MOUNT` snippets extend the rendered configuration;
`frr-mode=raw` requires `RAW_MOUNT/frr.conf` and bypasses template rendering.
See the renderer's module documentation for the supported fields and paths.

SIGTERM and SIGINT terminate managed child processes in reverse spawn order
and exit successfully. Unexpected FRR supervisor exit propagates its exit
status after child cleanup.

## Fail fast: any restart request after startup ends the container

The entrypoint runs `watchfrr` itself with the restart hook
[watchfrr-restart.sh](watchfrr-restart.sh) instead of the image's
`docker-start`. watchfrr calls the hook once to start FRR and again whenever a
daemon goes down or stops answering its pings. An in-place restart left the
container half dead in production: after a zebra crash the new mgmtd, ospfd
and staticd could not lock their pid files while the old ones kept running,
ospfd held 12 routes, zebra installed 3, and the pod stayed Ready
(garuda/frr-sidecar#26). Restarting a hung zebra alone reproduces exactly
that state (new zebra, old ospfd), and a container restart costs the same
disruption and is always clean. So the hook has three outcomes:

- the first call, named `all`, claims startup with an exclusive create
  (`garuda-started`) and runs upstream's `watchfrr.sh restart all`; a call with
  any other name never starts FRR, claim or not;
- a later call while startup is not complete (no `garuda-all-up` yet) runs
  upstream's in-place restart, `watchfrr.sh restart <name>`, with the name
  watchfrr asked for: this is what watchfrr itself asks for while the daemons
  come up, about 5 s after the container starts on a slow node. Ending the
  container there was a startup race that could loop into CrashLoopBackOff;
- a later call once startup is complete, whatever the daemon name or the
  reason (dead or unresponsive), writes `garuda-daemon-lost`, logs, and sends
  `SIGUSR1` to the entrypoint pid, passed down in `GARUDA_FRR_ENTRYPOINT_PID`.
  The hook never assumes PID 1 is the entrypoint: with `shareProcessNamespace:`
  true (Firezone) PID 1 is `pause`, and USR1's default action would tear down
  the whole sandbox. If the variable is missing or not a pid, the hook signals
  nothing else — it writes the sentinel and terminates its parent (watchfrr,
  which forks the hook directly), and the entrypoint still exits 1 from the
  sentinel once `watchfrr` has ended.

Startup is complete when watchfrr has seen every daemon it supervises Up in
one check of `show watchfrr` (plain text; 10.7.1 has no JSON form) and that
check reports no restart in progress (neither the global one nor a daemon's
`restart running, pid N` / `restarting in N seconds` line). The liveness
checker in [liveness.py](src/garuda_frr/liveness.py) runs that command every
2 s until then and writes `$V_PATH/garuda-all-up` once; the hook only reads
it. The restart the hook runs *is* the restart `show watchfrr` reports, so the
marker and a running hook are mutually exclusive: a hook forked during
startup can never find the marker under it. A `show watchfrr` that fails,
times out (vtysh blocks on a stopped daemon) or reports any daemon
Init/Down/Connecting/Unresponsive leaves the marker absent; a daemon marked
`Ignoring Timeout` counts as Up. Startup that never completes fails liveness
after 5 minutes, counted from the checker's start and evaluated when the probe
asks (below), so the kubelet restarts the container instead of leaving it in
the in-place branch forever.

The entrypoint's signal handlers only record the event and forward SIGTERM to
watchfrr. The main thread waits for watchfrr with a bound: once a stop or a
loss was requested (also one that arrived before watchfrr existed), watchfrr
gets SIGTERM and, if it is still running 10 s later, SIGKILL — the container
never hangs on a stuck watchfrr. After cleanup it picks one exit code from the
final state: daemon lost (SIGUSR1 seen at any time, or the sentinel file
present — its content only decorates the log, an unreadable sentinel counts
too) → 1, even if a stop signal also arrived; orderly stop (SIGTERM/SIGINT)
→ 0; otherwise watchfrr's own code. A `docker stop` therefore exits 0 within
the grace period.

A dead daemon is noticed at watchfrr's 5 s poll; a hung one after its ping
timeout (90 s by default). zebra, mgmtd and staticd always run in this image
(FRR forces them on); the profile `daemons` file adds the rest, typically
`ospfd=yes`.

## Alias announcements

[garp.py](src/garuda_frr/garp.py) reads the rendered `frr.conf` and, once FRR
is started, polls the kernel for every `ip address A.B.C.D[/N]` configured
under an `interface` stanza and announces each with `busybox arping -U` on the
poll that first sees it, from a daemon thread. All addresses share one 60 s
bound; one that never appears is logged and does not delay the others. The kernel only announces the
CNI-installed addresses; an address zebra adds later would otherwise leave the
node with the previous pod's MAC after a restart and blackhole the LAN return
path until the neighbour entry ages out. Only addresses configured in
`frr.conf` are announced: the IPAM address of `backbone` is not, and OSPF-only
stanzas such as `dummy0` carry no `ip address`. An address that never appears,
a failing `ip`/`arping` call or a timeout is logged per address (`frr-sidecar:
garp: ...` on stderr) and skipped; it never fails the container or affects the
other addresses.

## HTTP endpoints

[vty_bridge.py](src/garuda_frr/vty_bridge.py) binds the command bridge to
`127.0.0.1:7890` by default. `POST /vtysh` runs FRR commands; keep it within
the pod network namespace. `GET /health` only checks that the bridge serves
requests.

The separate `0.0.0.0:9179` server answers the kubelet's readiness and
liveness probes from one cached verdict. A background thread in
[liveness.py](src/garuda_frr/liveness.py) compares ospfd with zebra every 15 s
from its start, and additionally polls `show watchfrr` every 2 s until startup
is complete (that poll never runs the comparison, so "3 checks in a row" keeps
meaning at least 30 s); probe requests only read that verdict and never run
vtysh, so a loaded node cannot make them fail on the kubelet's timeout.

| Endpoint | 200 | 503 | Probe |
|---|---|---|---|
| `/readyz` | FRR started and the config was applied (one vtysh answer) | no vtysh answer yet | readiness |
| `/livez` | no evidence that the local control plane is broken | see below | liveness |

Liveness fails only on positive evidence, never on network state: zero
neighbors, adjacency states, route counts and specific prefixes are out of
scope, so an isolated node stays live. Before the first vtysh answer it is OK
unless the hang clock runs out; startup is readiness's job. It fails on:

- **ospfd/zebra disagreement**: an ospfd-selected prefix (network and external
  routes) that zebra does not hold as selected and installed, unless zebra
  holds that prefix through another protocol (connected or kernel, e.g. the
  OSPF network on the attached subnet). Only the same non-empty set in 3
  consecutive checks (about 30 s) fails; a changed set or a check without an
  answer restarts the count.
- **startup never completed**: `garuda-all-up` has not appeared within 5
  minutes of the checker's start, i.e. watchfrr never saw every daemon Up at
  once with no restart in progress (a daemon with a broken config, or one
  that keeps dying). Until then a slow start is not a liveness failure, and
  the restart hook restarts in place. The deadline is applied when the probe
  asks, from the checker's start time carried in the verdict, so a checker
  that published green just before it and then stalled still fails at it.
- **vtysh hang**: no successful check for 5 minutes, counted from the checker's
  start (so FRR that never answers is not live either). A single slow,
  timed-out or crashing check is unknown and never fails on its own; the
  checker thread survives any exception anywhere in its loop and logs it with
  its traceback.
- **stale verdict**: the published snapshot is older than 5 minutes at request
  time, whatever stopped the checker (blocked, dead) — a green verdict cannot
  outlive its checker by more than the hang window.

Verdict changes are logged once (`livez: FAIL (<reason>)`). Neither endpoint
proves that the transit watcher is healthy.

## Transit routing

[transit_watcher.py](src/garuda_frr/transit_watcher.py) follows tagged OSPF
default LSAs and reconciles Linux routes through `pyroute2.IPRoute`.

| Environment variable | Meaning | Default |
|---|---|---|
| `PBR_TRANSIT_TAG` | Required external LSA tag | none |
| `PBR_TABLE` | Kernel routing table | `201` |
| `POLL_INTERVAL` | Seconds between polls | `5` |
| `PBR_TRANSIT_INTERFACES` | Comma-separated ingress interfaces | empty |

The watcher first resolves tagged advertising routers through the neighbor
table. If providers exist but have no direct neighbor match, it tries the
selected OSPF default route, then provider routes through `backbone`.
That fallback can select a default next hop without checking its LSA tag.
Without any tagged provider it does not enter that fallback.

A non-empty desired next-hop set replaces a differing table default and
installs ingress rules at priority 29000. An empty set removes the configured
ingress rules but retains the previous table route. Poll errors are logged
and retried, including a broad exception handler; existing routes and rules
can therefore remain after a failed cycle. This is the current failure
behavior, not a fail-closed guarantee.

## Privileges

The [library container template](../charts/frr-sidecar/templates/_container.tpl)
drops all capabilities and adds `NET_ADMIN`, `NET_RAW` and `SYS_ADMIN`.
`NET_ADMIN` supports route/rule changes and `NET_RAW` supports OSPF sockets.
The template records FRR startup capability checks as the reason for retaining
`SYS_ADMIN`. The watcher does not perform IPVS or netfilter operations; it is
not evidence that `SYS_ADMIN` is needed. Validate any capability reduction
against the selected FRR image before changing the runtime policy.

The template's liveness probe is `timeoutSeconds: 5`, `failureThreshold: 6`,
`periodSeconds: 10`, `initialDelaySeconds: 30` (60 s to restart after the
first failure). The previous `2 × 3` killed the sidecar on a CPU-starved node
where even the cached HTTP answer was slow. Garuda's admission policy
(`map-inject-fabric.yaml`, garuda MR !283) injects the container in
production and carries the same values.

See [unit tests](../tests/pyunit/README.md) for local verification.
