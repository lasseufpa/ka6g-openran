# ka6g-testbed

This repository aggregates the components used to run the **ka6g testbed** on a
Kubernetes cluster: the transport network (Mininet), the 5G Core (Open5GS), the
RAN (gNBs) and the near-RT RIC xApps. Each component lives in its own Git
submodule and has its own detailed README; this page only gives the quick
deploy/remove commands and points you to the right place for details.

| Folder | What it deploys | Details |
| --- | --- | --- |
| [`tn-mininet-charts/`](tn-mininet-charts/README.md) | Transport network: ONOS + Mininet (**optional**) | [README](tn-mininet-charts/README.md) |
| [`core-helm-charts/`](core-helm-charts/README.md) | 5G Core (Open5GS) | [README](core-helm-charts/README.md) |
| [`ran-helm-charts/`](ran-helm-charts/README.md) | RAN gNBs (OAI / OCUDU) | [README](ran-helm-charts/README.md) |
| [`xapps/`](xapps/kpm-python-xapp/README.md) | RIC xApps (KPM `hw-python`) | [README](xapps/kpm-python-xapp/README.md) |

Each component is deployed into its own namespace:

| Namespace | Contents |
| --- | --- |
| `tp-net` | Transport network — ONOS + Mininet (section 1) |
| `core` | 5G Core — Open5GS, including its AMF/UPF Multus NADs (section 2) |
| `ran` | RAN gNBs — OAI / OCUDU, including their Multus NADs (section 3) |

The RIC platform and the xApps run in `ricplt` / `ricxapp` (section 4).

---

## Build the platform (once per cluster)

`runner/` deploys a scenario **onto** a platform: a Kubernetes cluster, a
container registry, ChartMuseum (the RIC charts), InfluxDB (the xApp metrics),
the two RICs and, optionally, the NVIDIA GPU operator with one or more vLLM
instances. `infra/` builds that platform from bare machines.

```bash
python -m infra validate -c infra/clusters/ka6g-lab.yaml   # read-only
python -m infra plan     -c infra/clusters/ka6g-lab.yaml   # read-only
python -m infra apply    -c infra/clusters/ka6g-lab.yaml
```

The cluster description (`infra/clusters/*.yaml`) is the only file you edit: it
holds the machines, the pinned Kubernetes version, and where each component may
run. The kubespray inventory is generated from it, including the one that
describes the running cluster. Details, safety model and troubleshooting:
[`infra/README.md`](infra/README.md).

---

## Deploy a scenario — the primary path

Everything below this section is the **manual reference**: it is what the
`runner/` tool automates, and it stays here for anyone working inside a single
submodule. For normal deployments use the runner instead of hand-running
`helm`/`kubectl`.

You describe the deployment once, in `testbed.yaml`, and the runner works out
the addresses, NADs, routes, topology and ports:

```bash
cp testbed.example.yaml testbed.yaml        # edit the site-specific values
python -m runner validate                   # check the file
python -m runner plan                       # read-only: address plan + commands
python -m runner preflight                  # read-only: valid for THIS cluster?
python -m runner apply                      # deploy
python -m runner status                     # what Argo says
```

What goes in the file: the registry, one entry per node with its hardware facts
(NIC, DPDK PCI address, SR-IOV resource), and then the **cores** and **gNBs**.
Each gNB names the core it serves:

```yaml
gnbs:
  - id: gnb1
    namespace: ran
    node: ka6g-dev-wk05
    core: core1        # <- the only wiring you must write
    attach: {n2: s1, n3: s2}   # where each plane enters the emulated network
```

That link decides the AMF address, the NAD set and the routes; `attach` decides
where the traffic is injected into the emulated topology (a switch of the chosen
topology per plane, or `direct` for no transport at all), and the same choice
exists for each core half (`cores[].attach`). The topology itself is **required**
when the transport is enabled — a document from `topologies/` or the Mininet
chart's `files/` — because the switches an attachment may name come from it; the
runner no longer generates one. Multi-core and multi-radio are just more entries:
only the cores and the gNBs can have multiple instances (the transport network,
the xApps and Argo are singletons), and the address plan is derived from the
order of the entries, so pair 2 can never collide with pair 1. A gNB entry with
`kind: ueransim` deploys a **fleet of simulated gNBs and UEs** (`count`, `ues`),
with its IMSIs and subscriber records derived from the same plan. The transport
network is **optional**: with `transport.enabled: false` every attachment is
ignored, the Mininet/ONOS step is not created at all, and each gNB talks to its
core directly.

A scenario can mix both kinds of radio on one core:
[`testbed.mixed.example.yaml`](testbed.mixed.example.yaml) deploys the real
OCUDU gNB and a simulated UERANSIM fleet against the same AMF/UPF through the
emulated transport. The Argo loop checks them in the same pass — the fleet gate
(`verify-ueransim.sh`) is rendered on only when the config has a simulated gNB,
and it runs in the loop's parallel group, so the pass does not get any longer.

