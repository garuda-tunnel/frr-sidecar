# FRR sidecar runtime

[Dockerfile](Dockerfile) installs `garuda_frr` from [src/](src/garuda_frr)
using [pyproject.toml](pyproject.toml). Its entrypoint is
`garuda-frr-entrypoint`.

## Startup and rendering

[entrypoint.py](src/garuda_frr/entrypoint.py) resolves the `backbone` address,
renders `/etc/frr/frr.conf` and validates it with `vtysh -CC`. It copies
`daemons` from the profile mount when present, then runs the FRR lifecycle
below. `PBR_TRANSIT_TAG` additionally enables the transit watcher.
Missing backbone data or invalid FRR configuration fails startup.

[render.py](src/garuda_frr/render.py) reads a profile template from
`PROFILE_MOUNT/frr.conf.tmpl` (default `/etc/garuda/profile`). Non-empty intent
annotations from `INTENT_MOUNT/annotations` (default `/etc/garuda/intent`)
override environment values. Passive interfaces are excluded from the active
interface list. `EXTRA_MOUNT` snippets extend the rendered configuration;
`frr-mode=raw` requires `RAW_MOUNT/frr.conf` and bypasses template rendering.
See the renderer's module documentation for the supported fields and paths.

## FRR lifecycle

This section is the lifecycle contract; the code refers to it. The
entrypoint owns every transition. An in-place restart is never used: after a
zebra crash it left new and old daemons side by side, ospfd with 12 routes,
zebra with 3, and the pod Ready (garuda/frr-sidecar#26). A container restart
costs the same disruption and is always clean.

**Startup** has a budget of 120 s from the entrypoint's start
(`liveness.STARTUP_SECONDS`, a constant). In order:

1. start the probe server on `0.0.0.0:9179`;
2. resolve the `backbone` address, render, copy the profile files and
   validate `frr.conf` with `vtysh -CC` (above), then spawn the vty bridge
   (and the transit watcher);
3. delete the contents of `/var/run/frr`, so no pid file, socket or sentinel
   of an earlier container survives;
4. source upstream `frrcommon.sh` and run `daemon_list enabled_daemons
   disabled_daemons`. These are upstream's own caller names (`all_stop`):
   `daemon_list` declares locals `enabled` and `disabled`, so those names
   come back empty. A daemon of `$DAEMONS` in neither list failed
   `daemon_prep` (for example a missing binary): exit 1 naming it.
   Multi-instance entries are not supported: exit 1;
5. exit 1 if `/etc/frr/frr.conf` is missing (`vtysh_b` would skip it with
   success);
6. `daemon_start --all <d>` for each enabled daemon;
7. `vtysh_b <d>` (`vtysh -b -d <d>`) for each enabled daemon: with `-d`
   vtysh connects to that daemon only and fails when it cannot, so this one
   call proves the daemon answers and applies its part of the integrated
   configuration. Any non-zero exit: exit 1;
8. spawn `watchfrr` with the restart hook. **Startup ends at this spawn.**

The budget is one timer, started first, and the only owner of the
deadline. When it fires before startup ended, the entrypoint writes
`startup failed: startup budget of 120s exhausted at <step>` and exits 1 at
once, whatever the main thread is doing: a step, or blocking I/O outside one
(a profile read, the config write). The end of startup (step 8) and the
timer decide under one lock, so exactly one of them wins: a startup that
ended first is never ended by the timer, and once the timer won no Ready
and no other outcome follow. The main thread's own end (a failure or a
stop) takes the same lock, which is only held while the outcome is decided.
The timer's exit does not depend on its diagnostics: a write to stderr or of
the termination message that raises is skipped and the exit still follows.

Limit: a write that *blocks* instead of raising (stderr a full pipe that
nobody reads) holds the timer before its exit. The phase is already ENDING,
so both probes answer 503 and a configured kubelet still restarts the
container; the 120 s exit itself follows only once the write returns. Under
Kubernetes the container's stderr is read by the runtime, so this needs a
stalled log pipeline.

Each external step runs in its own process group. A stop (SIGTERM or
SIGINT) is checked before and after every step, every 0.2 s while a step
runs, and right before the watchfrr spawn, which never happens after it;
startup then exits 0 within 0.2 s. A stop during blocking I/O outside a step
is seen when that I/O returns; until then the timer bounds startup. Neither
waits for the running step (see Shutdown). Every failure of steps 2-8 takes
the same path with a termination message (below), any unexpected exception
included (for example an undecodable profile file:
`startup failed: UnicodeDecodeError: ...`).

**Daemon loss.** watchfrr calls [watchfrr-restart.sh](watchfrr-restart.sh)
when a daemon goes down (noticed within its 5 s poll) or stops answering
(after its 90 s default timeout), and for a daemon that is already down when
watchfrr starts. Since startup never uses the restart command, every call is
a loss: the hook writes the name watchfrr passes to
`/var/run/frr/garuda-daemon-lost`, then sends SIGUSR1 to the entrypoint pid
it gets in `GARUDA_FRR_ENTRYPOINT_PID`. The name is the daemon's, or `all`
when zebra is lost: watchfrr answers a zebra loss with its global restart,
which it names `all` (`try_restart` in `watchfrr/watchfrr.c`).

The sentinel is the channel: the entrypoint polls for it every 0.2 s. The
signal only wakes it early (and drops readiness at once). The hook never
assumes PID 1 is the entrypoint: with `shareProcessNamespace: true`
(Firezone) PID 1 is `pause`, and SIGUSR1 would end the whole sandbox. It
signals no pid it cannot verify: without a usable pid it signals nothing.
When the write or the signal fails it still does the other and exits
non-zero. watchfrr and so the hook run as root, like the entrypoint (watchfrr
does no privilege separation), so the signal needs no `CAP_KILL`.

