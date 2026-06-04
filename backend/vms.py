"""
Build KubeVirt VirtualMachine / VirtualMachinePool manifests for the tester.

Every VM boots a Fedora containerDisk and, via cloud-init, drops the in-guest
stress agent (guest-agent/stress_agent.py) onto disk and runs it as a systemd
service. The agent polls this controller for its target stress level, so the
GUI sliders translate directly into real host CPU/RAM pressure that the
OpenShift descheduler reads back out of Prometheus.
"""

from __future__ import annotations

import base64
import os
import textwrap

import yaml

# Default Fedora containerdisk — ships python3, cloud-init, systemd.
DEFAULT_IMAGE = os.environ.get(
    "VM_CONTAINER_DISK", "quay.io/containerdisks/fedora:40"
)
# Default guest login baked into cloud-init (override per-create from the GUI).
DEFAULT_GUEST_USER = os.environ.get("VM_GUEST_USER", "fedora")
DEFAULT_GUEST_PASSWORD = os.environ.get("VM_GUEST_PASSWORD", "fedora")
GUEST_AGENT_PATH = os.environ.get(
    "GUEST_AGENT_PATH",
    os.path.join(os.path.dirname(os.path.dirname(__file__)), "guest-agent", "stress_agent.py"),
)

# Label every object we create so we can find/clean them up and so the GUI can
# filter the cluster down to just our test workload.
APP_LABELS = {
    "app.kubernetes.io/part-of": "descheduler-vm-tester",
    "app.kubernetes.io/managed-by": "descheduler-vm-tester",
}


def _agent_source() -> str:
    with open(GUEST_AGENT_PATH) as f:
        return f.read()


def _credentials(cfg: dict, user: str, password: str) -> None:
    """Add console/SSH login to the cloud-config (in place)."""
    if not password:
        return
    cfg["ssh_pwauth"] = True
    cfg["chpasswd"] = {"expire": False}
    if not user or user == "fedora":
        # Set the password on the image's built-in default user.
        cfg["password"] = password
    else:
        # Create a passworded sudo user alongside the default.
        cfg["users"] = [
            "default",
            {
                "name": user,
                "groups": ["wheel"],
                "sudo": "ALL=(ALL) NOPASSWD:ALL",
                "lock_passwd": False,
                "plain_text_passwd": password,
            },
        ]


def _cloud_init_user_data(
    controller_url: str,
    guest_user: str = DEFAULT_GUEST_USER,
    guest_password: str = DEFAULT_GUEST_PASSWORD,
) -> str:
    """cloud-config that sets guest credentials and installs the stress agent."""
    agent_b64 = base64.b64encode(_agent_source().encode()).decode()
    unit = textwrap.dedent(
        f"""\
        [Unit]
        Description=Descheduler VM Tester stress agent
        After=network-online.target
        Wants=network-online.target

        [Service]
        Environment=CONTROLLER_URL={controller_url}
        Environment=STRESS_POLL_INTERVAL=5
        ExecStart=/usr/bin/python3 /opt/stress-agent/stress_agent.py
        Restart=always
        RestartSec=5

        [Install]
        WantedBy=multi-user.target
        """
    )
    unit_b64 = base64.b64encode(unit.encode()).decode()
    cfg: dict = {
        "write_files": [
            {"path": "/opt/stress-agent/stress_agent.py", "permissions": "0755",
             "encoding": "b64", "content": agent_b64},
            {"path": "/etc/systemd/system/stress-agent.service", "permissions": "0644",
             "encoding": "b64", "content": unit_b64},
        ],
        "runcmd": [
            ["systemctl", "daemon-reload"],
            ["systemctl", "enable", "--now", "stress-agent.service"],
        ],
    }
    _credentials(cfg, guest_user, guest_password)
    # width=huge prevents PyYAML from line-wrapping the base64 blobs (which would
    # corrupt them); the leading #cloud-config marker is required by cloud-init.
    return "#cloud-config\n" + yaml.safe_dump(cfg, default_flow_style=False, width=10**9)


def build_userdata_secret(
    secret_name: str,
    namespace: str,
    controller_url: str,
    guest_user: str = DEFAULT_GUEST_USER,
    guest_password: str = DEFAULT_GUEST_PASSWORD,
) -> dict:
    """A Secret holding the cloud-init userData.

    KubeVirt caps inline `cloudInitNoCloud.userData` at 2048 bytes; our
    base64'd agent is larger, so the agent ships via `userDataSecretRef`.
    """
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": secret_name, "namespace": namespace, "labels": dict(APP_LABELS)},
        "stringData": {
            "userdata": _cloud_init_user_data(controller_url, guest_user, guest_password)
        },
    }


_MEM_UNITS = {
    "Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4,
    "K": 1000, "M": 1000**2, "G": 1000**3, "T": 1000**4,
}


