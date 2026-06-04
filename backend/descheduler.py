"""
Shape KubeVirt live-migration + VM state into a GUI-friendly view, and pull the
descheduler's own logs. A live migration with a descheduler-related cause is the
observable signal that load-aware rebalancing fired.
"""

from __future__ import annotations

from . import console, kube


def vm_view(namespace: str) -> list[dict]:
    """One row per VM/VMI: where it runs, phase, and the stress agent's report."""
    vmis = {v["metadata"]["name"]: v for v in kube.list_vmis(namespace)}
    rows = []
    for vm in kube.list_vms(namespace):
        name = vm["metadata"]["name"]
        vmi = vmis.get(name, {})
        status = vmi.get("status", {})
        mig_state = status.get("migrationState") or {}
        rows.append(
            {
                "name": name,
                "phase": status.get("phase", "Unknown"),
                "node": status.get("nodeName"),
                "ready": any(
                    c.get("type") == "Ready" and c.get("status") == "True"
                    for c in status.get("conditions", [])
                ),
                "migrating": bool(mig_state and not mig_state.get("completed")),
                "evictionProtected": kube.vm_eviction_protected(vm),
                "lastMigration": {
                    "completed": mig_state.get("completed"),
                    "failed": mig_state.get("failed"),
                    "sourceNode": mig_state.get("sourceNode"),
                    "targetNode": mig_state.get("targetNode"),
                    "startTimestamp": mig_state.get("startTimestamp"),
                    "endTimestamp": mig_state.get("endTimestamp"),
                } if mig_state else None,
                "consoleVM": console.vm(namespace, name),
                "consoleVMI": console.vmi(namespace, name),
            }
        )
    return rows


def migration_view(namespace: str) -> list[dict]:
    """Timeline of VirtualMachineInstanceMigration objects (newest first)."""
    # Source/target nodes live on the VMI's migrationState, keyed by VMI name.
    mig_state = {
        v["metadata"]["name"]: (v.get("status", {}).get("migrationState") or {})
        for v in kube.list_vmis(namespace)
    }
    rows = []
    for m in kube.list_migrations(namespace):
        meta = m.get("metadata", {})
        spec = m.get("spec", {})
        status = m.get("status", {})
        vmi_name = spec.get("vmiName", "")
        ms = mig_state.get(vmi_name, {})
        rows.append(
            {
                "name": meta.get("name"),
                "vmi": vmi_name,
                "phase": status.get("phase", "Unknown"),
                "sourceNode": ms.get("sourceNode"),
                "targetNode": ms.get("targetNode"),
                "created": meta.get("creationTimestamp"),
                # The descheduler/KubeVirt evacuation source annotation tells us
                # whether this migration was triggered by rebalancing vs manual.
                "trigger": _migration_trigger(meta),
                "consoleMigration": console.migration(namespace, meta.get("name", "")),
                "consoleVMI": console.vmi(namespace, vmi_name) if vmi_name else None,
            }
        )
    rows.sort(key=lambda r: r.get("created") or "", reverse=True)
    return rows


def _migration_trigger(meta: dict) -> str:
    ann = meta.get("annotations", {}) or {}
    labels = meta.get("labels", {}) or {}
    # KubeVirt sets these when a migration is created by an evacuation (which is
    # how the descheduler's KubeVirtRelieveAndMigrate path drains a node).
    if "kubevirt.io/evacuationMigration" in ann or "kubevirt.io/evacuationMigration" in labels:
        return "evacuation/descheduler"
    if ann.get("descheduler.alpha.kubernetes.io/request"):
        return "descheduler"
    if meta.get("name", "").startswith("kubevirt-evacuation"):
        return "evacuation/descheduler"
    return "manual/other"


def descheduler_status() -> dict:
    cr = kube.get_kubedescheduler()
    if not cr:
        return {"installed": False}
    spec = cr.get("spec", {})
    status = cr.get("status", {})
    return {
        "installed": True,
        "mode": spec.get("mode"),
        "profiles": spec.get("profiles", []),
        "profileCustomizations": spec.get("profileCustomizations", {}),
        "intervalSeconds": spec.get("deschedulingIntervalSeconds"),
        "conditions": [
            {"type": c.get("type"), "status": c.get("status"), "message": c.get("message")}
            for c in status.get("conditions", [])
        ],
    }
