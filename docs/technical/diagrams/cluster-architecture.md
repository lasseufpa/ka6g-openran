```
flowchart TB
    %% Styling Definitions
    classDef physicalServer fill:#2c3e50,stroke:#34495e,stroke-width:2px,color:#ecf0f1
    classDef pveCluster fill:#ecf0f1,stroke:#bdc3c7,stroke-width:2px,stroke-dasharray: 5 5
    classDef k8sControl fill:#8e44ad,stroke:#9b59b6,stroke-width:2px,color:#fff
    classDef k8sWorker fill:#326ce5,stroke:#2980b9,stroke-width:2px,color:#fff
    classDef k8sPending fill:#e67e22,stroke:#d35400,stroke-width:2px,color:#fff,stroke-dasharray: 5 5
    classDef hardware fill:#7f8c8d,stroke:#95a5a6,stroke-width:2px,color:#fff
    classDef network fill:#27ae60,stroke:#2ecc71,stroke-width:2px,color:#fff

    %% Network Underlay
    Switch[Flakon-Rx L2 Switch<br>Fibrolan]:::network

    %% Proxmox Virtualization Environment
    subgraph PVE_Layer ["Proxmox VE Virtualization Cluster"]
        direction TB
        
        subgraph S1 ["Physical Server: CORE"]
            CP00[ka6g-dev-cp00<br>Control Plane & etcd]:::k8sControl
            WK00[ka6g-dev-wk00<br>Worker Node]:::k8sWorker
            WK01[ka6g-dev-wk01<br>Worker Node]:::k8sWorker
        end
        
        subgraph S2 ["Physical Server: TRANSPORT"]
            WK02[ka6g-dev-wk02<br>Worker Node]:::k8sWorker
            WK03[ka6g-dev-wk03<br>Worker Node]:::k8sWorker
        end
        
        subgraph S3 ["Physical Server: BBUPP"]
            WK05[ka6g-dev-wk05<br>Pending Integration]:::k8sPending
        end
    end
    class S1,S2,S3 physicalServer
    class PVE_Layer pveCluster

    %% External / Bare-metal Environment
    subgraph S4 ["Dell Desktop (External)"]
        WK04[ka6g-dev-wk04<br>Worker Node]:::k8sWorker
        OAI[oai-gnb Pod]:::k8sWorker
        USRP[USRP B210 SDR]:::hardware
        
        WK04 -. Hosts .-> OAI
        OAI == USB/PCIe ==> USRP
    end
    class S4 physicalServer

    %% Physical Network Connections (LAN)
    Switch <=== LAN ===> S1
    Switch <=== LAN ===> S2
    Switch <=== LAN ===> S3
    Switch <=== LAN ===> S4

    %% K8s Logical Grouping Note
    %% Invisible links to force layout
    CP00 ~~~ WK00
    WK02 ~~~ WK03
```
