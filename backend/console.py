"""
Build OpenShift web-console deep links so the GUI can hand users straight to
the relevant cluster view (VM, node, descheduler logs, metrics query browser).
"""

from __future__ import annotations

import urllib.parse

from . import kube

DESCHEDULER_NS = kube.DESCHEDULER_NS


def _base() -> str:
    return kube.console_base_url()


def vm(namespace: str, name: str) -> str:
    return f"{_base()}/k8s/ns/{namespace}/kubevirt.io~v1~VirtualMachine/{name}"


def vmi(namespace: str, name: str) -> str:
    return f"{_base()}/k8s/ns/{namespace}/kubevirt.io~v1~VirtualMachineInstance/{name}"


def migration(namespace: str, name: str) -> str:
    return f"{_base()}/k8s/ns/{namespace}/kubevirt.io~v1~VirtualMachineInstanceMigration/{name}"


def node(name: str) -> str:
    return f"{_base()}/k8s/cluster/nodes/{name}"


def descheduler_cr() -> str:
    return (
        f"{_base()}/k8s/ns/{DESCHEDULER_NS}/"
        f"operator.openshift.io~v1~KubeDescheduler/cluster"
    )


def descheduler_pods() -> str:
    return f"{_base()}/k8s/ns/{DESCHEDULER_NS}/pods"


def metrics_query(promql: str) -> str:
    """Link to the console's Observe -> Metrics query browser pre-filled."""
    return f"{_base()}/monitoring/query-browser?query0={urllib.parse.quote(promql)}"


def all_links(namespace: str) -> dict:
    """Static, namespace-scoped links the GUI shows in its 'Console' panel."""
    from .prometheus import Q_CPU_UTIL

    return {
        "consoleBase": _base(),
        "deschedulerCR": descheduler_cr(),
        "deschedulerPods": descheduler_pods(),
        "vmList": f"{_base()}/k8s/ns/{namespace}/kubevirt.io~v1~VirtualMachine",
        "migrationList": f"{_base()}/k8s/ns/{namespace}/kubevirt.io~v1~VirtualMachineInstanceMigration",
        "nodes": f"{_base()}/k8s/cluster/nodes",
        "nodeCpuMetric": metrics_query(Q_CPU_UTIL),
    }
