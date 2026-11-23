"""Credentials shared by the simulated UEs and their subscriber records.

A simulated UE can only attach if the core holds a subscriber with the same
IMSI *and* the same long-term key material, and the two halves are configured in
two different Helm releases:

* ``core-helm-charts/open5gs`` -- ``subscriberJob.range.key`` / ``.opc``
* ``ran-helm-charts/ka6g-ueransim`` -- ``ue.auth.key`` / ``ue.auth.opc``

They are stated once here and rendered into both, so a change cannot land on one
side only (which presents as a UE that registers, is rejected by the AUSF and
logs nothing an operator would search for).

The values are the ones both charts shipped as defaults, so a deployment that
was provisioned by hand keeps working.
"""

from __future__ import annotations

#: 128-bit K, hexadecimal, as both charts spell it.
SIM_UE_KEY = "80ccfbf4692871aeb82087c05b93dfe4"

#: 128-bit OPc, hexadecimal.
SIM_UE_OPC = "994f13b54b5cfade393eb654c55f6bea"
