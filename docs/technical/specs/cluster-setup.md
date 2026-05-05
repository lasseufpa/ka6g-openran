---
# yaml-language-server: $schema=schemas/page.schema.json
Object type:
    - Page
Creation date: "2026-04-27T21:24:32Z"
Created by:
    - Kauan Miranda
Image:
    - files/ka6g-logo-2.png
id: bafyreiajkkxkoyft6hiitxseneodofxdyzgxk53woq6yow62vj5xnn2zti
---
# KA6G Kubespray Setup   
## 1. Virtualization Layer and Hardware Abstraction   
The KA6G cluster is hosted on a infrastructure managed by **Proxmox VE**, utilizing **KVM (Kernel-based Virtual Machine)** as the abstraction layer. The virtualization strategy is designed to balance the agility of cloud-native orchestration with the raw performance required for 5G signal processing and high-speed SDN data planes.   
### 1.1 Virtualization Platform and Storage I/O   
Proxmox VE 8.x was selected to provide granular control over the hardware-software boundary.   
- **Hypervisor:** KVM/QEMU.   
- **Storage Backend:** Local ZFS/LVM-Thin volumes were utilized to ensure deterministic I/O latency, which is critical for the synchronization requirements of the OpenAirInterface (OAI) 5G Core databases and log-structured storage.   
   
### 1.2 Machine Type and PCI Bus Architecture   
A significant technical finding during the Work Package 1 (WP1) phase involved the choice of **QEMU Machine Types**. The nomenclature of network interfaces in the guest OS is directly tied to the virtualized PCI bus topology:   
- **i440fx (Standard PC):** Historically used for the initial nodes ( `cp00` through `wk03`). This type employs a simpler PCI bus that results in predictable naming such as `ens18` via the systemd-networkd hotplug naming scheme.   
- **q35 (Modern PCIe):** Used during the provisioning of `ka6g-dev-wk04`. This machine type emulates a modern ICH9 chipset with a PCIe bus. Consequently, the OS identifies the NIC via the PCI topology, resulting in the `enp1s0` naming convention.   
   
**Decision:** To maintain a homogeneous Infrastructure as Code (IaC) baseline without modifying global Ansible variables, a hardware abstraction layer was implemented at the OS level using **Netplan mapping**. This ensures all nodes present an `ens18` interface to the Kubernetes CNI, regardless of the underlying QEMU machine type. This is the desired state for the machines' primary network interface. Otherwise, the CNI must be updated using Kubespray to be able to identify other interface names. For instance, the `kube\_ovn\_iface` variable in the Kubespray inventory was explicitly updated to accept a prioritized scanning list ( `ens18,enp6s18,enp1s0,eno1`). This allows Kube-OVN to natively and seamlessly bind to the correct physical interface across heterogeneous nodes (spanning `i440fx`, `q35`, and bare-metal hardware) without requiring manual OS-level spoofing.   
### 1.3 CPU Optimization and Instruction Set Passthrough   
To meet the computational demands of 5G Standalone (SA) orchestration, the cluster avoids generic CPU emulation (e.g., `kvm64`). All nodes are configured with **CPU Type: Host**. This configuration passes the physical processor's capabilities directly to the guest kernel, exposing the following critical **Instruction Set Architectures (ISA)**:   
- **AVX-512:** Utilized by the OAI gNB for fast Fourier transforms (FFT) and high-density Digital Signal Processing (DSP).   
- **AES-NI / VAES:** Accelerates the encryption and decryption of Geneve tunnels (used by Kube-OVN) and the 5G NAS/RRC security layers.   
- **VMX / EPT:** Enables hardware-assisted nested virtualization, allowing for the deployment of network emulators like Mininet within containerized environments with near-native performance.   
   
