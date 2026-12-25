# frr-sidecar library chart

Helm named templates for embedding an FRR container and its configuration.
Published at `oci://ghcr.io/garuda-tunnel/charts/frr-sidecar`; the version is
in [Chart.yaml](Chart.yaml). This library has no standalone Deployment.

## Template contract

| Template | Inputs and result |
|---|---|
| `frr-sidecar.container` | `image`, `ospf`, optional `transit` and `injected`; emits one container when `ospf` is set |
| `frr-sidecar.configmap` | `name`, `namespace`, `ospf`; emits the FRR ConfigMap |
| `frr-sidecar.volume` | `name`, `ospf`; emits the `frr-source` volume |
| `frr-sidecar.frrConf` | OSPF fields documented in [the template](templates/_frrconf.tpl) |
| `frr-sidecar.initContainer` | Currently emits nothing |

Call `frr-sidecar.container` unconditionally: it handles an absent `ospf`
value itself. A transit provider cannot also specify consumer interfaces.
The transit constants live in the FRR template; the default image comes from
[the image template](templates/_image.tpl).

The container has a readiness probe on `/readyz` and a liveness probe on
`/livez` (port 9179), both served from a cached verdict without a per-request
`vtysh` call. Liveness fails only when the local control plane is provably
broken (ospfd/zebra disagreement for 3 checks, startup that never completed
or `vtysh` silent for 5 minutes, a verdict older than 5 minutes), never on
neighbors or adjacency; after startup the container itself exits 1 on any
watchfrr restart request, while during startup watchfrr restarts daemons in
place (see the runtime guide). The liveness probe is `timeoutSeconds: 5`,
`failureThreshold: 6`, `periodSeconds: 10`, `initialDelaySeconds: 30`: even
the cached answer can be slow on a CPU-starved node, and a false liveness
failure restarts the pod. Garuda's admission policy
(`map-inject-fabric.yaml` in garuda-internal) injects the container in
production and must carry the same `livenessProbe`; see the
[runtime guide](../../image/README.md).

## Runtime integration

`injected=true` adds profile and intent mounts. The caller must provide the
matching `garuda-profile` and `garuda-intent` volumes as well as `frr-source`.
The current image requires a profile template; the legacy `frr-source` mount
alone is insufficient. See the [runtime guide](../../image/README.md).

Garuda's current platform injects the image through admission policies.
Do not infer that a guest chart should depend on this library merely because
it uses the FRR image. Check the consumer's actual `Chart.yaml` and platform
policy before adding a dependency.
