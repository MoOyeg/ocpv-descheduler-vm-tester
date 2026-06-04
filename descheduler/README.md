# Descheduler install manifests

Load-aware descheduler configured to **live-migrate VMs** off overutilized nodes
— the operator this tester drives. (You can also use the `descheduler-deploy`
skill, which automates the same steps with gating/verification.)

## Files

| File | What it is |
|--|--|
| [operator.yaml](operator.yaml) | Namespace + OperatorGroup + Subscription (channel `stable`) |
| [machineconfig.yaml](machineconfig.yaml) | `psi=1` kernel arg on the **worker** pool — required by the KubeVirt migrate profile |
| [descheduler.yaml](descheduler.yaml) | `KubeDescheduler` CR: `DevKubeVirtRelieveAndMigrate`, Automatic, 30s interval |

## Apply order

```bash
# 1. PSI metrics (ONLY if not already enabled — triggers a rolling reboot of the
#    worker pool; skip if `node_pressure_cpu_waiting_seconds_total` already
#    reports per worker, e.g. the GUI's PSI column is non-zero).
oc apply -f machineconfig.yaml
oc wait mcp/worker --for=condition=Updated --timeout=40m

# 2. Operator — then wait for the CSV to go Succeeded.
oc apply -f operator.yaml
oc -n openshift-kube-descheduler-operator wait csv \
  -l operators.coreos.com/cluster-kube-descheduler-operator.openshift-kube-descheduler-operator \
  --for=jsonpath='{.status.phase}'=Succeeded --timeout=10m

# 3. KubeDescheduler CR.
oc apply -f descheduler.yaml
oc -n openshift-kube-descheduler-operator get kubedescheduler cluster \
  -o jsonpath='{range .status.conditions[*]}{.type}={.status} {end}{"\n"}'
```

## Notes

- **Mode.** `descheduler.yaml` ships in `Automatic` — it will actually migrate.
  Start in `Predictive` first (`oc patch kubedescheduler cluster -n
  openshift-kube-descheduler-operator --type merge -p '{"spec":{"mode":"Predictive"}}'`)
  to see simulated decisions in the logs before committing.
- **PSI requirement.** `DevKubeVirtRelieveAndMigrate` (like
  `KubeVirtRelieveAndMigrate`) needs PSI metrics on workers, or the operator
  reports `TargetConfigControllerDegraded`. On this cluster PSI is already
  reporting, so `machineconfig.yaml` may be unnecessary.
- **Triggering a migration.** Concentrate several stressed VMs on one node (via
  the tester GUI or `tools/kube-burner/`) so its actual utilization deviates
  above the cluster average band (`devDeviationThresholds`); the descheduler then
  creates a `VirtualMachineInstanceMigration` to relieve it.