## 2. Host Configuration and Network Abstraction   
Before initiating the cluster orchestration, each host underwent a rigorous stabilization phase. This layer ensures that the underlying operating system provides a consistent interface to the Kubernetes components, effectively abstracting hardware discrepancies and satisfying the kernel requirements for Software-Defined Networking (SDN).   
### 2.1 Interface Standardization via Netplan (Hardware Abstraction)   
Due to the heterogeneous nature of the virtualized hardware (transitioning from `i440fx` to `q35` machine types), the cluster faced inconsistent network interface naming ( `ens18` vs. `enp1s0`). To maintain a unified **Infrastructure as Code (IaC)** baseline, the **Netplan** configuration was utilized to implement a naming override.   
On affected nodes, the physical interface was matched by its original name or MAC address and remapped to the cluster standard ( `ens18`). This ensures that the Kube-OVN global environment variable `IFACE` remains valid across all worker nodes without requiring node-specific overrides in the Ansible inventory.    
Configuration Example ( **`/etc/netplan/00-netcfg.yaml`):**   
```
network:
  version: 2
  ethernets:
    ens18:
      match:
        name: enp1s0
      set-name: ens18
      addresses:
        - 10.10.61.64/24
      routes:
        - to: default
          via: 10.10.61.1

```
### 2.2 Kernel and System Level Tuning   
To support the low-latency signaling required for 5G research and the high-performance encapsulation of Kube-OVN, several kernel-level modifications were enforced:   
- **Swap Deactivation:** Kubernetes requires the total deactivation of swap memory to ensure deterministic resource allocation and prevent unpredictable performance degradation in stateful 5G Core databases.   
    - *Implementation:* `swapoff -a` and removal of swap entries from `/etc/fstab`.   
- **Kernel Module Loading:** To support containerized networking and bridge-layer filtering, the `overlay` and `br\_netfilter` modules are explicitly loaded at boot.   
- **Sysctl Parameters:** IPv4 forwarding is enabled to facilitate routing between the physical underlay and the logical SDN overlay.   
    - `net.ipv4.ip\_forward = 1`   
    - `net.bridge.bridge-nf-call-iptables = 1`   
   
### 2.3 Connectivity and Automation Prerequisites   
The deployment utilizes an Ansible-based workflow orchestrated from `ka6g-dev-cp00`. To enable non-interactive, high-velocity automation, the following security and access policies were implemented:   
- **SSH Public Key Infrastructure (PKI):** An ed25519 key pair was generated for the `k8s-admin` user and distributed across the `10.10.61.0/24` management subnet.   
- **Privilege Escalation Policy:** The Kubespray orchestrator requires root access to manage Open vSwitch (OVS) bridges and system binaries. A `NOPASSWD` sudoers policy was applied to the `k8s-admin` user on all nodes to prevent automation timeouts during task execution.   
    - *Policy:* `k8s-admin ALL=(ALL) NOPASSWD:ALL`   
   
### 2.4 Summary of Machine State   
The final baseline for a node to be considered "Cluster-Ready" is defined by:   
1. **Identity:** Hostname alignment with the `hosts.yaml` inventory.   
2. **Network:** Static IP assigned to the standardized `ens18` interface.   
3. **Stability:** Swap disabled and required kernel modules active.   
4. **Access:** Passwordless SSH and Sudo verified for the Ansible Control Node.   
 --- 
   
## 3. Kubespray Inventory Architecture ( hosts.yaml)    
The inventory serves as the authoritative **Source of Truth** for the KA6G cluster deployment. It defines the mapping between physical network endpoints and their logical roles within the Kubernetes ecosystem. The architecture of the `hosts.yaml` file was engineered to enforce strict management plane isolation and ensures deterministic behavior by centralizing the cluster orchestration on a single control endpoint.   
### 3.1 Logical Grouping and Plane Separation   
To protect the cluster's orchestration logic from the intensive computational demands of the **OpenAirInterface (OAI)** stack and **Transport Network** emulation, the inventory implements a clear boundary between the Control Plane and the User Plane:   
- `**kube\_control\_plane**`: Dedicated exclusively to `**ka6g-dev-cp00**`. This node hosts the API Server, Scheduler, and Controller Manager. By isolating these services on a single master node and excluding it from the `kube\_node` group, the cluster ensures that management traffic and state reconciliation are never throttled by user-plane signal processing.   
- `**kube\_node**`: This group contains the worker nodes (`wk00` through `**wk04**`). These instances are the computational engines for the 5G Core Network Functions (NFs) and the Radio Access Network (RAN) emulation.   
- `**etcd**`: The cluster’s distributed key-value store, also centralized on the control plane node to maintain total state consistency.   
   
