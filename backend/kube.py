"""
Kubernetes / KubeVirt client helpers.

Uses the in-cluster ServiceAccount when running as a pod, or the local
kubeconfig when run off-cluster for development. Exposes thin wrappers around
the core API plus the KubeVirt / descheduler custom resources we care about.
"""

from __future__ import annotations

import functools
import os
from typing import Any

from kubernetes import client, config

# --- KubeVirt + descheduler GVRs --------------------------------------------
KUBEVIRT_GROUP = "kubevirt.io"
KUBEVIRT_VERSION = "v1"
POOL_GROUP = "pool.kubevirt.io"
POOL_VERSION = "v1alpha1"

DESCHEDULER_NS = os.environ.get("DESCHEDULER_NS", "openshift-kube-descheduler-operator")
HCO_GROUP = "hco.kubevirt.io"
HCO_VERSION = "v1beta1"
HCO_NS = os.environ.get("HCO_NS", "openshift-cnv")
HCO_NAME = os.environ.get("HCO_NAME", "kubevirt-hyperconverged")
CONSOLE_CM_NS = "openshift-config-managed"
CONSOLE_CM_NAME = "console-public"


def load_kube() -> None:
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()


@functools.lru_cache(maxsize=1)
def _apis():
    load_kube()
    return {
        "core": client.CoreV1Api(),
        "custom": client.CustomObjectsApi(),
        "events": client.EventsV1Api(),
    }


def core() -> client.CoreV1Api:
    return _apis()["core"]


def custom() -> client.CustomObjectsApi:
    return _apis()["custom"]


# --- Virtual machines --------------------------------------------------------

def list_vms(namespace: str) -> list[dict]:
    return custom().list_namespaced_custom_object(
        KUBEVIRT_GROUP, KUBEVIRT_VERSION, namespace, "virtualmachines"
    ).get("items", [])


def list_vmis(namespace: str) -> list[dict]:
    return custom().list_namespaced_custom_object(
        KUBEVIRT_GROUP, KUBEVIRT_VERSION, namespace, "virtualmachineinstances"
    ).get("items", [])


def create_vm(namespace: str, manifest: dict) -> dict:
    return custom().create_namespaced_custom_object(
        KUBEVIRT_GROUP, KUBEVIRT_VERSION, namespace, "virtualmachines", manifest
    )


def delete_vm(namespace: str, name: str) -> None:
    custom().delete_namespaced_custom_object(
        KUBEVIRT_GROUP, KUBEVIRT_VERSION, namespace, "virtualmachines", name
    )


def create_secret(namespace: str, manifest: dict, owner: dict | None = None) -> None:
    """Create the cloud-init Secret, optionally owned by `owner` for GC."""
    meta = client.V1ObjectMeta(
        name=manifest["metadata"]["name"],
        namespace=namespace,
        labels=manifest["metadata"].get("labels"),
    )
    if owner is not None:
        meta.owner_references = [
            client.V1OwnerReference(
                api_version=owner["apiVersion"],
                kind=owner["kind"],
                name=owner["name"],
                uid=owner["uid"],
                controller=owner.get("controller", True),
                block_owner_deletion=owner.get("blockOwnerDeletion", False),
            )
        ]
    body = client.V1Secret(metadata=meta, string_data=manifest.get("stringData", {}))
    try:
        core().create_namespaced_secret(namespace, body)
    except client.ApiException as exc:
        if exc.status != 409:  # already exists -> reuse
            raise


def delete_secret(namespace: str, name: str) -> None:
    try:
        core().delete_namespaced_secret(name, namespace)
    except client.ApiException:
        pass


def owner_ref(obj: dict) -> dict:
    """Build an ownerReference from a freshly-created custom object."""
    meta = obj.get("metadata", {})
    return {
        "apiVersion": obj["apiVersion"],
        "kind": obj["kind"],
        "name": meta["name"],
        "uid": meta["uid"],
        "controller": True,
        "blockOwnerDeletion": False,
    }


def create_vmpool(namespace: str, manifest: dict) -> dict:
    return custom().create_namespaced_custom_object(
        POOL_GROUP, POOL_VERSION, namespace, "virtualmachinepools", manifest
    )


def delete_vmpool(namespace: str, name: str) -> None:
    custom().delete_namespaced_custom_object(
        POOL_GROUP, POOL_VERSION, namespace, "virtualmachinepools", name
    )


