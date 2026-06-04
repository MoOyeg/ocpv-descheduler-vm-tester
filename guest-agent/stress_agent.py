#!/usr/bin/env python3
"""
OCP-V Descheduler VM Tester — in-guest stress agent.

This script is injected into each test VM via cloud-init (see backend/vms.py).
It runs entirely with the Python 3 stdlib that ships in every cloud image —
no dnf/yum installs, no stress-ng — so it works on air-gapped clusters.

What it does
------------
* Every POLL_INTERVAL seconds it asks the controller backend what stress level
  this VM should currently apply:

      GET http://$CONTROLLER_URL/api/v1/stress?host=<hostname>
      -> {"cpu": 0-100, "memMB": <int>}

  `cpu` is a per-vCPU duty-cycle target (0 = idle, 100 = fully saturate every
  vCPU). The real host CPU consumed by the VM is what the OpenShift descheduler
  reads back out of Prometheus (node_cpu_seconds_total), so driving this up is
  what eventually trips `KubeVirtRelieveAndMigrate` into live-migrating the VM.

* It spawns one busy-loop worker per vCPU and duty-cycles them to hit the target
  CPU percentage, and allocates/touches `memMB` of RAM to create real memory
  pressure (touched so it is resident, not just reserved).

The agent is deliberately tiny and dependency-free; treat it as firmware.
"""

import json
import os
import signal
import socket
import sys
import time
import urllib.parse
import urllib.request
from multiprocessing import Process, Value, cpu_count

POLL_INTERVAL = float(os.environ.get("STRESS_POLL_INTERVAL", "5"))
CONTROLLER_URL = os.environ.get("CONTROLLER_URL", "").rstrip("/")
HOSTNAME = os.environ.get("STRESS_HOSTNAME") or socket.gethostname()
# Duty-cycle window. Smaller = smoother but more scheduler overhead.
WINDOW = 0.1


def cpu_worker(load: "Value"):
    """Burn CPU to `load.value` percent of one core using a busy/idle duty cycle."""
    while True:
        pct = max(0.0, min(100.0, load.value)) / 100.0
        if pct <= 0.0:
            time.sleep(WINDOW)
            continue
        busy = WINDOW * pct
        idle = WINDOW - busy
        end = time.perf_counter() + busy
        # Tight loop to consume the "busy" slice.
        x = 0
        while time.perf_counter() < end:
            x += 1  # noqa: F841  (work we intentionally throw away)
        if idle > 0:
            time.sleep(idle)


def mem_worker(target_mb: "Value"):
    """Hold and periodically touch `target_mb` MB so the pages stay resident."""
    block = bytearray()
    while True:
        want = int(max(0, target_mb.value)) * 1024 * 1024
        if want != len(block):
            try:
                block = bytearray(want)
            except MemoryError:
                # Back off if the guest can't satisfy the request.
                block = bytearray(max(0, want // 2))
        # Touch one byte per page so the kernel keeps them resident (RSS), which
        # is what shows up as node memory utilisation in Prometheus.
        for i in range(0, len(block), 4096):
            block[i] = 1
        time.sleep(1.0)


def fetch_target():
    """Return (cpu_pct, mem_mb) the controller wants this VM to apply."""
    if not CONTROLLER_URL:
        return None
    url = f"{CONTROLLER_URL}/api/v1/stress?host={urllib.parse.quote(HOSTNAME)}"
    try:
        with urllib.request.urlopen(url, timeout=POLL_INTERVAL) as resp:
            data = json.loads(resp.read().decode())
        return float(data.get("cpu", 0)), int(data.get("memMB", 0))
    except Exception as exc:  # network blips are expected; keep last value
        print(f"[stress-agent] poll failed: {exc}", file=sys.stderr, flush=True)
        return None


def report_status(cpu_pct, mem_mb):
    """Best-effort heartbeat so the GUI can show the agent is alive + its level."""
    if not CONTROLLER_URL:
        return
    payload = json.dumps(
        {"host": HOSTNAME, "cpu": cpu_pct, "memMB": mem_mb, "vcpus": cpu_count()}
    ).encode()
    req = urllib.request.Request(
        f"{CONTROLLER_URL}/api/v1/stress/report",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=POLL_INTERVAL).read()
    except Exception:
        pass


def main():
    ncpu = cpu_count()
    cpu_load = Value("d", 0.0)
    mem_target = Value("i", 0)

    workers = [Process(target=cpu_worker, args=(cpu_load,), daemon=True) for _ in range(ncpu)]
    workers.append(Process(target=mem_worker, args=(mem_target,), daemon=True))
    for w in workers:
        w.start()

    def shutdown(*_):
        for w in workers:
            w.terminate()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    print(
        f"[stress-agent] host={HOSTNAME} vcpus={ncpu} controller={CONTROLLER_URL or '(unset)'}",
        flush=True,
    )

    cur_cpu, cur_mem = 0.0, 0
    while True:
        target = fetch_target()
        if target is not None:
            cur_cpu, cur_mem = target
            cpu_load.value = cur_cpu
            mem_target.value = cur_mem
        report_status(cur_cpu, cur_mem)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