### 3.2 The Centralized Control Plane and etcd Strategy   
A critical architectural refinement in the WP1 infrastructure was the decommissioning of redundant master nodes in favor of a **centralized single-node control plane** on `ka6g-dev-cp00`.   
 A single-node Control Plane and etcd deployment was finalized to:   
1. **Eliminate Consensus Latency**: By running etcd on `cp00` alone, the cluster avoids the network heartbeats required by the Raft Consensus Algorithm across multiple nodes, resulting in faster API response times for time-sensitive experiments.   
2. **Prevent "Split-Brain" Scenarios**: Centralizing the database on a single physical host ensures a linear history of the cluster state, which is essential when testing high-frequency 5G signaling and handover simulations.   
   
### 3.3 Node Variable Mapping   
Each node entry in the inventory is defined by specific IP variables to ensure that Ansible, the Kubelet, and the CNI (Kube-OVN) communicate over standardized paths:   
|    **Variable** |                                                   **Function** | **Implementation for KA6G** |
|:----------------|:---------------------------------------------------------------|:----------------------------|
| `ansible\_host` |     The IP used by the Control Node to establish SSH sessions. |                `10.10.61.X` |
|            `ip` | The internal IP used by Kubernetes components (Kubelet, etcd). |                `10.10.61.X` |
|    `access\_ip` |       The IP used by the CNI to build the SDN tunnel (Geneve). |                `10.10.61.X` |

### 3.4 Inventory Summary Table   
The final logical mapping in the `inventory/ka6g-cluster/hosts.yaml` is summarized below, reflecting the current 1-Master / 5-Worker topology:   
|     **Node Name** | **Control Plane** | **Worker Node** | **etcd Role** |
|:------------------|:------------------|:----------------|:--------------|
| **ka6g-dev-cp00** |           **Yes** |          **No** |   **Primary** |
| **ka6g-dev-wk00** |                No |             Yes |            No |
| **ka6g-dev-wk01** |                No |             Yes |            No |
| **ka6g-dev-wk02** |                No |             Yes |            No |
| **ka6g-dev-wk03** |                No |             Yes |            No |
| **ka6g-dev-wk04** |                No |             Yes |            No |

## 4. SDN Fabric Implementation (Kube-OVN & Multus)   
The networking stack of the KA6G cluster is engineered to support the multi-homed requirements of **5G Standalone (SA)** Network Functions. The architecture utilizes a dual-plugin strategy: **Kube-OVN** acts as the primary CNI for the cluster's overlay networking, while **Multus CNI** serves as a meta-plugin to facilitate the multiple secondary interfaces required for 5G signaling and data planes.   
### 4.1 Primary CNI: Kube-OVN Overlay   
Kube-OVN was selected for its ability to provide advanced Software-Defined Networking (SDN) capabilities, including logical subnets, VPC-like isolation, and high-performance **Geneve** tunneling.   
Key Configuration Parameters ( **`k8s-net-kube-ovn.yml`):**   
- **MTU Optimization:** The `kube\_ovn\_mtu` is strictly set to **1400**. This adjustment is an engineering requirement to accommodate the encapsulation overhead of the Geneve protocol within the standard 1500 MTU physical underlay. Proper MTU alignment prevents packet fragmentation, which is critical for maintaining the integrity of time-sensitive 5G signaling (e.g., NAS and RRC messages).   
- **Control Plane Pining:** To maintain the architectural pillar of management plane isolation, the `kube\_ovn\_central\_deploy\_node` variable is explicitly set to the control plane node ( `ka6g-dev-cp00`). This ensures that the OVN databases and central controllers do not compete for CPU cycles with the heavy signal processing workloads on worker nodes.   
   
### 4.2 Multi-Interface Support via Multus CNI   
The **OpenAirInterface (OAI)** ecosystem requires Pods to simultaneously communicate across distinct network planes:   
1. **Cluster Plane:** Standard Kubernetes traffic and API communication (handled by Kube-OVN).   
2. **5G Control Plane (N2):** AMF-to-gNB communication.   
3. **5G User Plane (N3/N6):** High-throughput traffic between the gNB, UPF, and Data Network.   
   
