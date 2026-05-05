# KA6G ADR-0004: Selection of Kube-OVN and Multus CNI for 5G Networking

**Status**: Accepted 

**Date**: 2026-01-15 

**Decision-Makers**: Kauan Miranda 

**Consulted**: NexTwins WP1 Team 

**Informed**: NexTwins Group

## **Context and Problem Statement**

The KA6G project requires a complex networking fabric capable of supporting the high-performance and multi-interface demands of a 5G Standalone (SA) environment. Standard Kubernetes CNI plugins often lack the advanced features needed for 5G research, such as fixed IP addressing, logical subnets, and the ability to attach multiple network interfaces to a single Pod. How can we provide a carrier-grade software-defined networking (SDN) layer that facilitates 5G signaling (N2, N3, N6 planes) and programmable transport emulation?

## **Decision Drivers**

* **Multi-Interface Support:** Requirement for Pods to communicate across multiple planes (Control, User, and Data) simultaneously.
* **Advanced SDN Features:** Need for fixed IPs, VPCs, and subnetting to maintain consistency in 5G Core (5GC) function deployments.
* **Performance:** Necessity for a high-performance data plane capable of handling intensive signal processing with minimal overhead.
* **Interoperability:** Seamless integration with **Multus CNI** to act as a meta-plugin for secondary interfaces.

## **Considered Options**

* **Option 1: Standard Flannel/Calico Deployment:** Simple Layer 3 networking, which is insufficient for the multi-homing requirements of 5G Network Functions (NFs).
* **Option 2: Kube-OVN + Multus CNI:** An advanced SDN solution based on Open vSwitch (OVS) that supports complex network topologies and multiple interfaces per Pod.

## **Decision Outcome**

Chosen option: "**Option 2: Kube-OVN + Multus CNI**".

This combination was selected because Kube-OVN provides the advanced networking features (subnets, VPCs) required for the OpenAirInterface (OAI) Core, while Multus CNI enables the attachment of the multiple interfaces (N2, N3, N6) necessary for 5G signaling. The centralized OVN databases are deployed exclusively on the control plane nodes ( <kbd>ka6g-dev-cp00</kbd>) to ensure management stability.

### **Consequences**

* **Good:** Provides advanced networking features like fixed IPs and subnets, which are vital for 5G Core databases and signaling.
* **Good:** Open vSwitch (OVS) provides a robust and high-performance data plane across the cluster.
* **Good:** Multus integration allows for complex transport simulation and hardware-in-the-loop scenarios.
* **Neutral:** Requires a specific MTU strategy (set to 1400) to account for Geneve encapsulation overhead and prevent packet fragmentation.
* **Bad:** Increased architectural complexity, requiring OVS daemons to run on every node and centralized databases on the masters.

## **Confirmation**

Validation is achieved by verifying the <kbd>kube-ovn-cni</kbd> and <kbd>multus</kbd> DaemonSet pods across all worker nodes. Successful connectivity is confirmed via cross-node pod ping tests and the establishment of Geneve tunnels, ensuring that the <kbd>pinger</kbd> pods can reach the API server without timeouts.

## **References**

* Issue origin: admin#62 - [Document the KA6G Testbed Cluster Initial Setup](https://gitlab.lasse.ufpa.br/nextwins/wp1/admin/-/issues/62)
* Related Issues:
  * admin#51 - [Define the standards and strategy for WP1 documentation](https://gitlab.lasse.ufpa.br/nextwins/wp1/admin/-/issues/51)
  * admin#39 - [Solving Documentation Debt](https://gitlab.lasse.ufpa.br/nextwins/wp1/admin/-/issues/39)
  * admin#13 - [Start the main KA6G repository](https://gitlab.lasse.ufpa.br/nextwins/wp1/admin/-/issues/13)