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


def node_utilization(prom: Prometheus) -> list[dict]:
    """Return per-node CPU/memory utilisation + headroom for the GUI.

    Each entry: {node, cpuUtil(0-1), cpuCores, cpuHeadroomCores,
                 memUtil(0-1), memTotalGB, memAvailGB, cpuPSI}
    """
    cpu_util = prom.scalar_by_node(Q_CPU_UTIL)
    cores = prom.scalar_by_node(Q_CPU_CORES)
    mem_total = prom.scalar_by_node(Q_MEM_TOTAL)
    mem_avail = prom.scalar_by_node(Q_MEM_AVAIL)
    psi = prom.scalar_by_node(Q_CPU_PSI)

    nodes = sorted(set(cpu_util) | set(mem_total))
    out = []
    for n in nodes:
        c_util = cpu_util.get(n, 0.0)
        c_cores = cores.get(n, 0.0)
        m_total = mem_total.get(n, 0.0)
        m_avail = mem_avail.get(n, 0.0)
        m_util = (1 - m_avail / m_total) if m_total else 0.0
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
            }
        )
    return out