**Multus CNI** acts as the orchestration layer that allows a single Pod to attach to multiple **NetworkAttachmentDefinitions**. This configuration enables the deployment of the 5G Core in Work Package 2, allowing OAI components to route traffic through **TwinLink** emulation interfaces without interfering with the primary cluster networking.   
### 4.3 Resolving Hardware Heterogeneity in DaemonSets   
A critical technical challenge encountered during the integration of `ka6g-dev-wk04` was the divergence of physical interface names ( `ens18` vs. `enp1s0`). Because CNIs are deployed as **DaemonSets**, they typically rely on a single global variable to identify the host's physical network interface.   
**The Priority-List Strategy:**
To ensure a single, idempotent configuration that functions across all current and future nodes without manual patching, the `kube\_ovn\_iface` variable in `group\_vars` was redefined as a prioritized, comma-separated list:   
- **Variable Definition:** `kube\_ovn\_iface: "ens18,enp6s18,enp1s0,eno1"`   
   
The Kube-OVN CNI binary parses this list at initialization, automatically binding the virtual switch to the first valid interface detected on the host. This approach preserves the "Infrastructure as Code" integrity of the cluster, allowing for a mix of different Proxmox machine types ( `i440fx` and `q35`) within the same worker pool.   
### 4.4 SDN Health and Data Plane Validation   
The operational state of the SDN fabric is monitored through the lifecycle of the Open vSwitch (OVS) daemons on each node. The validation of this layer is a prerequisite for any 5G simulation:   
- **`ovn-central`**: Must maintain a healthy database state on the master node.   
- **`kube-ovn-cni`**: Must be in a `Running` state on all nodes, indicating successful detection of the physical interface and initialization of the local virtual ports.   
- **`kube-ovn-pinger`**: Used to verify cross-node tunnel latency, ensuring that the Geneve overlay provides a stable transport for 5G signalling.   
   
## 5. Persistence Management and Add-ons ( addons.yml)   
To transition the KA6G cluster from a stateless computational engine to a platform capable of hosting stateful 5G Network Functions (NFs), a robust persistence layer and package management framework were integrated. These components ensure that the cluster can satisfy the data retention requirements of 5G Core databases (e.g., MongoDB for UDR) and the high-frequency orchestration of Helm-based deployments.   
### 5.1 Dynamic Storage Strategy: Rancher Local Path Provisioner   
For the KA6G research environment on Proxmox, the **Rancher Local Path Provisioner** was implemented as the default Container Storage Interface (CSI). Unlike distributed storage systems (e.g., Ceph, Longhorn), the Local Path Provisioner utilizes the host's local filesystem to provide high-performance, low-latency storage.   
**Engineering Rationale:**   
- **Minimal Latency:** By writing directly to the node's disk, the system eliminates the network overhead inherent in distributed filesystems, which is vital for the signaling throughput of 5G Core subscriber databases.   
- **Resource Efficiency:** Ideal for the 16 GiB RAM nodes, as it consumes negligible CPU and memory compared to heavier storage orchestrators.   
- **Simplified Lab Recovery:** Persistent volumes are mapped to human-readable directories on the host, simplifying forensic analysis and manual data backup.   
   
### 5.2 Storage Configuration and Host-Level Mapping   
The provisioner is configured through the `inventory/ka6g-cluster/group\_vars/k8s\_cluster/addons.yml` file. A critical requirement for WP1 was the standardization of the physical storage path across all worker nodes to maintain idempotency.   
**Key Parameters:**   
|                              **Parameter** |                      **Value** |                                            **Description** |
|:-------------------------------------------|:-------------------------------|:-----------------------------------------------------------|
|        `local\_path\_provisioner\_enabled` |                         `true` |              Activates the addon deployment via Kubespray. |
| `local\_path\_provisioner\_storage\_class` |                   `local-path` |  Defines the name used in `PersistentVolumeClaims` (PVCs). |
|    `local\_path\_provisioner\_is\_default` |                         `true` | Establishes the `local-path` class as the cluster default. |
|    `local\_path\_provisioner\_claim\_root` | `/opt/local-path-provisioner/` |     The standardized physical directory on the host disks. |

