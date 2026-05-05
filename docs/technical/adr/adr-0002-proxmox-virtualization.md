# KA6G ADR-0002: Selection of Proxmox VE and KVM Virtualization for KA6G Testbed

**Status**: Accepted

**Date**: 2025-08-31

**Decision-Makers**: Cleverson Nahum (WP1 Lead)

**Consulted**: NexTwins Group

**Informed**: LASSE Infra Team

## **Context and Problem Statement**

The KA6G project requires a production-grade, highly available infrastructure capable of handling the stringent low-latency and high-throughput requirements of 5G Standalone (SA) networks. The environment must support complex experimentation involving Software-Defined Networking (SDN), programmable transport emulation via TwinLink, and hardware-in-the-loop integration. How can we provide a flexible virtualization strategy that balances the agility of cloud-native orchestration with the raw performance needed for 5G signal processing?

## **Decision Drivers**

* **Performance Requirements:** Need for high-speed digital signal processing (DSP) and low-latency I/O for 5G Core databases.
* **Hardware Abstraction:** Necessity for granular control over the hardware-software boundary and exposure of physical CPU instructions.
* **Management Plane Isolation:** Requirement for a strict separation between control plane operations and user plane workloads to ensure cluster stability during heavy signal processing.
* **Scalability:** The ability to rapidly iterate and perform disaster recovery through Infrastructure as Code (IaC).

## **Considered Options**

* **Option 1: Bare-Metal Deployment:** Direct installation of the Kubernetes cluster on physical hardware.
* **Option 2: Virtualization with Proxmox VE and KVM/QEMU:** Utilizing a hyper-converged infrastructure to manage resources and hardware passthrough.

## **Decision Outcome**

Chosen option: "**Option 2: Virtualization with Proxmox VE and KVM/QEMU**".

This selection allows the team to utilize Proxmox VE 8.x for its advanced abstraction capabilities, specifically enabling "Host" CPU types and PCI passthrough. This ensures that critical instructions such as AVX-512 and AES-NI are exposed directly to the guest kernel, which is vital for the OpenAirInterface (OAI) 5G Core and RAN components.

### **Consequences**

* **Good:** Enables CPU Host Passthrough, providing near-native performance for intensive cryptographic and signal processing tasks.
* **Good:** Supports "Nested Virtualization" (VMX/EPT), allowing tools like Mininet to run with hardware acceleration inside Pods.
* **Good:** Allows for the implementation of Local Path Provisioning on ZFS/LVM-Thin storage to ensure deterministic I/O latency.
* **Neutral:** Requires careful MTU management (e.g., set to 1400) to account for Geneve encapsulation overhead within the virtualized network.
* **Bad:** Introduces an additional layer of complexity regarding virtual bridge management and hypervisor-level resource reservation.

## **Physical Infrastructure and Networking**

The physical servers hosting the Proxmox environment are connected via a high-performance local area network. Specifically, the machines are interconnected through a **Flakon-Rx L2 Switch (Fibrolan)**, providing the foundational underlay for the cluster management bridge ( <kbd>vmbr0</kbd>) and the Kube-OVN overlay.

## **Confirmation**

The effectiveness of this virtualization strategy is confirmed through the baseline validation of node readiness and role verification. Successful hardware instruction set checks (verifying <kbd>avx512</kbd> and <kbd>aes</kbd> flags via <kbd>/proc/cpuinfo</kbd>) and the stabilization of the Kube-OVN data plane serve as the primary fitness functions.

## **References**

* Issue origin: admin#62 - [Document the KA6G Testbed Cluster Initial Setup](https://gitlab.lasse.ufpa.br/nextwins/wp1/admin/-/issues/62)
* Related Issues:
  * admin#51 - [Define the standards and strategy for WP1 documentation](https://gitlab.lasse.ufpa.br/nextwins/wp1/admin/-/issues/51)
  * admin#39 - [Solving Documentation Debt](https://gitlab.lasse.ufpa.br/nextwins/wp1/admin/-/issues/39)
  * admin#13 - [Start the main KA6G repository](https://gitlab.lasse.ufpa.br/nextwins/wp1/admin/-/issues/13)