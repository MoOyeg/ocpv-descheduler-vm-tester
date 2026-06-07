# OCP-V Descheduler VM Tester

A container app for OpenShift that lets you **prove out, on demand, how the
OpenShift Descheduler live-migrates VMs based on *real* node utilization** — and
watch it happen from one screen.

You drag a slider, the VMs get genuinely busy, the nodes heat up, Prometheus
reports it, the descheduler's `KubeVirtRelieveAndMigrate` profile notices the
imbalance, and your VMs live-migrate to cooler nodes. The GUI shows every step
and deep-links into the OpenShift console for the details.

```
 ┌─────────────┐  sliders   ┌──────────────────┐   poll target   ┌──────────┐
 │   Browser   │ ─────────▶ │   Controller     │ ◀────────────── │  VM #1   │ stress agent
 │   (GUI)     │ ◀───────── │  (FastAPI pod)   │ ──────────────▶ │  VM #2   │ burns CPU/RAM
 └─────────────┘  live view └──────────────────┘   set target    │  VM #3   │
                                  │      ▲                        └──────────┘
                 PromQL (headroom)│      │ migrations / logs           │ real host load
                                  ▼      │                             ▼
                        ┌──────────────────────┐              ┌────────────────┐
                        │ Thanos / Prometheus   │◀── scrapes ──│  Worker nodes  │
                        └──────────────────────┘              └────────────────┘
                                  │                                   ▲
                                  │ actual utilization                │ live-migrate
                                  ▼                                   │
                        ┌──────────────────────┐  KubeVirtRelieveAndMigrate
                        │  OpenShift Descheduler │──────────────────────┘
                        └──────────────────────┘
```

## What it looks like

The shots below are a single live run: a 4-VM pool packed onto one node, then
stressed until the descheduler live-migrates a VM off it.

**Node utilization & requests** — driving the sliders pushes `worker26` to **75%
actual CPU** while its *requested* CPU is only 19%. That gap is the overcommit
the load-aware descheduler acts on (it reads the green "used" signal, not the
blue "requested" one).

![Per-node CPU/memory: actual utilization vs scheduler requests, worker26 hot at 75%](docs/screenshots/node-utilization.png)

**Test workload** — the VM pool with each guest agent heartbeating (green dot,
95% / 1536 MB), co-located on `worker26`. One VM has flipped to `Migrating`.

![Test workload panel: four stress VMs on worker26, one Migrating](docs/screenshots/test-workload.png)

**Live migrations** — the payoff: the descheduler evacuates `worker26`, and the
GUI shows the resulting `VirtualMachineInstanceMigration` with trigger
`evacuation/descheduler`, moving `stress-2` from `worker26 → worker25`.

![Live migrations timeline: descheduler-triggered evacuation worker26 to worker25](docs/screenshots/live-migrations.png)

<details>
<summary>Full dashboard (all panels)</summary>

![Full OCP-V Descheduler VM Tester dashboard](docs/screenshots/dashboard.png)

</details>

## What it does

- **Creates the test workload** — a single VM or a `VirtualMachinePool`, straight
  from the GUI. Each VM boots a Fedora containerDisk with `evictionStrategy:
  LiveMigrate` so the descheduler migrates instead of killing it.
- **Dynamically stresses each VM via a slider** — a tiny stdlib-only Python
  agent is injected into every VM via cloud-init (no `stress-ng`, no package
  installs → works air-gapped). It polls the controller and duty-cycles CPU /
  allocates RAM to hit the target. A master slider drives the whole fleet; per-VM
  sliders override it.
- **Shows node headroom from Prometheus** — per-node CPU/memory utilization,
  free cores, and CPU PSI, queried from the platform `thanos-querier`. This is
  *the same actual-utilization signal the descheduler reads*, so the headroom you
  see is the headroom that drives migration.
- **Shows when the descheduler migrates a VM** — a live timeline of
  `VirtualMachineInstanceMigration` objects with source→target node, phase, and a
  best-effort trigger label (evacuation/descheduler vs manual), plus the
  descheduler pod logs and namespace events.
- **Links into the console** — every VM, migration, node, the `KubeDescheduler`
  CR, descheduler pods, and a pre-filled Observe → Metrics query.
- **Scales with kube-burner** — see [docs/kube-burner.md](docs/kube-burner.md);
  reuse the same stress VM as a kube-burner `objectTemplate` to mass-produce a
  fleet and measure migration latency (`vmimLatency`).

## How the mechanism works (why a slider causes a migration)

1. The slider sets a target CPU% for a VM (or all VMs) in the controller.
2. The in-guest agent polls `GET /api/v1/stress?host=<vm>` and burns that much
   CPU — **real vCPU on the host**, so it shows up in `node_cpu_seconds_total`.
3. The descheduler's load-aware profile reads actual utilization from Prometheus
   and computes per-node deviation from the cluster average
   (`devDeviationThresholds`, e.g. `AsymmetricMedium`).
4. Nodes that deviate above the band are relieved: `KubeVirtRelieveAndMigrate`
   creates a `VirtualMachineInstanceMigration` and the VM live-migrates.
5. The GUI surfaces the migration + logs and links you to the console.

> `KubeVirtRelieveAndMigrate` requires **PSI metrics** on worker nodes and the
> descheduler in **Automatic** mode to actually migrate (Predictive only
> simulates). The GUI header shows the current profile + mode so you know which
> you're in.

