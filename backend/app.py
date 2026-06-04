"""
OCP-V Descheduler VM Tester — controller / API server.

Serves the GUI and the REST API that:
  * creates the test VMs / VMPool (with the in-guest stress agent baked in),
  * feeds each VM its current stress target (sliders -> real host load),
  * surfaces per-node utilisation + headroom from Prometheus (what the
    descheduler actually reads),
  * surfaces live migrations + descheduler logs (the rebalancing signal),
  * hands users deep links into the OpenShift console.
"""

from __future__ import annotations

import os

import json

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from kubernetes import client

from . import console, descheduler, kube, vms
from .prometheus import Prometheus, node_utilization
from .stress import StressStore


def _member_of(vm_name: str, base: str) -> bool:
    """True if `vm_name` is a single-VM member of `base` (i.e. base-<integer>)."""
    if not vm_name.startswith(base + "-"):
        return False
    return vm_name[len(base) + 1:].isdigit()


def _api_error(exc: Exception, action: str) -> HTTPException:
    """Turn a Kubernetes ApiException into a clean HTTPException for the GUI.

    Surfaces the real status code (e.g. 409 already-exists, 403 forbidden) and
    the human message from the API response body, instead of a header dump.
    """
    if isinstance(exc, client.ApiException):
        msg = exc.reason or "error"
        try:
            msg = json.loads(exc.body).get("message", msg)
        except (ValueError, TypeError):
            pass
        status = exc.status if 400 <= (exc.status or 0) < 600 else 502
        return HTTPException(status, f"{action}: {msg}")
    return HTTPException(502, f"{action}: {exc}")


def _pod_namespace() -> str:
    path = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
    if os.path.exists(path):
        with open(path) as f:
            return f.read().strip()
    return "default"


TEST_NAMESPACE = os.environ.get("TEST_NAMESPACE") or _pod_namespace()
# In-cluster Service address the guest agents poll. MUST be set in the
# Deployment to the tester's own Service DNS (e.g. http://svc.ns.svc:8080).
CONTROLLER_URL = os.environ.get("CONTROLLER_URL", "")
FRONTEND_DIR = os.environ.get(
    "FRONTEND_DIR", os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend")
)

app = FastAPI(title="OCP-V Descheduler VM Tester")
prom = Prometheus()
store = StressStore(TEST_NAMESPACE)


# --- health ------------------------------------------------------------------
@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/readyz")
def readyz():
    return {"ok": True, "namespace": TEST_NAMESPACE, "controllerUrl": CONTROLLER_URL}


# --- agent-facing stress endpoints ------------------------------------------
@app.get("/api/v1/stress")
def get_stress(host: str = Query(...)):
    """Polled by the in-guest agent every few seconds."""
    lvl = store.resolve(host)
    return {"cpu": lvl.cpu, "memMB": lvl.memMB}


@app.post("/api/v1/stress/report")
def post_report(payload: dict = Body(...)):
    store.report(
        host=payload.get("host", ""),
        cpu=float(payload.get("cpu", 0)),
        memMB=int(payload.get("memMB", 0)),
        vcpus=int(payload.get("vcpus", 1)),
    )
    return {"ok": True}


# --- GUI-facing stress control ----------------------------------------------
@app.get("/api/v1/stress/state")
def stress_state():
    return store.snapshot()


@app.post("/api/v1/stress")
def set_stress(payload: dict = Body(...)):
    cpu = float(payload.get("cpu", 0))
    mem = int(payload.get("memMB", 0))
    host = payload.get("host")
    if host:
        store.set_override(host, cpu, mem)
    else:
        store.set_default(cpu, mem)
    return {"ok": True}


@app.delete("/api/v1/stress/{host}")
def clear_stress(host: str):
    store.clear_override(host)
    return {"ok": True}


# --- cluster views -----------------------------------------------------------
@app.get("/api/v1/nodes")
def nodes():
    try:
        return node_utilization(prom)
    except Exception as exc:
        raise HTTPException(502, f"prometheus query failed: {exc}")


@app.get("/api/v1/vms")
def list_vms():
    return descheduler.vm_view(TEST_NAMESPACE)


@app.get("/api/v1/migrations")
def migrations():
    return descheduler.migration_view(TEST_NAMESPACE)


@app.get("/api/v1/descheduler")
def descheduler_status():
    return descheduler.descheduler_status()


@app.get("/api/v1/descheduler/logs")
def descheduler_logs(tail: int = 200):
    return {"logs": kube.descheduler_pod_logs(tail=tail)}


