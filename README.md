# ka6g-openran

This repository installs and manages a complete KA6G testbed on Kubernetes.
Use the two declarative tools in this repository:

1. `infra` builds the Kubernetes platform and shared services.
2. `runner` deploys a mobile-network scenario onto that platform.

The repository components are Git submodules. Do not install individual
Helm charts manually; `infra` and `runner` create the inventories, addresses,
Multus networks, routes, placement rules and deployment resources consistently.

## Repository layout

| Path | Purpose |
| --- | --- |
| `infra/clusters/*.yaml` | Cluster description and platform component placement |
| `infra/` | Platform installer |
| `testbed.example.yaml` | Complete scenario template |
| `testbed.mixed.example.yaml` | Example mixing a real OCUDU gNB with UERANSIM |
| `testbed.yaml` | Your site-specific scenario, copied from an example |
| `topologies/` | Mininet topology documents |
| `runner/` | Scenario planner, renderer and deployer |
| `ran-helm-charts/` | OCUDU and UERANSIM RAN components |
| `core-helm-charts/` | Open5GS 5G Core |
| `tn-mininet-charts/` | ONOS and Mininet transport network |
| `xapps/` | KPM and CCC xApps |
| `rics/` | Near-RT RIC and non-RT RIC/SMO platform |

## 1. Prerequisites

Run the commands in this README from the repository root.

### Control machine

- Linux with Python 3.11 or newer.
- SSH access to every cluster node.
- An SSH account with passwordless `sudo` on every node.
- `git`, `curl` and an SSH client.
- `helm` and `kubectl`, unless the control machine is itself a
  `control_plane` node: kubespray installs both there during the `cluster`
  step, so preflight only warns until the cluster exists.
- Network access to every node, the local container registry and the Git
  submodule repositories.

Create and activate a Python virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r k8s/kubespray/requirements.txt
python -m pip install pyyaml
```

Clone the repository with all its submodules. Everything is fetched over HTTPS,
so no SSH key is needed:

```bash
git clone --recurse-submodules https://github.com/lasseufpa/ka6g-openran.git
cd ka6g-openran
```

In an existing clone, initialize or refresh the submodules with:

```bash
git submodule sync --recursive
git submodule update --init --recursive
```

To push changes, see [Contributing over SSH](#contributing-over-ssh).

Verify the required tools:

```bash
python --version
ansible --version
kubectl version --client
helm version
```

### Bare-metal or virtual cluster

Each machine must have:

- A supported Ubuntu operating system.
- A stable address and hostname.
- SSH enabled for the configured account.
- sudo permission for the account.
- Fast local storage for the control plane and `etcd`. Throttled shared
  datastores can cause etcd failures.
- A CNI interface that is present on the machine.
- Enough CPU and memory for the components assigned to it.

For SR-IOV/O-RAN radios, the node also needs the intended NIC and SR-IOV
hardware. NIC setup, PTP, SR-IOV resources and VF addresses are declared in
`testbed.yaml`; they are not installed by hand.

### Hardware placement

Keep the control plane and `etcd` isolated from heavy platform workloads.
Do not place the non-RT RIC/SMO on the control-plane node. The near-RT RIC,
non-RT RIC, registry, InfluxDB and ChartMuseum can be pinned to selected nodes
in the cluster description.

See [`infra/README.md`](infra/README.md) for sizing, placement rules and
troubleshooting.

## 2. Describe and build the platform

The `infra` cluster description is the source of truth for machines and for
which shared platform components are installed.

Copy the lab template for a new site, or edit the existing cluster file:

```bash
cp infra/clusters/ka6g-lab.yaml infra/clusters/my-cluster.yaml
```

Edit `infra/clusters/my-cluster.yaml`. The important fields are:

```yaml
cluster:
  name: my-cluster
  kube_version: "1.35.1"
  api_address: 10.10.61.235
  protected: false
  registry:
    node_port: 32000
    storage_class: local-path
    size: 50Gi

ssh:
  user: k8s-admin
  password: <ssh-and-sudo-password>

nodes:
  cp1:
    address: 10.10.61.235
    roles: [control_plane, etcd, worker]
    cni_iface: ens18
  wk1:
    address: 10.10.61.215
    roles: [worker]
    cni_iface: ens18