## Prerequisites

- OpenShift with **OpenShift Virtualization (KubeVirt)** installed.
- The **Descheduler operator** configured for load-aware VM rebalancing — use the
  `descheduler-deploy` skill, which sets the `KubeVirtRelieveAndMigrate` profile,
  PSI MachineConfig, and `devDeviationThresholds`. Run the descheduler in
  `Automatic` mode (and a short `deschedulingIntervalSeconds`, e.g. 300) to see
  migrations quickly.
- Cluster monitoring (Prometheus/Thanos) functional.

## Deploy

### Option A — use the pre-built image (fastest)

A published image already exists, so you can skip the build entirely:

```bash
# 1. Deploy with the pre-built image (creates namespace, RBAC, Deployment, Service, Route)
oc apply -k deploy/

# 2. Open the GUI
oc get route descheduler-vm-tester -n descheduler-vm-tester -o jsonpath='https://{.spec.host}{"\n"}'
```

`quay.io/mooyeg/descheduler-test-app:latest` is the default image in
[deploy/kustomization.yaml](deploy/kustomization.yaml), so `oc apply -k deploy/`
works with no overrides.

### Option B — build & push your own image

```bash
# 1. Build and push to your registry (ENGINE=docker also works; default is podman)
make build push IMG=quay.io/you/descheduler-vm-tester:latest

# 2. Point the manifests at your image
cd deploy && kustomize edit set image quay.io/mooyeg/descheduler-test-app=quay.io/you/descheduler-vm-tester:latest && cd ..

# 3. Deploy
oc apply -k deploy/

# 4. Open the GUI
oc get route descheduler-vm-tester -n descheduler-vm-tester -o jsonpath='https://{.spec.host}{"\n"}'
```

Or build directly with podman:

```bash
podman build --platform linux/amd64 -t quay.io/you/descheduler-vm-tester:latest -f Containerfile .
podman push quay.io/you/descheduler-vm-tester:latest
```

RBAC granted (see [deploy/rbac.yaml](deploy/rbac.yaml)): VM/pool lifecycle,
node + descheduler-pod reads, `cluster-monitoring-view` for PromQL, and console
URL discovery. Nothing cluster-mutating beyond the test VMs it creates.

### Teardown

```bash
# Remove the test VMs/pools the tester created first, then the app itself
oc delete vmpool,vm -n descheduler-vm-tester -l app.kubernetes.io/managed-by=descheduler-vm-tester
oc delete -k deploy/
```

## Use it

1. Open the route. Confirm the header shows `kubevirt: yes` and a
   `KubeVirtRelieveAndMigrate` descheduler profile in `Automatic` mode.
2. **Create** a VM pool (e.g. 3 replicas) in *Test workload*. Wait for the agent
   dots to go green (agents heartbeating). **Delete all VMs** removes every VM and
   pool the tester created in one click.
3. Watch *Node utilization* — pick a node and push the VMs on it with the
   sliders until its CPU climbs above the cluster average band.
4. Watch *Live migrations* — within a descheduler interval, migrations appear and
   VMs move to cooler nodes. Click through to the console for details.
5. **Migrate to** — each VM row has a node dropdown + ⇄ button to live-migrate it
   to a specific node on demand (independent of the descheduler). This uses the
   migration's `addedNodeSelector`, so the target must be **CPU-compatible** with
   the source: KubeVirt labels each node with its CPU features
   (`cpu-feature.node.kubevirt.io/*`), and a target missing features the running
   VM negotiated (e.g. a node without AVX-512) is correctly rejected — the
   migration then stays `Pending`/`Scheduling` until KubeVirt times it out. Pick a
   node of the same CPU generation.
6. Use *Descheduler logs* to see the eviction/migration decisions (auto-scrolls
   to the newest lines on refresh).

## Local development

```bash
export KUBECONFIG=/path/to/kubeconfig
make dev     # runs uvicorn --reload against your current cluster
# GUI at http://localhost:8080  (note: in-cluster VM agents can't reach
# localhost — local mode is for working on the controller/GUI, not the agents)
```

## Layout

```
backend/        FastAPI controller: prometheus, kube/kubevirt, descheduler, stress store, app
frontend/       Single-page GUI (vanilla JS + canvas, no CDN — air-gap friendly)
guest-agent/    stdlib-only stress agent injected into every VM via cloud-init
deploy/         OpenShift manifests (namespace, rbac, deployment, service, route, kustomization)
tools/kube-burner/  Mass-fleet templates that reuse the same stress VM
docs/           kube-burner integration notes
```

## Caveats

- `devActualUtilizationProfile` is experimental (`dev` prefix) and PSI requires a
  MachineConfig rolling reboot — handled by the `descheduler-deploy` skill.
- The descheduler decides *when* to migrate on its own interval; the app makes
  the conditions true and observes — it does not call the descheduler directly.
- The masquerade pod network is assumed so VMs can reach the controller Service.
  `CONTROLLER_URL` **must be the fully-qualified** Service name
  (`...svc.cluster.local`): the Fedora guest's systemd-resolved does not expand
  the short `.svc` form via search domains, so the bare name fails to resolve.
  The cloud-init for created VMs ships as a Secret (`secretRef`) because KubeVirt
  caps inline `cloudInitNoCloud.userData` at 2048 bytes.