See [`runner/README.md`](runner/README.md) for the config reference, the address
plan, the namespace layout and the known limitations.

---

## Manual deployment (reference)

> These are the commands the runner issues. Use them when you need to touch one
> component in isolation, or to understand exactly what `apply` does.

## 1. Transport network with Mininet *(optional)*

---

## Prerequisites

A **Kubernetes cluster must be created first**, before deploying any of the
components below. The cluster is provisioned with **Kubespray** using the
inventory in [`k8s/`](k8s/README.md) — see [`k8s/README.md`](k8s/README.md) for
the commands to create the cluster, add/remove nodes and upgrade it.

The **LLM deployment** is also a prerequisite — see
[`vllm-helm-chart/README.md`](vllm-helm-chart/README.md) for how to deploy it.

Deployment order (after the cluster and the RIC platform are up):

1. Transport network with Mininet *(optional)*
2. 5G Core (Open5GS)
3. RAN (gNB)
4. xApp

---

## 1. Transport network with Mininet *(optional)*

This step is **optional**. Deploy it only if you want to **emulate the transport
network** between the RAN and the 5G Core with Mininet (an ONOS SDN controller
plus a Mininet pod running the topology over Open vSwitch). If you prefer a
**direct connection** between the gNB and the core (shared network, no emulated
transport), skip this section and use the `direct` mode described below.

> Prerequisites (details in
> [`tn-mininet-charts/README.md`](tn-mininet-charts/README.md)): the Mininet
> runtime is packaged in the application image, so the worker only needs access
> to that image, Multus CNI and the transport NIC. The chart creates the
> `nad-mininet` NAD it needs itself — no external NADs are required.

The `tp-net` namespace must be created before deploying this section:
`kubectl create namespace tp-net`.

Deploy (ONOS first, then Mininet):

```bash
cd tn-mininet-charts

# 1. ONOS SDN controller
helm upgrade --install onos ./onos --namespace tp-net --create-namespace
kubectl rollout status deployment/onos-onos -n tp-net

# 2. Mininet transport bridge
helm upgrade --install mininet ./mininet --namespace tp-net
```

Remove (reverse order — Mininet first, then ONOS). `helm uninstall` only needs
the release name and namespace, so it can be run from anywhere:

```bash
helm uninstall mininet --namespace tp-net
helm uninstall onos    --namespace tp-net
```

See [`tn-mininet-charts/README.md`](tn-mininet-charts/README.md) (and the
`onos/` / `mininet/` chart READMEs) for configuration, endpoints and
troubleshooting.

---

## 2. 5G Core — Open5GS (`core-helm-charts`)

This folder deploys the **5G Core with Open5GS** (5G SA, MongoDB, subscriber
provisioning, Multus N2/N3). Subscriber provisioning runs as a Job that batches
the configured subscriber records into MongoDB; Helm waits for this Job to
finish before reporting a successful deployment. See
[`core-helm-charts/README.md`](core-helm-charts/README.md) for the full design.

### Deploy

The chart creates the `core` namespace if needed. Its AMF/UPF NADs are created
by the chart **into the release namespace**, so that must match
`multus.amf.namespace` / `multus.upf.namespace` in
`core-helm-charts/open5gs/open5gs/values.yaml`.

```bash
cd core-helm-charts/open5gs

# Only needed on a fresh clone: vendors the upstream charts into open5gs/charts/
./build.sh

helm upgrade --install open5gs open5gs -n core --create-namespace \
  --post-renderer ./post-render.sh \
  --wait --wait-for-jobs --timeout 15m
```

### Remove

```bash
helm uninstall open5gs -n core
```

This also removes the Multus NADs and the chart-managed `open5gs-mongodb` PVC.

### Network mode: Mininet or direct

The core supports two topologies, selected with `multus.mode` in
`core-helm-charts/open5gs/open5gs/values.yaml`:

| Mode | What it does |
| --- | --- |
| `mininet` *(default)* | The AMF/UPF N2/N3 interfaces get routes to the **Mininet subnets** (see `multus.mininetRoutes`), i.e. the data plane goes **through the emulated transport network** (section 1 must be running). |
| `direct` | No Mininet routes — the gNB connects **directly** to the core. |

To switch mode on a running deployment:

```bash
helm upgrade --install open5gs core-helm-charts/open5gs/open5gs -n core \
  --post-renderer core-helm-charts/open5gs/post-render.sh \
  --set multus.mode=direct
kubectl rollout restart deploy/open5gs-amf deploy/open5gs-upf -n core
```

---

## 3. RAN — gNBs (`ran-helm-charts`)

This folder deploys the gNBs (both run on node `ka6g-dev-wk05`, are mutually
exclusive and need the SR-IOV + PTP setup described in
[`ran-helm-charts/README.md`](ran-helm-charts/README.md)).

