# KA6G Experimental Platform: Infrastructure & Testbed

Welcome to the technical core of the **KA6G Experimental Platform**. This repository contains the automation, configuration, and specifications required to maintain the high-fidelity 5G testbed at **LASSE/UFPA**.

> **Single Source of Truth (SSOT)**: This repository is the definitive record of the cluster's state. If a configuration exists here, it is considered the project standard.

---

## 1. Component Overview

The testbed is a cloud-native environment orchestrated via **Kubespray** and **Kubernetes**, designed for 5G network research and high-fidelity emulation.

*   **Infrastructure**: Managed via Ansible playbooks and Helm charts.
*   **Networking**: Advanced L2/L3 isolation using **Kube-OVN** and **Multus CNI**.
*   **Monitoring**: Full observability stack featuring Prometheus, Grafana, and InfluxDB.

---

## 2. Documentation Structure

Following the **KA6G Documentation Standard**, information in this repository is organized by purpose to ensure clarity and scalability.

| Directory | Information Type | Content |
| :--- | :--- | :--- |
| **`technical/`** | **The State** | Technical specifications (Kubespray, Network Maps) and Architecture Decision Records (ADRs). |
| **`runbooks/`** | **The Action** | Step-by-step execution guides for cluster initialization, deployment, and maintenance. |
| **`scenarios/`** | **The Validation** | Definition of experimental scenarios, traffic models, and baseline topologies. |
| **`how-to-guides/`** | **The Learning** | Didactic tutorials for onboarding and knowledge transfer. |
| **`research/`** | **The Discovery** | Investigation blogs and technical deep-dives written by team members. |
| **`post-mortems/`** | **The Prevention** | Detailed analysis of past failures and the actions taken to prevent them. |

---

## 3. Quick Start for Researchers

To begin working with the testbed, follow the established onboarding flow in the project "Brain":

1.  **Onboarding**: Complete the environment setup described in the [Global Onboarding Guide](https://wp1-docs.lasse.ufpa.br/onboarding/env-setup).
2.  **Infrastructure State**: Review the [Kubespray Technical Specification](./technical/specs/kubespray-specification.md) to understand the current cluster limits.
3.  **Execution**: Use the [Cluster Initialization Runbook](./runbooks/init-cluster-guide.md) before running any new experimental scenarios.

---

## 4. Contributing Knowledge

All technical changes in this repository must be accompanied by their respective documentation artifacts before being merged into `main`.

*   **Proposing changes?** Create an **ADR** in `technical/adr/`.
*   **Fixing a bug?** Draft a **Post-mortem** if the incident affected cluster availability.
*   **New scenario?** Document the topology and traffic parameters in `scenarios/`.

---

**Project**: UFA35 NextTwins - WP1  
**Institution**: LASSE - Federal University of Pará (UFPA)