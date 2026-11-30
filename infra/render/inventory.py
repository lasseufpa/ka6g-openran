"""The kubespray inventory, generated from the cluster description.

This module replaces the hand-maintained ``k8s/inventory/<name>/`` tree.  It owns
exactly seven files and never touches anything else in an inventory directory
(the stock cloud-provider / CNI templates kubespray ships are left alone, since
they are inert).

**Why the defaults are restated.**  ``_PINNED_*`` below is kubespray's sample
content at the pinned submodule revision, copied verbatim.  Normally that would
be an anti-pattern -- restating a default freezes you to it.  Here it is the
point: a reinstall must produce the cluster that is running today, so the
installer states the values instead of inheriting them from whatever the
submodule happens to default to after the next bump.  Values that come from the
config (CIDRs, CNI interface, anonymous auth, sysctl, the registry) override the
pinned copy.

``tests/test_infra_render.py`` renders ``infra/clusters/ka6g-live.yaml`` and
asserts that every key of the committed inventory is reproduced with the same
value -- i.e. regeneration only adds, and never changes, what the live cluster
runs with.
"""

from __future__ import annotations

from typing import Any

from ..config import Infra

# --------------------------------------------------------------------------- #
# Pinned kubespray content (verbatim from the inventory the live cluster uses)
# --------------------------------------------------------------------------- #

_PINNED_ALL: dict[str, Any] = {
    "bin_dir": "/usr/local/bin",
    "loadbalancer_apiserver_port": 6443,
    "loadbalancer_apiserver_healthcheck_port": 8081,
    "no_proxy_exclude_workers": False,
    "kube_webhook_token_auth": False,
    "kube_webhook_token_auth_url_skip_tls_verify": False,
    "ntp_enabled": False,
    "ntp_manage_config": False,
    "ntp_servers": [
        "0.pool.ntp.org iburst",
        "1.pool.ntp.org iburst",
        "2.pool.ntp.org iburst",
        "3.pool.ntp.org iburst",
    ],
    "unsafe_show_logs": False,
    "allow_unsupported_distribution_setup": False,
}

_PINNED_ETCD: dict[str, Any] = {
    "etcd_data_dir": "/var/lib/etcd",
    "etcd_deployment_type": "host",
}

_PINNED_K8S: dict[str, Any] = {
    "kube_config_dir": "/etc/kubernetes",
    "kube_script_dir": "{{ bin_dir }}/kubernetes-scripts",
    "kube_manifest_dir": "{{ kube_config_dir }}/manifests",
    "kube_cert_dir": "{{ kube_config_dir }}/ssl",
    "kube_token_dir": "{{ kube_config_dir }}/tokens",
    "local_release_dir": "/tmp/releases",
    "retry_stagger": 5,
    "kube_owner": "kube",
    "kube_cert_group": "kube-cert",
    "kube_log_level": 2,
    "credentials_dir": "{{ inventory_dir }}/credentials",
    "kube_network_plugin_multus": True,
    "kube_network_node_prefix": 24,
    "kube_service_addresses_ipv6": "fd85:ee78:d8a6:8607::1000/116",
    "kube_pods_subnet_ipv6": "fd85:ee78:d8a6:8607::1:0000/112",
    "kube_network_node_prefix_ipv6": 120,
    "kube_apiserver_ip": (
        "{{ kube_service_subnets.split(',') | first | ansible.utils.ipaddr('net') "
        "| ansible.utils.ipaddr(1) | ansible.utils.ipaddr('address') }}"
    ),
    "kube_apiserver_port": 6443,
    "kube_proxy_mode": "ipvs",
    "kube_proxy_strict_arp": False,
    "kube_proxy_nodeport_addresses": (
        "{%- if kube_proxy_nodeport_addresses_cidr is defined -%} "
        "[{{ kube_proxy_nodeport_addresses_cidr }}] "
        "{%- else -%} [] {%- endif -%}"
    ),
    "kube_override_hostname": "{{ inventory_hostname }}",
    "kube_encrypt_secret_data": False,
    "cluster_name": "cluster.local",
    "ndots": 2,
    "dns_mode": "coredns",
    "enable_nodelocaldns": True,
    "enable_nodelocaldns_secondary": False,
    "nodelocaldns_ip": "169.254.25.10",
    "nodelocaldns_health_port": 9254,
    "nodelocaldns_second_health_port": 9256,
    "nodelocaldns_bind_metrics_host_ip": False,
    "nodelocaldns_secondary_skew_seconds": 5,
    "enable_coredns_k8s_external": False,
    "coredns_k8s_external_zone": "k8s_external.local",
    "enable_coredns_k8s_endpoint_pod_names": False,
    "resolvconf_mode": "host_resolvconf",
    "deploy_netchecker": False,
    "skydns_server": (
        "{{ kube_service_subnets.split(',') | first | ansible.utils.ipaddr('net') "
        "| ansible.utils.ipaddr(3) | ansible.utils.ipaddr('address') }}"
    ),
    "skydns_server_secondary": (
        "{{ kube_service_subnets.split(',') | first | ansible.utils.ipaddr('net') "
        "| ansible.utils.ipaddr(4) | ansible.utils.ipaddr('address') }}"
    ),
    "dns_domain": "{{ cluster_name }}",
    "container_manager": "containerd",
    "kata_containers_enabled": False,
    "kubeadm_certificate_key": (
        "{{ lookup('password', credentials_dir + '/kubeadm_certificate_key.creds "
        "length=64 chars=hexdigits') | lower }}"
    ),
    "k8s_image_pull_policy": "IfNotPresent",
    "kubernetes_audit": False,
    "default_kubelet_config_dir": "{{ kube_config_dir }}/dynamic_kubelet_dir",
    "volume_cross_zone_attachment": False,
    "persistent_volumes_enabled": False,
    "event_ttl_duration": "1h0m0s",
    "auto_renew_certificates": False,
    "kubeadm_patches_dir": "{{ kube_config_dir }}/patches",
    "kubeadm_patches": [],
    "remove_anonymous_access": False,
}

