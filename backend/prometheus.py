"""
Prometheus / Thanos query client.

We talk to the in-cluster `thanos-querier` in `openshift-monitoring` using the
controller pod's ServiceAccount token. The SA is bound to the cluster
`cluster-monitoring-view` ClusterRole (see deploy/rbac.yaml), which is exactly
what's required to run PromQL against the platform monitoring stack.

The same metrics the OpenShift descheduler reads for its load-aware decisions
are surfaced here so the GUI shows the *node headroom the descheduler sees*.
"""

from __future__ import annotations

import os
import urllib.parse
from typing import Any

import requests

# In-cluster service address for the platform Thanos querier.
THANOS_URL = os.environ.get(
    "THANOS_URL", "https://thanos-querier.openshift-monitoring.svc:9091"
)
SA_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
SA_CA_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
# Thanos serves a self-signed serving cert; verify against the service CA if
# present, otherwise fall back to the SA CA bundle.
SERVICE_CA_PATH = os.environ.get("SERVICE_CA_PATH", "/etc/pki/service-ca/service-ca.crt")


def _token() -> str:
    tok = os.environ.get("PROM_TOKEN")
    if tok:
        return tok
    try:
        with open(SA_TOKEN_PATH) as f:
            return f.read().strip()
    except OSError:
        return ""


def _verify() -> Any:
    for path in (SERVICE_CA_PATH, SA_CA_PATH):
        if os.path.exists(path):
            return path
    # Last resort for dev/off-cluster use.
    return os.environ.get("PROM_INSECURE", "") == "" and SA_CA_PATH or False


class Prometheus:
    def __init__(self, url: str = THANOS_URL):
        self.url = url.rstrip("/")
        self.session = requests.Session()

    def query(self, promql: str) -> list[dict]:
        """Run an instant PromQL query, return the raw `result` list."""
        headers = {"Authorization": f"Bearer {_token()}"}
        params = {"query": promql}
        resp = self.session.get(
            f"{self.url}/api/v1/query",
            params=params,
            headers=headers,
            verify=_verify(),
            timeout=15,
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("status") != "success":
            raise RuntimeError(f"prometheus query failed: {body}")
        return body["data"]["result"]

    def scalar_by_node(self, promql: str) -> dict[str, float]:
        """Run a query that returns a per-node series, keyed by the node name.

        Accepts series labelled with either `instance` or `node`.
        """
        out: dict[str, float] = {}
        for series in self.query(promql):
            metric = series.get("metric", {})
            node = metric.get("node") or metric.get("instance") or metric.get("exported_instance")
            if not node:
                continue
            try:
                out[node] = float(series["value"][1])
            except (KeyError, ValueError, IndexError):
                continue
        return out


# --- Node-utilisation queries ------------------------------------------------
# These mirror the signals the descheduler's devActualUtilizationProfile uses,
# so the "headroom" the GUI shows is the headroom that drives migration.

# Normalised 0-1 CPU utilisation per node (same shape the descheduler skill
# recommends for devActualUtilizationProfile to avoid the >1 cores problem).
Q_CPU_UTIL = '1 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[2m]))'
Q_CPU_CORES = "count by (instance) (node_cpu_seconds_total{mode='idle'})"
Q_MEM_TOTAL = "node_memory_MemTotal_bytes"
Q_MEM_AVAIL = "node_memory_MemAvailable_bytes"
# PSI — required by KubeVirtRelieveAndMigrate; shown so users can confirm it's live.
Q_CPU_PSI = "rate(node_pressure_cpu_waiting_seconds_total[1m])"

# --- Scheduler's view: pod requests vs allocatable (kube-state-metrics) -------
# What the *kube-scheduler* reserved on each node, not what's actually used.
# Showing both side-by-side is how overcommit becomes visible: with VM CPU/mem
# overcommit, requests sit well below actual utilisation. Only count requests
# from non-terminated pods so the numbers match `oc describe node`.
_RUNNING = 'max by (namespace, pod) (kube_pod_status_phase{phase=~"Running|Pending"} == 1)'
Q_CPU_REQ = (
    'sum by (node) (kube_pod_container_resource_requests{resource="cpu"}'
    f" * on (namespace, pod) group_left() {_RUNNING})"
)
Q_MEM_REQ = (
    'sum by (node) (kube_pod_container_resource_requests{resource="memory"}'
    f" * on (namespace, pod) group_left() {_RUNNING})"
)
Q_CPU_ALLOC = 'kube_node_status_allocatable{resource="cpu"}'
Q_MEM_ALLOC = 'kube_node_status_allocatable{resource="memory"}'


def node_utilization(prom: Prometheus) -> list[dict]:
    """Return per-node CPU/memory utilisation + requests + headroom for the GUI.

    Each entry mixes the two views that matter for overcommit:
      * actual utilisation (what the load-aware descheduler reads):
        cpuUtil(0-1), cpuCores, cpuHeadroomCores, memUtil(0-1),
        memTotalGB, memAvailGB, cpuPSI
      * scheduler requests (what kube-scheduler reserved):
        cpuReqUtil(0-1), cpuReqCores, cpuAllocCores,
        memReqUtil(0-1), memReqGB, memAllocGB
    """
    cpu_util = prom.scalar_by_node(Q_CPU_UTIL)
    cores = prom.scalar_by_node(Q_CPU_CORES)
    mem_total = prom.scalar_by_node(Q_MEM_TOTAL)
    mem_avail = prom.scalar_by_node(Q_MEM_AVAIL)
    psi = prom.scalar_by_node(Q_CPU_PSI)
    cpu_req = prom.scalar_by_node(Q_CPU_REQ)
    mem_req = prom.scalar_by_node(Q_MEM_REQ)
    cpu_alloc = prom.scalar_by_node(Q_CPU_ALLOC)
    mem_alloc = prom.scalar_by_node(Q_MEM_ALLOC)

    nodes = sorted(set(cpu_util) | set(mem_total) | set(cpu_alloc))
    out = []
    for n in nodes:
        c_util = cpu_util.get(n, 0.0)
        c_cores = cores.get(n, 0.0)
        m_total = mem_total.get(n, 0.0)
        m_avail = mem_avail.get(n, 0.0)
        m_util = (1 - m_avail / m_total) if m_total else 0.0
        c_req = cpu_req.get(n, 0.0)            # cores
        c_alloc = cpu_alloc.get(n, 0.0)        # allocatable cores
        m_req = mem_req.get(n, 0.0)            # bytes
        m_alloc = mem_alloc.get(n, 0.0)        # allocatable bytes
        out.append(
            {
                "node": n,
                "cpuUtil": round(c_util, 4),
                "cpuCores": round(c_cores, 1),
                "cpuHeadroomCores": round(max(0.0, (1 - c_util) * c_cores), 2),
                "memUtil": round(m_util, 4),
                "memTotalGB": round(m_total / 1e9, 1),
                "memAvailGB": round(m_avail / 1e9, 1),
                "cpuPSI": round(psi.get(n, 0.0), 4),
                "cpuReqUtil": round(c_req / c_alloc, 4) if c_alloc else 0.0,
                "cpuReqCores": round(c_req, 2),
                "cpuAllocCores": round(c_alloc, 1),
                "memReqUtil": round(m_req / m_alloc, 4) if m_alloc else 0.0,
                "memReqGB": round(m_req / 1e9, 1),
                "memAllocGB": round(m_alloc / 1e9, 1),
            }
        )
    return out