**Standardization Procedure:**   
The `/opt/local-path-provisioner/` directory was manually prepared and verified across the `kube\_node` group using Ansible ad-hoc commands to ensure the containerized provisioner has the necessary permissions to manage volume sub-directories at runtime.   
### 5.3 Volume Binding and Node Affinity   
The `local-path` StorageClass is configured with the `**WaitForFirstConsumer**` volume binding mode. This is a deliberate architectural choice to handle the "topology-aware" nature of local storage:   
- **Delayed Creation:** The Kubernetes scheduler waits until a Pod is assigned to a specific worker node before the provisioner creates the physical volume.   
- **Data Locality:** This ensures that the volume is always created on the same physical VM where the Pod is running, preventing "unschedulable" errors caused by mismatched affinity between volumes and nodes.   
   
### 5.4 Application Orchestration: Helm v3 Integration   
Helm was enabled as the primary package manager for the cluster, serving as the standard interface for deploying **OpenAirInterface (OAI)** and **Open5GS** components.   
- **Implementation:** The Helm binary is automatically distributed to the control plane node ( `ka6g-dev-cp00`) during the Kubespray run.   
- **Research Impact:** Utilizing Helm allow for the modular deployment of 5G components (AMF, SMF, UPF) as single units, facilitating rapid experimentation with different 5G Core configurations through standardized `values.yaml` files.   
   
### 5.5 Observability Add-on: Metrics Server   
To monitor the computational cost of the **TwinLink** transport simulation and 5G signal processing, the `metrics\_server` was activated in `addons.yml`. This allows for real-time resource consumption monitoring (CPU/RAM) via the `kubectl top` command, which is essential for validating the QoS policies established in the virtualization layer.   
## 6. Lifecycle Operations and Troubleshooting   
The management of the KA6G cluster follows a strict **Infrastructure as Code (IaC)** philosophy. This section documents the operational workflows for cluster expansion, node decommissioning, and the resolution of persistent architectural conflicts encountered during the deployment phase.   
### 6.1 Scaling Workflow ( scale.yml)   
Adding new worker nodes to the KA6G environment is performed using the `scale.yml` playbook. This allows for incremental capacity increases without re-evaluating the entire cluster state.   
**Standard Execution Procedure:**   
1. **Inventory Update:** Append the new node details to `inventory/ka6g-cluster/hosts.yaml`.   
2. **Fact Cache Synchronization:** Kubespray requires a populated fact cache for all cluster members to perform network validation. If the cache is empty, the playbook will fail during the pre-install phase.   
    - *Correction Command:* `ansible-playbook -i inventory/ka6g-cluster/hosts.yaml cluster.yml --tags=facts`   
3. **Targeted Scaling:** Execute the scaling playbook limited to the specific new node to optimize execution time.   
    - *Command:* `ansible-playbook -i inventory/ka6g-cluster/hosts.yaml scale.yml --limit=ka6g-dev-wk04 --become`   
   
### 6.2 Node Decommissioning and Reset   
To maintain cluster hygiene, nodes must be removed using the `remove-node.yml` playbook rather than simple `kubectl` deletions. This ensures that the node is drained of workloads and its local certificates and network routes are properly revoked.   
**Clean Removal Command:**   
```
ansible-playbook -i inventory/ka6g-cluster/hosts.yaml remove-node.yml -e node=ka6g-dev-wk04 --become

```
In scenarios requiring a full infrastructure reset, the `reset.yml` playbook is utilized to return all hosts to their "bare-metal" state, purging the container runtime, OVS bridges, and all Kubernetes binaries.   
### 6.3 Critical Troubleshooting: CNI Initialization Failures   
During the integration of heterogeneous hardware (e.g., `wk04`), a recurring failure state was identified where CNI pods enter a `CrashLoopBackOff` due to missing physical interfaces.   
**Root Cause and Resolution Strategy:**   
1. **The "Ghost Config" Problem:** If a CNI installation fails initially, it may leave behind configuration files in `/etc/cni/net.d/` and persistent state in the Open vSwitch database. Even after updating Ansible variables, the local pod may continue to read these stale files.   
2. **Manual Host Cleanup:** When IaC idempotency fails due to deep-level OS state, a manual purge of the networking subsystem is required:   
    ```
    # Purging CNI and OVS state on the host
    rm -rf /etc/cni/net.d/*
    rm -rf /var/run/openvswitch/*
    systemctl restart openvswitch-switch
    
    ```