@app.get("/api/v1/limits")
def get_limits():
    """Current migration limits: descheduler evictionLimits + HCO liveMigrationConfig."""
    cr = kube.get_kubedescheduler() or {}
    ev = (cr.get("spec", {}) or {}).get("evictionLimits", {}) or {}
    hco = kube.get_hyperconverged() or {}
    lm = (hco.get("spec", {}) or {}).get("liveMigrationConfig", {}) or {}
    return {
        "descheduler": {
            "installed": bool(cr),
            "total": ev.get("total"),
            "node": ev.get("node"),
        },
        "liveMigration": {
            "installed": bool(hco),
            "parallelMigrationsPerCluster": lm.get("parallelMigrationsPerCluster"),
            "parallelOutboundMigrationsPerNode": lm.get("parallelOutboundMigrationsPerNode"),
            "allowAutoConverge": lm.get("allowAutoConverge"),
            "allowPostCopy": lm.get("allowPostCopy"),
        },
    }


@app.post("/api/v1/limits")
def set_limits(payload: dict = Body(...)):
    """Patch eviction limits and/or live-migration parallelism.

    Body (any subset): evictionTotal, evictionNode, parallelCluster, parallelNode.
    """
    result = {}
    try:
        if "evictionTotal" in payload or "evictionNode" in payload:
            kube.patch_descheduler_eviction(
                payload.get("evictionTotal"), payload.get("evictionNode")
            )
            result["descheduler"] = "patched"
        hco_keys = {"parallelCluster", "parallelNode", "allowAutoConverge", "allowPostCopy"}
        if hco_keys & payload.keys():
            kube.patch_hco_migration(
                parallel_cluster=payload.get("parallelCluster"),
                parallel_node=payload.get("parallelNode"),
                allow_auto_converge=payload.get("allowAutoConverge"),
                allow_post_copy=payload.get("allowPostCopy"),
            )
            result["liveMigration"] = "patched"
    except Exception as exc:
        raise _api_error(exc, "could not patch limits")
    return result or {"noop": True}


@app.get("/api/v1/events")
def events():
    return kube.namespace_events(TEST_NAMESPACE)


@app.get("/api/v1/links")
def links():
    return console.all_links(TEST_NAMESPACE)


@app.get("/api/v1/config")
def config():
    return {
        "namespace": TEST_NAMESPACE,
        "controllerUrl": CONTROLLER_URL,
        "kubevirt": kube.kubevirt_installed(),
        "consoleBase": kube.console_base_url(),
        "guestUser": vms.DEFAULT_GUEST_USER,
        "guestPassword": vms.DEFAULT_GUEST_PASSWORD,
    }


# --- VM lifecycle ------------------------------------------------------------
@app.post("/api/v1/vms")
def create_vm(payload: dict = Body(...)):
    if not CONTROLLER_URL:
        raise HTTPException(
            500,
            "CONTROLLER_URL is not configured; guest agents would have nowhere to poll. "
            "Set it in the Deployment to the tester's Service DNS.",
        )
    kind = payload.get("kind", "vm")
    name = payload.get("name", "stress-vm")
    count = max(1, int(payload.get("replicas", 1)))  # pool size, or # of single VMs
    cpu_cores = int(payload.get("cpuCores", 1))
    memory = payload.get("memory", "2Gi")
    image = payload.get("image", vms.DEFAULT_IMAGE)
    cpu_oc = float(payload.get("cpuOvercommit", 1) or 1)
    mem_oc = float(payload.get("memOvercommit", 1) or 1)
    guest_user = payload.get("guestUser") or vms.DEFAULT_GUEST_USER
    guest_password = payload.get("guestPassword") or vms.DEFAULT_GUEST_PASSWORD

    # The agent's cloud-init ships via a Secret (KubeVirt caps inline userData
    # at 2048B). Create the VM/pool first, then the Secret owned by it so it's
    # garbage-collected with the workload. The secretRef resolves at VMI start,
    # so the ordering is safe.
    def _make_secret(owner_obj, secret_name):
        secret = vms.build_userdata_secret(
            secret_name, TEST_NAMESPACE, CONTROLLER_URL, guest_user, guest_password
        )
        kube.create_secret(TEST_NAMESPACE, secret, owner=kube.owner_ref(owner_obj))

    try:
        if kind == "pool":
            # Scale an existing pool, or create it. (Spec/overcommit changes only
            # take effect on first create; an existing pool is just rescaled.)
            if kube.get_vmpool(TEST_NAMESPACE, name):
                kube.scale_vmpool(TEST_NAMESPACE, name, count)
                return {"scaled": name, "replicas": count}
            manifest = vms.build_vmpool(
                name, TEST_NAMESPACE, f"{name}-cloudinit",
                replicas=count, cpu_cores=cpu_cores, memory=memory, image=image,
                cpu_overcommit=cpu_oc, mem_overcommit=mem_oc,
            )
            created = kube.create_vmpool(TEST_NAMESPACE, manifest)
            _make_secret(created, f"{name}-cloudinit")
            return created

        # Single VMs: reconcile the suffixed set name-0..name-(count-1) to `count`
        # — create the missing ones, delete any extras (dynamic scale up/down).
        desired = {f"{name}-{i}" for i in range(count)}
        existing = {
            v["metadata"]["name"] for v in kube.list_vms(TEST_NAMESPACE)
            # Only standalone VMs — never touch pool-owned members (a pool's VMs
            # are also named base-<n> but carry an ownerReference).
            if _member_of(v["metadata"]["name"], name) and not v["metadata"].get("ownerReferences")
        }
        made, removed = [], []
        for vmname in sorted(desired - existing):
            obj = kube.create_vm(
                TEST_NAMESPACE,
                vms.build_vm(vmname, TEST_NAMESPACE, f"{vmname}-cloudinit",
                             cpu_cores=cpu_cores, memory=memory, image=image,
                             cpu_overcommit=cpu_oc, mem_overcommit=mem_oc),
            )
            _make_secret(obj, f"{vmname}-cloudinit")
            made.append(vmname)
        for vmname in sorted(existing - desired):
            kube.delete_vm(TEST_NAMESPACE, vmname)
            store.forget(vmname)
            removed.append(vmname)
        return {"created": made, "removed": removed, "count": count}
    except Exception as exc:
        raise _api_error(exc, f"could not apply {kind} '{name}'")