def get_vmpool(namespace: str, name: str) -> dict | None:
    try:
        return custom().get_namespaced_custom_object(
            POOL_GROUP, POOL_VERSION, namespace, "virtualmachinepools", name
        )
    except client.ApiException as exc:
        if exc.status == 404:
            return None
        raise


def scale_vmpool(namespace: str, name: str, replicas: int) -> dict:
    return custom().patch_namespaced_custom_object(
        POOL_GROUP, POOL_VERSION, namespace, "virtualmachinepools", name,
        {"spec": {"replicas": replicas}},
    )


def list_vmpools(namespace: str) -> list[dict]:
    try:
        return custom().list_namespaced_custom_object(
            POOL_GROUP, POOL_VERSION, namespace, "virtualmachinepools"
        ).get("items", [])
    except client.ApiException:
        return []


# --- Live migrations ---------------------------------------------------------

def list_migrations(namespace: str) -> list[dict]:
    return custom().list_namespaced_custom_object(
        KUBEVIRT_GROUP, KUBEVIRT_VERSION, namespace, "virtualmachineinstancemigrations"
    ).get("items", [])


# Descheduler annotation: ask the descheduler not to evict (and thus not
# live-migrate) this workload. Read off the pod the descheduler would evict.
PREFER_NO_EVICTION = "descheduler.alpha.kubernetes.io/prefer-no-eviction"


def set_vm_eviction_protection(namespace: str, vm_name: str, protect: bool) -> dict:
    """Add/remove the descheduler prefer-no-eviction annotation for a VM.

    Sets it on the VM template (so it survives onto future virt-launcher pods,
    incl. after a migration) AND on the currently-running launcher pod(s) for
    immediate effect — the descheduler reads the annotation off that pod.
    """
    value = "true" if protect else None  # null in a merge patch deletes the key
    patched_pods = []
    # 1) Durable: VM spec.template.metadata.annotations.
    custom().patch_namespaced_custom_object(
        KUBEVIRT_GROUP, KUBEVIRT_VERSION, namespace, "virtualmachines", vm_name,
        {"spec": {"template": {"metadata": {"annotations": {PREFER_NO_EVICTION: value}}}}},
    )
    # 2) Immediate: live launcher pod(s) (skip terminating ones).
    pods = core().list_namespaced_pod(
        namespace, label_selector=f"vm.kubevirt.io/name={vm_name}"
    ).items
    for p in pods:
        if p.metadata.deletion_timestamp:
            continue
        try:
            core().patch_namespaced_pod(
                p.metadata.name, namespace,
                {"metadata": {"annotations": {PREFER_NO_EVICTION: value}}},
            )
            patched_pods.append(p.metadata.name)
        except client.ApiException:
            pass
    return {"protected": protect, "pods": patched_pods}


def vm_eviction_protected(vm: dict) -> bool:
    ann = (
        ((vm.get("spec", {}) or {}).get("template", {}) or {})
        .get("metadata", {}).get("annotations", {})
    ) or {}
    return ann.get(PREFER_NO_EVICTION) == "true"


def create_migration(namespace: str, vmi_name: str, target_node: str | None = None) -> dict:
    """Trigger a live migration of `vmi_name`, optionally to a specific node.

    A specific target is expressed via `spec.addedNodeSelector` — the supported
    KubeVirt mechanism that *restricts* the migration's candidate target nodes
    (it can only narrow, never bypass, constraints already on the VM).
    """
    manifest = {
        "apiVersion": "kubevirt.io/v1",
        "kind": "VirtualMachineInstanceMigration",
        "metadata": {
            "generateName": f"{vmi_name}-migrate-",
            "namespace": namespace,
            "labels": {"app.kubernetes.io/managed-by": "descheduler-vm-tester"},
        },
        "spec": {"vmiName": vmi_name},
    }
    if target_node:
        manifest["spec"]["addedNodeSelector"] = {"kubernetes.io/hostname": target_node}
    return custom().create_namespaced_custom_object(
        KUBEVIRT_GROUP, KUBEVIRT_VERSION, namespace,
        "virtualmachineinstancemigrations", manifest,
    )


# --- Descheduler -------------------------------------------------------------

def kubevirt_installed() -> bool:
    try:
        client.ApiextensionsV1Api(client.ApiClient()).read_custom_resource_definition(
            "virtualmachines.kubevirt.io"
        )
        return True
    except Exception:
        return False