### OpenAirInterface gNB

The OAI gNB (FHI-72) option exists — deploy/update/remove commands are in
[`ran-helm-charts/README.md`](ran-helm-charts/README.md) (section "Run the OAI
gNB"). See [`oai-gnb/README.md`](ran-helm-charts/oai-gnb/README.md) for details.

### OCUDU gNB *(focus)*

The **OCUDU (srsRAN) gNB** is the main deployment here. See
[`ocudu-gnb/README.md`](ran-helm-charts/ocudu-gnb/README.md) for the full
description of the folder, the network modes and the N2/N3 entrypoint fix.
The container image is pinned in `values.yaml` (`image.tag`); OCUDU publishes
**nightly** images whose dated tags are cleaned up after ~a few weeks to a month,
so on `ImagePullBackOff` / `not found` just bump `image.tag` to a current tag or
`latest` — see the "Updating the OCUDU image" section in
[`ocudu-gnb/README.md`](ran-helm-charts/ocudu-gnb/README.md).

Deploy the RAN after the core is ready. The OCUDU gNB command below is
unchanged; choose the NAD set matching the core's `multus.mode`.

#### Deploy

The `ran` namespace must exist first (`kubectl create namespace ran`). The NAD
manifests declare `namespace: ran`, which must match the
`k8s.v1.cni.cncf.io/networks` annotation in `values.yaml`.

```bash
cd ran-helm-charts/ocudu-gnb

# 1. Network mode — pick ONE NAD set (they are mutually exclusive):
kubectl apply -f ocudu-nads.yaml            # direct to the 5G Core
#   or
kubectl apply -f ocudu-nads-mininet.yaml    # through Mininet

# 2. Create the NETCONF system-auth Secret (required because O1 is enabled):
python3 -c 'import secrets; print("password=" + secrets.token_urlsafe(32))' \
  | kubectl create secret generic ocudu-netconf-auth -n ran \
      --from-env-file=/dev/stdin --dry-run=client -o yaml \
  | kubectl apply -f -

# 3. Install/upgrade the gNB (post-renderer injects the local overrides):
helm upgrade --install ocudu-gnb ./ocudu_helm/charts/ocudu-gnb -n ran \
  -f values.yaml --post-renderer ./post-render.py
```

The Secret provides the shared NETCONF system-auth password to the server and
O1 adapter. Keep it unchanged for a permanent credential; after rotation,
restart the gNB pod and update the SDNC device credential to match. See
[`ocudu-gnb/README.md`](ran-helm-charts/ocudu-gnb/README.md) for details.

#### Remove

```bash
helm uninstall ocudu-gnb -n ran

# remove the NAD set you applied above:
kubectl delete -f ocudu-nads.yaml           # or ocudu-nads-mininet.yaml
```

#### Network mode: Mininet or direct

Like the core, the OCUDU gNB supports two N2/N3 topologies, chosen simply by
which NAD file you apply:

| Mode | NAD file | When to use it |
| --- | --- | --- |
| `mininet` | `ocudu-nads-mininet.yaml` | N2/N3 go **through the Mininet transport network** (section 1 must be running). |
| `direct` | `ocudu-nads.yaml` | N2/N3 go **directly to the 5G Core** (no Mininet needed). |

The gNB must reach the AMF (set in `values.yaml` → `cu_cp.amf.addr`) in
whichever mode you choose.

---

## 4. xApps (`xapps`)

So far there is **one xApp**: the **KPM HW Python xApp** (`hw-python`) in
[`xapps/kpm-python-xapp/`](xapps/kpm-python-xapp/README.md). It runs in the RIC
platform (`ricxapp` namespace), subscribes to E2 nodes (gNBs), processes KPM
indications and persists the metrics to InfluxDB.

> It requires a working near-RT RIC platform with `dms_cli` configured and the
> container registry `10.10.61.41:32000` reachable — see the
> [xApp README](xapps/kpm-python-xapp/README.md).

### Deploy / update

Use the convenience script (onboards the chart, uninstalls the old pod, builds
and pushes the image, installs the xApp and shows its logs):

```bash
cd xapps/kpm-python-xapp
./update.sh
```

### Viewing the collected metrics

The xApp writes the KPM metrics to the **InfluxDB `ran_metrics` bucket** and
the ONOS Telegraf collector writes port statistics to **`devices_ports`** (org
`lasse`). The InfluxDB Helm values create both buckets with 48-hour retention
on first-time database initialization; the `default` bucket has the same
retention. For an existing persistent database, changing Helm values alone does
not rerun initialization scripts, so update its buckets explicitly with the
Influx CLI.

Open the InfluxDB UI and browse the KPM bucket:

<http://10.10.61.41:32086>

See [`xapps/kpm-python-xapp/README.md`](xapps/kpm-python-xapp/README.md) (and
its `docs/`) for the KPM → InfluxDB pipeline and troubleshooting.