@app.post("/api/v1/vms/{name}/migrate")
def migrate_vm(name: str, payload: dict = Body(default={})):
    """Live-migrate a VM, optionally to a specific node (body: {"node": "..."})."""
    node = (payload or {}).get("node") or None
    try:
        return kube.create_migration(TEST_NAMESPACE, name, node)
    except Exception as exc:
        raise _api_error(exc, f"could not migrate '{name}'")


@app.post("/api/v1/vms/{name}/eviction")
def vm_eviction(name: str, payload: dict = Body(default={})):
    """Protect/unprotect a VM from descheduler eviction (prefer-no-eviction)."""
    protect = bool((payload or {}).get("protect", True))
    try:
        return kube.set_vm_eviction_protection(TEST_NAMESPACE, name, protect)
    except Exception as exc:
        raise _api_error(exc, f"could not update eviction protection for '{name}'")


@app.delete("/api/v1/vms")
def delete_all_vms():
    """Remove every VM and VMPool this tester created in the namespace."""
    deleted = {"pools": [], "vms": []}
    # Delete pools first; their member VMs are garbage-collected with them.
    for p in kube.list_vmpools(TEST_NAMESPACE):
        nm = p["metadata"]["name"]
        try:
            kube.delete_vmpool(TEST_NAMESPACE, nm)
            deleted["pools"].append(nm)
        except Exception:
            pass
    # Then any standalone VMs (skip pool-owned ones already being GC'd).
    for v in kube.list_vms(TEST_NAMESPACE):
        meta = v["metadata"]
        if meta.get("ownerReferences"):
            continue
        nm = meta["name"]
        try:
            kube.delete_vm(TEST_NAMESPACE, nm)
            deleted["vms"].append(nm)
        except Exception:
            pass
    # Reset all stress control — no VMs remain.
    store.forget_all()
    return deleted


@app.delete("/api/v1/vms/{name}")
def delete_vm(name: str, kind: str = "vm"):
    try:
        if kind == "pool":
            kube.delete_vmpool(TEST_NAMESPACE, name)
            # Pool members are <name>-<n>; forget all their stress state.
            store.forget_prefix(f"{name}-")
            store.forget(name)
        else:
            kube.delete_vm(TEST_NAMESPACE, name)
            store.forget(name)
        return {"ok": True}
    except Exception as exc:
        raise _api_error(exc, f"could not delete {kind} '{name}'")


# --- aggregate snapshot (lets the GUI poll one endpoint) ---------------------
@app.get("/api/v1/summary")
def summary():
    out = {"namespace": TEST_NAMESPACE}
    try:
        out["nodes"] = node_utilization(prom)
    except Exception as exc:
        out["nodes"] = []
        out["nodesError"] = str(exc)
    out["vms"] = descheduler.vm_view(TEST_NAMESPACE)
    out["migrations"] = descheduler.migration_view(TEST_NAMESPACE)
    out["descheduler"] = descheduler.descheduler_status()
    out["stress"] = store.snapshot()
    return out


# --- frontend (mounted last so it doesn't shadow /api) -----------------------
@app.get("/")
def index():
    idx = os.path.join(FRONTEND_DIR, "index.html")
    if os.path.exists(idx):
        return FileResponse(idx)
    return JSONResponse({"error": "frontend not built"}, status_code=404)


if os.path.isdir(FRONTEND_DIR):
    app.mount("/ui", StaticFiles(directory=FRONTEND_DIR, html=True), name="ui")