def get_kubedescheduler() -> dict | None:
    try:
        return custom().get_namespaced_custom_object(
            "operator.openshift.io", "v1", DESCHEDULER_NS,
            "kubedeschedulers", "cluster",
        )
    except client.ApiException:
        return None


def patch_descheduler_eviction(total: int | None, node: int | None) -> dict:
    """Patch the KubeDescheduler CR's spec.evictionLimits (max migrations/run)."""
    limits = {}
    if total is not None:
        limits["total"] = int(total)
    if node is not None:
        limits["node"] = int(node)
    return custom().patch_namespaced_custom_object(
        "operator.openshift.io", "v1", DESCHEDULER_NS,
        "kubedeschedulers", "cluster", {"spec": {"evictionLimits": limits}},
    )


def get_hyperconverged() -> dict | None:
    try:
        return custom().get_namespaced_custom_object(
            HCO_GROUP, HCO_VERSION, HCO_NS, "hyperconvergeds", HCO_NAME
        )
    except client.ApiException:
        return None


def patch_hco_migration(
    parallel_cluster: int | None = None,
    parallel_node: int | None = None,
    allow_auto_converge: bool | None = None,
    allow_post_copy: bool | None = None,
) -> dict:
    """Patch HyperConverged spec.liveMigrationConfig.

    Beyond the parallelism caps, allowAutoConverge / allowPostCopy are the levers
    that let a busy VM's migration actually converge instead of timing out.
    """
    cfg = {}
    if parallel_cluster is not None:
        cfg["parallelMigrationsPerCluster"] = int(parallel_cluster)
    if parallel_node is not None:
        cfg["parallelOutboundMigrationsPerNode"] = int(parallel_node)
    if allow_auto_converge is not None:
        cfg["allowAutoConverge"] = bool(allow_auto_converge)
    if allow_post_copy is not None:
        cfg["allowPostCopy"] = bool(allow_post_copy)
    return custom().patch_namespaced_custom_object(
        HCO_GROUP, HCO_VERSION, HCO_NS, "hyperconvergeds", HCO_NAME,
        {"spec": {"liveMigrationConfig": cfg}},
    )


def descheduler_pod_logs(tail: int = 200) -> str:
    """Return recent descheduler pod logs (the `app=descheduler` deployment)."""
    pods = core().list_namespaced_pod(
        DESCHEDULER_NS, label_selector="app=descheduler"
    ).items
    if not pods:
        # Fall back to any pod in the namespace whose name starts with cluster.
        pods = [
            p for p in core().list_namespaced_pod(DESCHEDULER_NS).items
            if p.metadata.name.startswith("cluster")
        ]
    chunks = []
    for p in pods:
        try:
            log = core().read_namespaced_pod_log(
                p.metadata.name, DESCHEDULER_NS, tail_lines=tail
            )
            chunks.append(f"### pod/{p.metadata.name}\n{log}")
        except client.ApiException as exc:
            chunks.append(f"### pod/{p.metadata.name}\n<error reading logs: {exc.reason}>")
    return "\n\n".join(chunks) if chunks else "<no descheduler pod found>"


# --- Console URL -------------------------------------------------------------

@functools.lru_cache(maxsize=1)
def console_base_url() -> str:
    """Discover the web console base URL from the cluster, env override wins."""
    override = os.environ.get("CONSOLE_BASE_URL")
    if override:
        return override.rstrip("/")
    try:
        cm = core().read_namespaced_config_map(CONSOLE_CM_NAME, CONSOLE_CM_NS)
        url = (cm.data or {}).get("consoleURL", "")
        if url:
            return url.rstrip("/")
    except client.ApiException:
        pass
    return ""


def namespace_events(namespace: str, limit: int = 100) -> list[dict]:
    """Recent events in the test namespace (migration / eviction signals)."""
    items = core().list_namespaced_event(namespace, limit=limit).items
    out = []
    for e in items:
        out.append(
            {
                "time": (e.last_timestamp or e.event_time or e.metadata.creation_timestamp).isoformat()
                if (e.last_timestamp or e.event_time or e.metadata.creation_timestamp) else None,
                "type": e.type,
                "reason": e.reason,
                "object": f"{e.involved_object.kind}/{e.involved_object.name}",
                "message": e.message,
            }
        )
    return out


def node_of_vmi(vmi: dict) -> str | None:
    return (vmi.get("status") or {}).get("nodeName")