kubernetes:
  network_plugin: kube-ovn
  anonymous_auth: true
  service_cidr: 10.233.0.0/18
  pod_cidr: 10.233.64.0/18
```

Set `cluster.kube_version` explicitly. Set `kubernetes.anonymous_auth: true`;
`infra validate` rejects `false` because Kubespray health probes require it.
Set `roles`, `address`, `cni_iface`, component placement and GPU settings for
the actual site.

The generated inventory is written under `k8s/inventory/<cluster.name>/`.
Generated kubeconfig, Helm configuration and rendered manifests are written under
`infra/generated/<cluster.name>/`.

Validate and preview the platform:

```bash
python -m infra validate -c infra/clusters/my-cluster.yaml
python -m infra plan     -c infra/clusters/my-cluster.yaml
python -m infra preflight -c infra/clusters/my-cluster.yaml
```

- `validate` checks the schema and cross-field requirements.
- `plan` shows the install steps and rendered files without changing the site.
- `preflight` verifies that the SSH targets and requested cluster are safe.

Build the Kubernetes cluster and install the shared platform:

```bash
python -m infra apply -c infra/clusters/my-cluster.yaml
```

Use `--yes` to skip confirmation, `--dry-run` to print commands, or `--only`
to run one install step:

```bash
python -m infra apply -c infra/clusters/my-cluster.yaml --dry-run
python -m infra apply -c infra/clusters/my-cluster.yaml --only cluster
```

The platform installer may install:

- Kubernetes and a Kube-OVN/Multus network.
- A persistent container registry on NodePort `32000`.
- ChartMuseum for RIC Helm charts.
- The Kubernetes MCP server.
- InfluxDB and Grafana when enabled.
- The near-RT RIC.
- The non-RT RIC/SMO.
- The NVIDIA GPU operator and vLLM instances when configured.

Check platform status:

```bash
python -m infra status -c infra/clusters/my-cluster.yaml
kubectl --kubeconfig infra/generated/my-cluster/kubeconfig get nodes
kubectl --kubeconfig infra/generated/my-cluster/kubeconfig get pods -A
```

The live-cluster description may set `protected: true`. Protected
descriptions refuse `apply` and `destroy` to prevent accidental changes.

## 3. Describe the scenario

A scenario is described once in `testbed.yaml`. Copy the complete template:

```bash
cp testbed.example.yaml testbed.yaml
```

For a real OCUDU gNB plus a UERANSIM fleet, start from the mixed example:

```bash
cp testbed.mixed.example.yaml testbed.yaml
```

### Cluster access

Set the registry and the address used to reach NodePorts:

```yaml
cluster:
  registry: 10.10.61.235:32000
  access_ip: 10.10.61.235
  argo_node: worker-1
  influx_bucket: ran_metrics
```

`registry` must be reachable by cluster nodes. `access_ip` is used by users and
monitoring clients for InfluxDB, ONOS, Argo and other NodePort services.

### Transport topology

The transport network is optional. Disable it for direct RAN-to-core paths:

```yaml
transport:
  enabled: false
```

To deploy ONOS and Mininet, enable it and select a topology document shipped in
`topologies/` or the Mininet chart:

```yaml
transport:
  enabled: true
  namespace: tp-net
  node: worker-1
  topology: ka6g-reference.json
```

The topology document defines the valid switches. Its switches are the only
valid values for `attach` below. Changing the topology restarts the shared
Mininet pod and can interrupt existing data paths.

### Nodes

Declare each physical node once:

```yaml
nodes:
  worker-1:
    cni_iface: ens18

  worker-2:
    cni_iface: eno1
    nics:
      ens1f0:
        ring: {rx: 8160, tx: 8160}
        vfs:
          - {index: 0, mac: "02:00:00:42:AC:11",
             vlan: 0, spoofchk: false, trust: true, mtu: 9216}
        ptp:
          role: receiver
          domain: 24
          transport: L2
          profile: G.8275.x
          offset_limit_ns: 25
          ntp_assist: false
```

`cni_iface` is the host interface used by Multus. NIC, VF, PTP and ring-buffer
settings belong under the node only when that hardware is installed.

### 5G Core

Each core can serve several radios. Deploy AMF/control and UPF pods on separate
nodes when required:

```yaml
cores:
  - id: core1
    namespace: core
    control_node: worker-1
    upf_node: worker-1
    attach:
      amf: s5
      upf: s6