**Shutdown.** The sidecar never stops the FRR daemons and never waits for a
process on the way out. Once the end is decided (a startup failure or stop,
the hook's signal or sentinel, watchfrr's own exit, SIGTERM/SIGINT) the
entrypoint decides the outcome, writes the termination message, logs it and
exits; the container runtime kills every process left in the container.
containerd's shim does this when the container's init process exits
(`handleInitExit`: `ShouldKillAllOnExit`, then `KillAll`), also when the pod
shares its PID namespace (Firezone); without a shared namespace the PID
namespace teardown does the same. The sidecar could not do it itself: the
container has no `CAP_KILL` (Privileges, below) and the daemons run as user
`frr`. watchfrr's exit status is taken before the outcome is decided. Signal
handlers record the signal and drop readiness; the main thread acts.

**Outcome.** Right before the exit one decision gives the exit code and the
reason, in this precedence:

| Kind | When | Exit |
|---|---|---|
| `daemon lost` | the sentinel exists or SIGUSR1 arrived | 1 |
| `startup failed` | a startup step failed or the budget ran out | 1 |
| `watchfrr exited` | watchfrr exited by itself, whatever its code | 1 |
| `stopped` | SIGTERM or SIGINT | 0 |

The reason is logged and written to `/dev/termination-log` (Kubernetes'
default `terminationMessagePath`) as `<kind>: <detail>`, for example
`daemon lost: ospfd`, `daemon lost: all` (zebra, see above),
`startup failed: vtysh -b -d ospfd exited 1`, `watchfrr exited: code 0` or
`stopped: SIGTERM`. The kubelet reports it as
`lastState.terminated.message`. The write is best effort: an unwritable path
is logged and ignored.

zebra, mgmtd and staticd always run in this image (FRR forces them on); the
profile `daemons` file adds the rest, typically `ospfd=yes`.

### Probes

The probe server ([probes.py](src/garuda_frr/probes.py),
[liveness.py](src/garuda_frr/liveness.py)) calls vtysh directly on each
request. All of one request's vtysh calls share one 8 s deadline
(`liveness.REQUEST_SECONDS`), under the template's `timeoutSeconds: 10`. A
request runs them one after another; each gets the time left and is killed
and reaped when it runs out, so a request has at most one vtysh at a time.
The server has 2 threads: overlapping `/readyz` and `/livez` requests run at
most 2 vtysh at once, and a further request waits for a thread. The answer is
`{"ok": ..., "reason": ...}`, the reason naming the failing check, for example
`staticd: no answer`, `ospfd: vtysh timeout`, `missing: 10.0.24.0/24`; a
failing check is also logged, since the kubelet event omits the body.

The daemon check is `vtysh -d <d> -c 'show version'` for every daemon enabled
at startup: a refused connection, a missing socket, a non-zero exit or a
timeout fails it. Both endpoints read the phase before and again after their
checks: a request in flight when the end becomes known answers 503 with the
phase (`ending`), whatever its checks found.

- **`/readyz`** is 200 only when startup ended, the container is not ending
  (no loss, stop or watchfrr exit seen) and the daemon check passes; 503
  otherwise. The SIGUSR1 and SIGTERM handlers drop it at once; a watchfrr
  exit, or a sentinel written without a signal, within the 0.2 s supervision
  poll.
- **`/livez`** is 200 during startup (the 120 s startup timer owns it) and
  503 once the container is ending. After startup it is 503 when the daemon
  check fails, or when the comparison of what ospfd selected
  (`show ip ospf route json`) with what zebra selected and installed
  (`show ip route json`) finds a missing prefix, times out or errors.
  Every ospfd network and external destination counts (`N`, `N IA`, `N E1`,
  `N E2`, ...); router entries are keyed by a bare router id and do not. A
  prefix zebra holds through another protocol (connected, kernel) covers it.
  Neighbors, adjacency and route counts never count, so an isolated node
  stays live.

There is no persistence in the sidecar: the kubelet provides it. Both probes
in the template use period 20 s, timeout 10 s and 3 failures, so 3
consecutive failed probes (about 60 s) restart the container or drop
readiness. Owner decision 2026-12-25, a contract change against #26: probes
call vtysh, and "5 min unanswered" became "3 consecutive failed probes,
period 20 s, timeout 10 s". The incident's `/readyz` failures came from the
kubelet's default 1 s timeout, not from vtysh. Neither endpoint proves that
the transit watcher is healthy.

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
requests. The kubelet probes on `0.0.0.0:9179` are a separate server in the
entrypoint process (see [Probes](#probes)).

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
drops all capabilities and adds `NET_ADMIN`, `NET_RAW` and `SYS_ADMIN`;
garuda's admission policy (`map-inject-fabric.yaml`) adds `NET_BIND_SERVICE`,
`SETUID`, `SETGID`, `CHOWN` and `DAC_OVERRIDE`. Neither grants `CAP_KILL`.
`NET_ADMIN` supports route/rule changes and `NET_RAW` supports OSPF sockets.
The template records FRR startup capability checks as the reason for retaining
`SYS_ADMIN`. The watcher does not perform IPVS or netfilter operations; it is
not evidence that `SYS_ADMIN` is needed. Validate any capability reduction
against the selected FRR image before changing the runtime policy.

The template's probes are in [Probes](#probes). In production garuda's
admission policy (`map-inject-fabric.yaml`) injects the container; on garuda
main it sets the readiness probe only. The `/livez` probe comes with
garuda!283, which is not merged: until then an injected container has no
liveness probe.

See [unit tests](../tests/pyunit/README.md) for local verification.