_PINNED_CONTROL_PLANE: dict[str, Any] = {
    "kube_memory_reserved": "1Gi",
    "kube_cpu_reserved": "500m",
    "kube_ephemeral_storage_reserved": "2Gi",
    "kube_pid_reserved": "1000",
    "system_memory_reserved": "1Gi",
    "system_cpu_reserved": "500m",
    "system_ephemeral_storage_reserved": "2Gi",
    "system_pid_reserved": "1000",
}

_PINNED_ADDONS: dict[str, Any] = {
    "helm_enabled": True,
    "registry_enabled": True,
    "registry_namespace": "registry",
    "metrics_server_enabled": False,
    "local_path_provisioner_enabled": True,
    "local_path_provisioner_namespace": "local-path-storage",
    "local_path_provisioner_storage_class": "local-path",
    "local_path_provisioner_reclaim_policy": "Delete",
    "local_path_provisioner_claim_root": "/opt/local-path-provisioner/",
    "local_path_provisioner_is_default_storageclass": True,
    "local_volume_provisioner_enabled": False,
    "gateway_api_enabled": False,
    "ingress_alb_enabled": False,
    "cert_manager_enabled": False,
    "metallb_enabled": False,
    "metallb_speaker_enabled": "{{ metallb_enabled }}",
    "metallb_namespace": "metallb-system",
    "argocd_enabled": False,
    "kube_vip_enabled": False,
    "node_feature_discovery_enabled": False,
}

_PINNED_KUBE_OVN: dict[str, Any] = {
    "kube_ovn_network_type": "geneve",
    "kube_ovn_tunnel_type": "geneve",
    "kube_ovn_mtu": 1400,
    "kube_ovn_hw_offload": False,
    "kube_ovn_traffic_mirror": False,
    "kube_ovn_external_address": "8.8.8.8",
    "kube_ovn_external_address_ipv6": "2400:3200::1",
    "kube_ovn_external_dns": "alauda.cn",
    "kube_ovn_default_gateway_check": True,
    "kube_ovn_default_logical_gateway": True,
    "kube_ovn_node_switch_cidr": "100.64.0.0/16",
    "kube_ovn_node_switch_cidr_ipv6": "fd00:100:64::/64",
    "kube_ovn_default_vlan_id": 100,
    "kube_ovn_vlan_name": "product",
    "kube_ovn_pod_nic_type": "veth_pair",
    "kube_ovn_enable_lb": True,
    "kube_ovn_enable_np": True,
    "kube_ovn_enable_external_vpc": True,
    "kube_ovn_encap_checksum": True,
    "kube_ovn_enable_ssl": False,
    "kube_ovn_dpdk_enabled": False,
    "kube_ovn_ic_enable": False,
    "kube_ovn_ic_autoroute": True,
    "kube_ovn_ic_dbhost": "127.0.0.1",
    "kube_ovn_ic_zone": "kubernetes",
}


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #


def render(infra: Infra) -> dict[str, Any]:
    """Every inventory file, keyed by path relative to ``cluster.inventory_dir``."""
    return {
        "hosts.yaml": _hosts(infra),
        "group_vars/all/all.yml": _all(infra),
        "group_vars/all/etcd.yml": dict(_PINNED_ETCD),
        "group_vars/k8s_cluster/k8s-cluster.yml": _k8s_cluster(infra),
        "group_vars/k8s_cluster/kube_control_plane.yml": dict(_PINNED_CONTROL_PLANE),
        "group_vars/k8s_cluster/k8s-net-kube-ovn.yml": _kube_ovn(infra),
        "group_vars/k8s_cluster/addons.yml": _addons(infra),
    }