3. **DaemonSet Override:** Since `kube-ovn-cni` is a DaemonSet, any manual `kubectl patch` must target both the `cni-server` and the `install-cni` initContainer. Failure to update the initContainer will prevent the pod from ever reaching a `Running` state.   
   
### 6.4 Lessons in Distributed Configuration   
A key engineering takeaway from WP1 is the **Hierarchy of Configuration**. In the KA6G cluster, the order of precedence for network settings was identified as:   
1. **OS-Level Abstraction (Netplan):** The most reliable method for resolving hardware discrepancies.   
2. **Kubernetes Annotations:** Node-specific overrides recognized by the Kube-OVN controller.   
3. Global IaC Variables ( **`group\_vars`):** Best for homogeneous environments but susceptible to being ignored by local host-level persistence.   
   
By prioritizing OS-level standardization (e.g., remapping `enp1s0` to `ens18`), the infrastructure achieves maximum compatibility with the upstream Kubespray baseline.   
## 7. Cluster Validation and Operational Baseline   
The final stage of the Work Package 1 (WP1) involves a comprehensive validation of the cluster’s operational status. This phase ensures that the infrastructure is not merely functional, but satisfies the specific performance and orchestration requirements for the upcoming **OpenAirInterface (OAI)** 5G Core and RAN deployments.   
### 7.1 Node Readiness and Role Verification   
The primary validation metric is the consistent reporting of the `Ready` status across the entire node pool. This indicates that the `Kubelet` on each node has successfully established a heartbeat with the API Server and the CNI has initialized the local networking namespace.   
**Verification Command:**   
```
kubectl get nodes -o wide

```
**Acceptance Criteria:**   
- **Control Plane:** `ka6g-dev-cp00` must be labeled with the `control-plane` role.   
- **Worker Pool:** Nodes `wk00` through `wk04` must be in the `Ready` state.   
- **Kernel Homogeneity:** All nodes should report a consistent Linux kernel version (e.g., `5.15.x` or higher) to ensure stability in the Open vSwitch (OVS) kernel module.   
   
### 7.2 SDN Integrity Check (Kube-OVN & Multus)   
Given that the 5G Core requires multi-homed Pods, the health of the Software-Defined Network (SDN) is paramount. The validation targets the status of the OVN databases and the cross-node tunneling performance.   
**Key Components to Verify:**   
- `**ovn-central**`: Must be running on the control plane node, maintaining the logical switches and routers.   
- `**kube-ovn-cni**`: A DaemonSet instance must be healthy on every node, confirming that the physical interface mapping (including the `enp1s0` to `ens18` remapping) is active.   
- `**multus-ds**`: Must be present on all worker nodes to enable secondary N2/N3/N6 interfaces.   
   
**Connectivity Test (Overlay Latency):**   
The `kube-ovn-pinger` service is utilized to verify that the Geneve tunnels are correctly established between all node pairs. High latency or packet loss at this stage indicates an MTU mismatch or physical network congestion.   
### 7.3 Persistent Storage Functional Test   
To validate the **Local Path Provisioner**, a functional test of the dynamic provisioning lifecycle is performed. This confirms that the `StorageClass` is correctly configured as the system default and that the host-level directories are accessible.   
**Test Procedure:**   
1. **PVC Allocation:** Apply a 1Gi `PersistentVolumeClaim` using the `local-path` class.   
2. **Binding Mode Verification:** Ensure the status remains `Pending` until a consumer Pod is scheduled, validating the `WaitForFirstConsumer` policy.   
3. **Host-Path Inspection:** Once bound, verify that a unique volume directory has been created under `/opt/local-path-provisioner/` on the assigned worker node.   
   
### 7.5 Conclusion of Work Package 1   
The KA6G cluster is now certified for research activities. The transition from manual provisioning to a fully automated **Infrastructure as Code** model provides:   
- **Reproducibility:** The environment can be rebuilt from the documented playbooks in the event of a total site failure.   
- **Stability:** Centralized `etcd` and management plane isolation provide a deterministic substrate for signaling tests.   
- **Readiness:** The infrastructure is fully prepared for the integration of USRP hardware and the deployment of the OAI 5G Core in Work Package 2.   
   
   