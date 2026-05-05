# KA6G ADR-0003: Selection of Single-Node etcd and Control Plane Strategy

**Status**: Accepted 

**Date**: 2026-05-05 

**Decision-Makers**: Kauan Miranda (WP1 Member) 

**Consulted**: NexTwins WP1 Team

**Informed**: NexTwins Group

## **Context and Problem Statement**

For the KA6G research environment, the reliability of the cluster's key-value store (etcd) is paramount for maintaining the state of the 5G network functions. While Kubernetes typically favors high availability (HA) through a multi-node etcd cluster using the Raft Consensus Algorithm ($n = 2f + 1$), this adds complexity in terms of inter-node synchronization and heartbeat overhead. How can we optimize the control plane to ensure maximum stability and deterministic performance for time-sensitive 5G signaling tests within our Proxmox laboratory environment?

## **Decision Drivers**

* **Laboratory Stability:** Prioritizing a stable environment that eliminates "Split-Brain" scenarios often encountered in small-scale HA distributed systems.
* **Latency Reduction:** Minimizing the background network overhead required for log replication and heartbeats between etcd peers.
* **Simplified Recovery:** Ensuring that disaster recovery processes are straightforward and less prone to consensus failures.
* **Deterministic Signaling:** Providing a consistent networking baseline for 5G signaling without fluctuations caused by control plane synchronization.

## **Considered Options**

* **Option 1: Multi-Node etcd Cluster:** Distributing the etcd role across multiple control plane nodes to simulate a production HA environment.
* Option 2: Single-Node etcd on **<kbd>ka6g-dev-cp00</kbd>:** Centralizing the etcd database and cluster management on a single primary master node.

## **Decision Outcome**

Chosen option: "Option 2: Single-Node etcd on **<kbd>ka6g-dev-cp00</kbd>**".

The project transitioned to a single-node etcd deployment to prioritize research stability over simulated high availability. Centralizing this role on <kbd>ka6g-dev-cp00</kbd> ensures that the 16GiB of RAM allocated to the control plane is utilized efficiently for orchestration without the overhead of inter-node consensus management.

### **Consequences**

* **Good:** Eliminates "Split-Brain" scenarios and consensus-related cluster locks.
* **Good:** Reduces background network traffic, which is critical for maintaining low-latency 5G signaling paths.
* **Good:** Greatly simplifies the backup and recovery process for the cluster state.
* **Bad:** Creates a single point of failure; if <kbd>ka6g-dev-cp00</kbd> goes offline, the cluster's management plane becomes unavailable.
* **Bad:** Does not strictly mirror the multi-master redundancy found in massive-scale production 5G deployments.

## **Confirmation**

The success of this decision is validated by the absence of etcd quorum errors during high-load TwinLink transport simulations. Furthermore, the <kbd>etcd</kbd> group in the <kbd>hosts.yaml</kbd> inventory is strictly limited to <kbd>ka6g-dev-cp00</kbd> to prevent Ansible from attempting to re-distribute the role during cluster scaling.

## **References**

* Issue origin: admin#62 - [Document the KA6G Testbed Cluster Initial Setup](https://gitlab.lasse.ufpa.br/nextwins/wp1/admin/-/issues/62)
* Related Issues:
  * admin#51 - [Define the standards and strategy for WP1 documentation](https://gitlab.lasse.ufpa.br/nextwins/wp1/admin/-/issues/51)
  * admin#39 - [Solving Documentation Debt](https://gitlab.lasse.ufpa.br/nextwins/wp1/admin/-/issues/39)
  * admin#13 - [Start the main KA6G repository](https://gitlab.lasse.ufpa.br/nextwins/wp1/admin/-/issues/13)