```

With transport disabled, use `attach: direct` or omit the attachment. In direct
mode, core and radio planes use the node network rather than Mininet.

### Real gNB

Link each gNB to a core by the `core` field. The runner derives the AMF address,
N2/N3 routes and NADs from this link:

```yaml
gnbs:
  - id: gnb1
    namespace: ran
    node: worker-2
    core: core1
    kind: ocudu
    split: monolithic
    ocudu:
      build: auto           # auto | always | never
      march: auto           # x86-64-v3 | x86-64-v4 | auto (CPU target, not a tag)
      sources:
        gnb:
          tag: release_26_10
        o1_adapter:
          commit: 3d2ab11ab292ea2bb28732438a24d9675f79c6db
        netconf:
          commit: 602979a6a8be1d351bf4a2c9d709525087ab3b06
    attach:
      n2: s1
      n3: s2
    radio:
      frontend: oran
      plmn: "00101"
      tac: 1
      gnb_id: 411
      pci: 1
      slices: [1, 2, 3]
      dl_arfcn: 623334     # cell centre: 623334 = 3350.01 MHz in n78
      band: 78             # NR band, must agree with dl_arfcn
      pf: ens1f0
      vf_pci: "0000:01:00.1"
      sriov_resource: openshift.io/ocududpdkresource
      ru_mac: "02:00:00:00:00:01"
```

`radio.dl_arfcn` / `radio.band` are optional: unset, the chart's 623334 / n78
is kept. Both are written into the O1 datastore (and the non-O1 config) of the
monolithic gNB and the split DU.

Both splits are implemented and verified end to end: `split: monolithic` (one
`ocudu-gnb` release) and `split: cu-du` (three releases — `cu-cp`, `cu-up`, `du`
— each with its own datastore, O1 call-home registration, E2 agent and NodePort).
A split needs `nodes.cu_cp` / `nodes.cu_up` / `nodes.du`, and only one of the two
can own the radio at a time: the split DU and the monolithic gNB compete for the
same SR-IOV VF. Add another radio by adding another `gnbs[]` entry. The runner
refuses duplicate VFs or O-RU MAC addresses and validates that the radio exists
on the declared node.

### Simulated gNB and UE fleet

UERANSIM entries do not require radio hardware:

```yaml
gnbs:
  - id: sim
    namespace: sim
    node: worker-1
    core: core1
    kind: ueransim
    count: 2
    attach:
      n2: s3
      n3: s7
    radio:
      plmn: "00101"
      tac: 1
      slices: [1]
    ues:
      count: 10
      podSize: 10
```

`count` creates `sim-1`, `sim-2`, and so on. `ues.count` is the number of UEs
per simulated gNB. The runner derives gNB identities, addresses, IMSIs and
subscriber records. A fleet is one release per namespace and core, so every
member must use the same node and attachment.

### xApps and verification

Enable the xApps and reconciliation loop:

```yaml
xapps: [kpm, ccc]

argo:
  enabled: true
  schedule: "*/10 * * * *"
  deadline_seconds: 540
