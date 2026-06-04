"""
Stress-level state store.

Holds the target CPU%/memory each VM should apply. There is a global default
(driven by the GUI "all VMs" master slider) plus optional per-host overrides
(per-VM sliders). The in-guest agents poll `resolve()`; the GUI reads `snapshot()`.

State is kept in memory and mirrored best-effort to a ConfigMap so it survives a
controller restart without forcing every VM back to zero.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from kubernetes import client

from . import kube


@dataclass
class Level:
    cpu: float = 0.0      # per-vCPU duty-cycle target, 0-100
    memMB: int = 0


@dataclass
class Report:
    cpu: float
    memMB: int
    vcpus: int
    ts: float = field(default_factory=time.time)


class StressStore:
    def __init__(self, namespace: str, cm_name: str = "descheduler-vm-tester-stress"):
        self._lock = threading.Lock()
        self._default = Level()
        self._overrides: dict[str, Level] = {}
        self._reports: dict[str, Report] = {}
        self._ns = namespace
        self._cm = cm_name
        self._load()

    # --- agent-facing -------------------------------------------------------
    def resolve(self, host: str) -> Level:
        with self._lock:
            return self._overrides.get(host, self._default)

    def report(self, host: str, cpu: float, memMB: int, vcpus: int) -> None:
        with self._lock:
            self._reports[host] = Report(cpu=cpu, memMB=memMB, vcpus=vcpus)

    # --- GUI-facing ---------------------------------------------------------
    def set_default(self, cpu: float, memMB: int) -> None:
        with self._lock:
            self._default = Level(cpu=cpu, memMB=memMB)
        self._save()

    def set_override(self, host: str, cpu: float, memMB: int) -> None:
        with self._lock:
            self._overrides[host] = Level(cpu=cpu, memMB=memMB)
        self._save()

    def clear_override(self, host: str) -> None:
        with self._lock:
            self._overrides.pop(host, None)
        self._save()

    def forget(self, host: str) -> None:
        """Drop a deleted VM's override *and* its agent heartbeat entirely."""
        with self._lock:
            self._overrides.pop(host, None)
            self._reports.pop(host, None)
        self._save()

    def forget_prefix(self, prefix: str) -> None:
        """Forget every host whose name starts with `prefix` (e.g. a pool's members)."""
        with self._lock:
            for h in [h for h in self._overrides if h.startswith(prefix)]:
                self._overrides.pop(h, None)
            for h in [h for h in self._reports if h.startswith(prefix)]:
                self._reports.pop(h, None)
        self._save()

    def forget_all(self) -> None:
        with self._lock:
            self._overrides.clear()
            self._reports.clear()
        self._save()

    def snapshot(self) -> dict:
        with self._lock:
            stale = time.time() - 20  # agents heartbeat every ~5s
            return {
                "default": vars(self._default),
                "overrides": {h: vars(l) for h, l in self._overrides.items()},
                "reports": {
                    h: {**vars(r), "alive": r.ts > stale}
                    for h, r in self._reports.items()
                },
            }

    # --- persistence (best effort) -----------------------------------------
    def _save(self) -> None:
        import json
        with self._lock:
            data = {
                "default": json.dumps(vars(self._default)),
                "overrides": json.dumps({h: vars(l) for h, l in self._overrides.items()}),
            }
        body = client.V1ConfigMap(
            metadata=client.V1ObjectMeta(name=self._cm, namespace=self._ns),
            data=data,
        )
        # Persistence is best-effort: it must never break a slider request, so
        # swallow everything (missing kubeconfig off-cluster, transient API
        # errors, etc.). A 404 means the CM doesn't exist yet -> create it.
        try:
            kube.core().replace_namespaced_config_map(self._cm, self._ns, body)
        except client.ApiException as exc:
            if exc.status == 404:
                try:
                    kube.core().create_namespaced_config_map(self._ns, body)
                except Exception:
                    pass
        except Exception:
            pass

    def _load(self) -> None:
        import json
        try:
            cm = kube.core().read_namespaced_config_map(self._cm, self._ns)
        except Exception:
            return
        data = cm.data or {}
        try:
            d = json.loads(data.get("default", "{}"))
            self._default = Level(cpu=float(d.get("cpu", 0)), memMB=int(d.get("memMB", 0)))
            for h, l in json.loads(data.get("overrides", "{}")).items():
                self._overrides[h] = Level(cpu=float(l.get("cpu", 0)), memMB=int(l.get("memMB", 0)))
        except (ValueError, TypeError):
            pass