def _q_to_bytes(q: str) -> int:
    q = str(q).strip()
    for u, m in sorted(_MEM_UNITS.items(), key=lambda x: -len(x[0])):
        if q.endswith(u):
            return int(float(q[: -len(u)]) * m)
    return int(float(q))


def _scale_mem(memory: str, ratio: float) -> str:
    """Memory request = guest memory / overcommit ratio, as a Mi quantity."""
    b = int(_q_to_bytes(memory) / max(ratio, 1e-9))
    return f"{max(1, b // (1024 * 1024))}Mi"


def _domain_resources(cpu_cores: int, memory: str, cpu_overcommit: float, mem_overcommit: float) -> dict:
    """Build domain.resources + (when overcommitting memory) domain.memory.

    Overcommit lowers the node *requests* below what the guest sees, so more VMs
    pack onto a node than physically fit — exactly the pressure that makes the
    descheduler rebalance. A ratio of 1.0 reserves the full amount (no overcommit).
    """
    requests = {}
    extra = {}
    if mem_overcommit and mem_overcommit > 1:
        # Guest still sees the full memory; the node only reserves memory/ratio.
        extra["memory"] = {"guest": memory}
        requests["memory"] = _scale_mem(memory, mem_overcommit)
    else:
        requests["memory"] = memory
    if cpu_overcommit and cpu_overcommit > 1:
        requests["cpu"] = f"{max(1, int(cpu_cores * 1000 / cpu_overcommit))}m"
    return {"resources": {"requests": requests}, **extra}


def _vm_spec_template(name: str, secret_name: str, cpu_cores: int, memory: str, image: str,
                      cpu_overcommit: float = 1.0, mem_overcommit: float = 1.0) -> dict:
    """The shared VM spec.template used by both VMs and VMPools."""
    return {
        "metadata": {
            "labels": {
                **APP_LABELS,
                "kubevirt.io/domain": name,
                # Descheduler / KubeVirt eviction relies on the VMI being
                # evictable; live migration is the default action.
            }
        },
        "spec": {
            "domain": {
                "cpu": {"cores": cpu_cores},
                **_domain_resources(cpu_cores, memory, cpu_overcommit, mem_overcommit),
                "devices": {
                    "disks": [
                        {"name": "rootdisk", "disk": {"bus": "virtio"}},
                        {"name": "cloudinit", "disk": {"bus": "virtio"}},
                    ],
                    "interfaces": [{"name": "default", "masquerade": {}}],
                    "rng": {},
                },
            },
            # evictionStrategy LiveMigrate is what makes the descheduler migrate
            # rather than kill the VM when it relieves an overutilised node.
            "evictionStrategy": "LiveMigrate",
            "networks": [{"name": "default", "pod": {}}],
            "terminationGracePeriodSeconds": 30,
            "volumes": [
                {"name": "rootdisk", "containerDisk": {"image": image, "imagePullPolicy": "Always"}},
                {
                    "name": "cloudinit",
                    # NB: the JSON field is `secretRef` (KubeVirt's Go field
                    # UserDataSecretRef carries json tag `secretRef`).
                    "cloudInitNoCloud": {"secretRef": {"name": secret_name}},
                },
            ],
        },
    }


def build_vm(
    name: str,
    namespace: str,
    secret_name: str,
    cpu_cores: int = 1,
    memory: str = "2Gi",
    image: str = DEFAULT_IMAGE,
    cpu_overcommit: float = 1.0,
    mem_overcommit: float = 1.0,
) -> dict:
    return {
        "apiVersion": "kubevirt.io/v1",
        "kind": "VirtualMachine",
        "metadata": {"name": name, "namespace": namespace, "labels": dict(APP_LABELS)},
        "spec": {
            "runStrategy": "Always",
            "template": _vm_spec_template(
                name, secret_name, cpu_cores, memory, image, cpu_overcommit, mem_overcommit
            ),
        },
    }


def build_vmpool(
    name: str,
    namespace: str,
    secret_name: str,
    replicas: int = 3,
    cpu_cores: int = 1,
    memory: str = "2Gi",
    image: str = DEFAULT_IMAGE,
    cpu_overcommit: float = 1.0,
    mem_overcommit: float = 1.0,
) -> dict:
    template = _vm_spec_template(
        name, secret_name, cpu_cores, memory, image, cpu_overcommit, mem_overcommit
    )
    return {
        "apiVersion": "pool.kubevirt.io/v1alpha1",
        "kind": "VirtualMachinePool",
        "metadata": {"name": name, "namespace": namespace, "labels": dict(APP_LABELS)},
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": {"kubevirt.io/vmpool": name}},
            "virtualMachineTemplate": {
                "metadata": {
                    "labels": {**APP_LABELS, "kubevirt.io/vmpool": name}
                },
                "spec": {
                    "runStrategy": "Always",
                    "template": template,
                },
            },
        },
    }
