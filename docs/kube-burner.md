# Scaling the test with kube-burner

This tester drives **one knob per VM** by hand so you can watch a single
rebalancing event closely. To produce *cluster-scale* load — dozens/hundreds of
VMs, churn over time, and migration-latency percentiles — layer
[kube-burner](https://kube-burner.github.io/kube-burner/latest/) /
[kube-burner-ocp](https://kube-burner.github.io/kube-burner-ocp/latest/) on top.
It complements this app rather than replacing it.

## What kube-burner gives you

- **`kube-burner-ocp virt-density`** — a built-in workload that fills worker
  nodes with `kubevirt.io/v1` `VirtualMachine` objects (Fedora, 1Gi) and records
  VM bootstrap-stage latencies. Templates live under
  [`cmd/config/virt-density/`](https://github.com/kube-burner/kube-burner-ocp/tree/main/cmd/config/virt-density).
- **`virt-migration`** — mass live-migration workload.
- **Custom object templates** — any job can point `objectTemplate` at *your own*
  VM YAML, so the stress-enabled VM this app builds can be mass-produced.
- **Measurements** — `vmiLatency` (VM/VMI creation phases) and **`vmimLatency`**
  (`VirtualMachineInstanceMigration` phase latencies: Pending → Scheduling →
  PreparingTarget → TargetReady → Running → Succeeded). This is the key one: when
  the **descheduler** creates migrations via `KubeVirtRelieveAndMigrate`,
  `vmimLatency` measures how long they take, at P50/P95/P99.
- **Churn** (`churn`, `churnCycles`, `churnPercent`, `churnDuration`) and
  Prometheus scraping via a `metrics-profile` indexed to a local file,
  Elasticsearch, or OpenSearch.

> kube-burner has **no direct descheduler hook** — it does not trigger or
> coordinate with the descheduler. It *provisions and observes*. Driving the
> descheduler is what **this** app does (stress → utilization → migration);
> kube-burner scales the fleet and quantifies the migration latency.

## Division of labor

| Concern | This app | kube-burner |
|--|--|--|
| Create a few VMs / a pool | ✅ GUI | ✅ at scale |
| Dynamically vary per-VM stress | ✅ sliders | ✖ |
| Show node headroom (Prometheus) | ✅ live | ✅ indexed profiles |
| Trigger descheduler migration | ✅ (load) | ✖ (only observes) |
| Migration latency P50/P95/P99 | ✖ | ✅ `vmimLatency` |
| Hundreds of VMs + churn | ✖ | ✅ |

## Recipe: mass-produce the stress VM, then drive it from this app

The VMs this app creates carry the in-guest stress agent in their cloud-init.
You can reuse the exact same VM body as a kube-burner `objectTemplate` so a
large fleet *also* polls this controller for its stress level — then a single
master-slider move stresses the whole fleet at once.

1. Export a stress-VM template (see
   [`tools/kube-burner/stress-vm.yml`](../tools/kube-burner/stress-vm.yml)) and
   set its `CONTROLLER_URL` to this app's in-cluster Service
   (`http://descheduler-vm-tester.descheduler-vm-tester.svc:8080`).
2. Run the job (see [`tools/kube-burner/stress-vms.yml`](../tools/kube-burner/stress-vms.yml)):

   ```bash
   kube-burner init -c tools/kube-burner/stress-vms.yml
   ```

3. Open this app's GUI and move the **All VMs** slider — every kube-burner VM
   picks up the new target on its next poll, real host utilization climbs, and
   the descheduler begins migrating VMs off the hottest nodes.
4. Watch migrations here (timeline + console links) and quantify them with
   kube-burner's `vmimLatency` measurement.

## Built-in workload, for comparison

```bash
# Fill nodes with VMs and churn 10% of them each cycle:
kube-burner-ocp virt-density --vms-per-node=10 --churn=true --churn-cycles=3 --churn-duration=1h
# Mass migrations:
kube-burner-ocp virt-migration --iterations=10 --vms-per-iteration=5
```

> Flag spellings vary by build — confirm with `kube-burner-ocp <workload> --help`.

Sources: kube-burner-ocp docs/repo, kube-burner measurements & configuration
reference, and the Red Hat "KubeVirt CRD support for kube-burner" blog.