```

The xApps write metrics to `cluster.influx_bucket`. The Argo workflow checks
the core, real gNB, simulated gNB/UE fleet, RIC and xApps. In a mixed
scenario, the real and simulated radios are checked together.

## 4. Validate and deploy a scenario

Validate and preview the scenario:

```bash
python -m runner validate --config testbed.yaml
python -m runner plan --config testbed.yaml
python -m runner preflight --config testbed.yaml
```

`plan` prints derived IPs, subnets, NADs, routes and commands. `preflight`
checks the scenario against the active Kubernetes cluster. Use `--offline` for
a read-only plan that does not query cluster resources.

Render the generated values and manifests without deploying:

```bash
python -m runner render --config testbed.yaml
```

Artifacts are written to `runner/generated/` by default.

Deploy or reconcile the scenario:

```bash
python -m runner apply --config testbed.yaml
```

The runner first renders the plan, confirms the action and deploys the
components in this order:

1. NIC, SR-IOV and PTP preparation.
2. Optional Mininet/ONOS transport.
3. 5G Core instances.
4. OCUDU or UERANSIM RAN instances.
5. xApps.
6. Argo reconciliation workflow.

Useful execution flags:

```bash
python -m runner apply --config testbed.yaml --yes
python -m runner apply --config testbed.yaml --dry-run
python -m runner apply --config testbed.yaml --only core-core1
python -m runner apply --config testbed.yaml --only gnb-gnb1
```

Use `--only` to resume or redeploy a specific step. Repeat `--only` to select
multiple steps.

## 5. Verify the deployment

Check the generated plan and scenario summary:

```bash
python -m runner validate --config testbed.yaml
python -m runner status --config testbed.yaml
kubectl get pods -A
```

Check individual namespaces:

```bash
kubectl get pods -n tp-net
kubectl get pods -n core
kubectl get pods -n ran
kubectl get pods -n ricplt
kubectl get pods -n ricxapp
kubectl get pods -n sim
```

Use `runner status` for Argo workflow verdicts. `kubectl get workflows -A`
shows recent workflow runs; inspect one with:

```bash
argo get @latest -n ops
```

Open the platform endpoints using `cluster.access_ip`, including:

- InfluxDB NodePort `32086`.
- Argo UI NodePort or configured ingress.
- ONOS and ChartMuseum NodePorts.
- The 5G Core Web UI if enabled.

For xApp metrics and reconciliation details, see:

- [`runner/README.md`](runner/README.md)
- [`xapps/kpm-python-xapp/README.md`](xapps/kpm-python-xapp/README.md)
- [`xapps/ccc-python-x-app/README.md`](xapps/ccc-python-x-app/README.md)
- [`ops/README.md`](ops/README.md)

## 6. Update or remove a scenario

Edit `testbed.yaml`, then validate and apply again:

```bash
python -m runner validate --config testbed.yaml
python -m runner plan --config testbed.yaml
python -m runner apply --config testbed.yaml
```

The same command is used for scale-out, scale-in and configuration changes.
The runner computes the new addresses and re-renders the affected resources.
Subscriber records already written to MongoDB are not deleted when a UERANSIM
fleet is scaled down.

Preview teardown:

```bash
python -m runner destroy --config testbed.yaml --dry-run
```

Destroy in reverse deployment order:

```bash
python -m runner destroy --config testbed.yaml --yes
```

This removes the deployed scenario; it does not remove the Kubernetes platform.
Namespaces and persistent data are retained unless the component explicitly
requires removal.

## 7. Rebuilding or removing the platform

Preview platform teardown:

```bash
python -m infra destroy -c infra/clusters/my-cluster.yaml --dry-run
```

Destroy platform components in reverse install order:

```bash
python -m infra destroy -c infra/clusters/my-cluster.yaml --yes
```

The force form also removes vLLM data and runs Kubespray reset:

```bash
python -m infra destroy -c infra/clusters/my-cluster.yaml --force --yes
```

Use `--force` only when all nodes and the cluster may be reset.

## Reference

- [Platform installer](infra/README.md)
- [Scenario runner](runner/README.md)
- [Transport network](tn-mininet-charts/README.md)
- [5G Core](core-helm-charts/README.md)
- [RAN](ran-helm-charts/README.md)
- [Operations loop](ops/README.md)

## Contributing over SSH

`.gitmodules` uses HTTPS so that anyone can clone. Collaborators do not need to
edit it: add your SSH key to your GitHub account and run this once per
workstation.

```bash
git config --global url."git@github.com:lasseufpa/".insteadOf "https://github.com/lasseufpa/"
ssh -T git@github.com   # check that GitHub accepts your key
```

Git then uses SSH for every `lasseufpa` repository, submodules included, in
both new and existing clones. Third-party submodules keep using HTTPS.

Submodules are checked out at a pinned commit, not on a branch. To change one,
push the submodule first and then the pointer in this repository:

```bash
cd core-helm-charts
git switch main && git pull
# edit, then:
git commit -am "..." && git push
cd ..
git add core-helm-charts
git commit -m "Update core-helm-charts" && git push
```

`ka6g-ueransim` is nested inside `ran-helm-charts`, so push it first, then
`ran-helm-charts`, then this repository.

## License

Licensed under the Apache License 2.0; see [LICENSE](LICENSE). Third-party
submodules and files that state another license keep their own.