# --------------------------------------------------------------------------- #
# Sections
# --------------------------------------------------------------------------- #


def _hosts(infra: Infra) -> dict[str, Any]:
    hosts: dict[str, Any] = {}
    for node in infra.nodes.values():
        entry: dict[str, Any] = {
            "ansible_host": node.address,
            "ip": node.address,
            "access_ip": node.address,
            "ansible_user": infra.ssh.user,
            "ansible_python_interpreter": "/usr/bin/python3",
        }
        if infra.ssh.password:
            entry["ansible_password"] = infra.ssh.password
        if infra.ssh.become_password:
            entry["ansible_become_password"] = infra.ssh.become_password
            entry["ansible_become_method"] = "sudo"
        if infra.ssh.private_key:
            entry["ansible_ssh_private_key_file"] = infra.ssh.private_key
        if infra.ssh.port != 22:
            entry["ansible_port"] = infra.ssh.port
        if node.labels:
            entry["node_labels"] = dict(node.labels)
        hosts[node.name] = entry

    def group(predicate) -> dict[str, Any]:
        return {"hosts": {n.name: None for n in infra.nodes.values() if predicate(n)}}

    return {
        "all": {
            "hosts": hosts,
            "children": {
                "kube_control_plane": group(lambda n: n.has("control_plane")),
                "kube_node": group(lambda n: n.has("worker")),
                "etcd": group(lambda n: n.has("etcd")),
                "k8s_cluster": {
                    "children": {"kube_control_plane": None, "kube_node": None}
                },
                "calico_rr": {"hosts": {}},
            },
        }
    }


def _all(infra: Infra) -> dict[str, Any]:
    out = dict(_PINNED_ALL)
    # A VIP is not a node address, so it would not be in the API server's
    # certificate by default and every kubectl against it would fail TLS.
    if infra.cluster.api_address not in {n.address for n in infra.nodes.values()}:
        out["supplementary_addresses_in_ssl_keys"] = [infra.cluster.api_address]
    out["additional_sysctl"] = [
        {"name": name, "value": value}
        for name, value in infra.kubernetes.sysctl.items()
    ]
    # Pulls of images pushed to the in-cluster registry go over plain HTTP on a
    # NodePort.  Containerd refuses that unless the host is declared, and the
    # failure reads as "image not found".  The docker.io mirror is restated
    # because setting this list REPLACES kubespray's default entry.
    out["containerd_registries_mirrors"] = [
        {
            "prefix": "docker.io",
            "mirrors": [
                {
                    "host": "https://registry-1.docker.io",
                    "capabilities": ["pull", "resolve"],
                    "skip_verify": False,
                }
            ],
        },
        {
            "prefix": infra.registry_endpoint,
            "mirrors": [
                {
                    "host": f"http://{infra.registry_endpoint}",
                    "capabilities": ["pull", "resolve"],
                    "skip_verify": True,
                }
            ],
        },
    ]
    return out


def _k8s_cluster(infra: Infra) -> dict[str, Any]:
    out = dict(_PINNED_K8S)
    # Pinned instead of derived from the submodule (see the module docstring).
    out["kube_version"] = infra.cluster.kube_version
    out["kube_api_anonymous_auth"] = infra.kubernetes.anonymous_auth
    out["kube_network_plugin"] = infra.kubernetes.network_plugin
    out["kube_service_addresses"] = infra.kubernetes.service_cidr
    out["kube_pods_subnet"] = infra.kubernetes.pod_cidr
    return out


def _kube_ovn(infra: Infra) -> dict[str, Any]:
    out = dict(_PINNED_KUBE_OVN)
    out["kube_ovn_iface"] = infra.kubernetes.ovn_iface
    # The central pod has no nodeSelector of its own; this is the only knob.
    out["kube_ovn_central_deploy_node"] = infra.control_plane.name
    return out


def _addons(infra: Infra) -> dict[str, Any]:
    out = dict(_PINNED_ADDONS)
    out["registry_disk_size"] = infra.cluster.registry.size
    # Without these three the registry lands as ClusterIP:5000 on an emptyDir:
    # reachable only from inside the cluster, and its images die with the pod.
    out["registry_storage_class"] = infra.cluster.registry.storage_class
    out["registry_service_type"] = "NodePort"
    # A STRING on purpose: the role tests `registry_service_nodeport | length > 0`
    # (roles/kubernetes-apps/registry/tasks/main.yml), and `length` on an int is a
    # template error -- its own default is the empty string.
    out["registry_service_nodeport"] = str(infra.cluster.registry.node_port)
    return out
