# Kubernetes cluster (Kubespray)

This folder builds the **ka6g Kubernetes cluster** with
[Kubespray](https://kubespray.io/). It contains two things:

```
k8s/
├── kubespray/            # upstream Kubespray (git submodule) — DO NOT EDIT
└── inventory/
    └── ka6g-cluster/     # inventory of the ka6g cluster (this is the one we use)
        ├── hosts.yaml    # nodes and groups
        ├── group_vars/   # cluster settings (CNI, runtime, add-ons, ...)
        └── credentials/  # generated secrets (kubeadm certificate key)
```

Kubespray is a **submodule** and is used as-is. The cluster definition (nodes +
variables) lives in `inventory/`, *outside* the submodule, so nothing inside
`kubespray/` ever needs to be modified.

All playbooks are run **from inside `k8s/kubespray/`**, passing the inventory
with `-i ../inventory/ka6g-cluster/`.

> The active node list is `inventory/ka6g-cluster/hosts.yaml`. Edit that file to
> change the cluster. The upstream example inventories still live inside the
> submodule (`k8s/kubespray/inventory/{sample,local}`) if you need a reference.

> **The inventory is generated.** `inventory/ka6g-cluster/` is rendered from
> `infra/clusters/ka6g-live.yaml` by `python -m infra render`, and the seven files
> the installer owns (`hosts.yaml` and the `group_vars` it writes) carry a
> `do not edit` header. Change the cluster description instead — see
> [`../infra/README.md`](../infra/README.md). The manual procedure below still
> works, and is exactly what the installer automates.

---

## 1. Prerequisites

- SSH access with a passwordless `sudo` capable user to all nodes listed in
  `hosts.yaml`.
- Python **3.11+** and Ansible installed in a virtualenv (the Kubespray pinned
  Ansible, `requirements.txt`, needs Python 3.11+).
- `kubectl` on the machine running the playbooks (optional, for verifying).

```bash
# Create the venv (once)
python3 -m venv ~/kubespray-venv
source ~/kubespray-venv/bin/activate

# Install the Ansible version pinned by Kubespray (once)
cd k8s/kubespray
pip install -r requirements.txt
```

---

## 2. Create the cluster

Run the `cluster.yml` playbook against the ka6g inventory. `-b` enables `sudo`.

```bash
cd k8s/kubespray
source ~/kubespray-venv/bin/activate

ansible-playbook -i ../inventory/ka6g-cluster/ cluster.yml -b -v
```

If your SSH key is not the default one, add
`--private-key=~/.ssh/<your_key>`.

Verify when it finishes:

```bash
kubectl get nodes -o wide
kubectl get pods -A
```

### Reset (destroy) the cluster

Wipes Kubernetes from every node in the inventory (use with care):

```bash
ansible-playbook -i ../inventory/ka6g-cluster/ reset.yml -b
```

---

## 3. Scale and update nodes

Worker nodes are scaled with `scale.yml` (fast, only touches the new node).
Control-plane and etcd nodes are changed with `cluster.yml`, as noted below.

### Add a worker node

1. Add the node to `inventory/ka6g-cluster/hosts.yaml` — in **both** `all.hosts`
   and the `kube_node` group:

   ```yaml
   all:
     hosts:
       ka6g-dev-wk08:
         ansible_host: 10.10.61.100
         ip: 10.10.61.100
         access_ip: 10.10.61.100
     children:
       kube_node:
         hosts:
           ka6g-dev-wk08:
   ```

2. Run `scale.yml` from the Kubespray folder:

   ```bash
   cd k8s/kubespray
   ansible-playbook -i ../inventory/ka6g-cluster/ scale.yml -b -v
   ```

   To avoid touching the other nodes, limit it to the new node. First refresh
   the facts cache for the whole inventory, then run the playbook with `--limit`:

   ```bash
   ansible-playbook -i ../inventory/ka6g-cluster/ playbooks/facts.yml -b
   ansible-playbook -i ../inventory/ka6g-cluster/ scale.yml -b -v --limit ka6g-dev-wk08
   ```

### Remove a worker node

1. Drain/remove the node while it is **still in the inventory**:

   ```bash
   cd k8s/kubespray
   ansible-playbook -i ../inventory/ka6g-cluster/ remove-node.yml -b -v \
     -e node=ka6g-dev-wk08
   ```

   If the node is already offline, add
   `-e reset_nodes=false -e allow_ungraceful_removal=true` so the reset step is
   skipped.

2. Delete the node from `inventory/ka6g-cluster/hosts.yaml` (both `all.hosts`
   and `kube_node`).

### Replace a worker node

Add the new node with `scale.yml` (as above), then remove the old one with
`remove-node.yml`. Both nodes can be in the inventory at the same time.

### Add / remove a control-plane node

Append the new host to `kube_control_plane` (and `etcd`/`k8s_cluster` as needed)
in `hosts.yaml` and re-run the **full** playbook — `scale.yml` does **not** work
for control-plane nodes:

```bash
ansible-playbook -i ../inventory/ka6g-cluster/ cluster.yml -b -v
```

Removal uses the same `remove-node.yml` command as a worker, with the target
node name in `-e node=`.

> Keep an **odd** number of etcd members, and never remove the *first* entry of
> the `kube_control_plane`/`etcd` lists directly.

---

## 4. Upgrade Kubernetes

`upgrade-cluster.yml` upgrades the Kubernetes version of an existing cluster.
Either set `kube_version` in the inventory, or pass it as an extra var. You can
upgrade node by node with `--limit`.

```bash
cd k8s/kubespray

# Upgrade all nodes (1.35.1 is the version shipped by this Kubespray)
ansible-playbook -i ../inventory/ka6g-cluster/ upgrade-cluster.yml -b -v \
  -e kube_version=1.35.1

# Or one node at a time
ansible-playbook -i ../inventory/ka6g-cluster/ upgrade-cluster.yml -b -v \
  -e kube_version=1.35.1 --limit ka6g-dev-wk08
```

> To upgrade the **Kubespray version itself**, update the submodule checkout
> (`git -C k8s/kubespray fetch && git -C k8s/kubespray checkout <tag>`) and then
> run `upgrade-cluster.yml` again.

---

## Cluster configuration

The cluster settings are all under
`inventory/ka6g-cluster/group_vars/`. The main ones:

| File | What it controls |
| --- | --- |
| `group_vars/all/all.yml` | Common settings (binaries dir, NTP, ...) |
| `group_vars/k8s_cluster/k8s-cluster.yml` | Networking, DNS, container runtime (CNI → Kube-OVN + Multus, kube-proxy → IPVS) |
| `group_vars/k8s_cluster/k8s-net-kube-ovn.yml` | Kube-OVN CNI options (tunnel, MTU, VLAN, ...) |
| `group_vars/k8s_cluster/addons.yml` | Add-ons (Helm enabled, MetalLB disabled, ...) |

See the upstream Kubespray docs for the full list of variables:
`kubespray/docs/`.
