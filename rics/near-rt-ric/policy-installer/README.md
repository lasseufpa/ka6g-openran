# A1 policy type installer

Put policy type definitions in `../policies/` as JSON files. Each file must
contain a top-level `policy_type_id` field.

Run the project-owned wrapper from the repository root:

```bash
./rics/near-rt-ric/install.sh
```

The wrapper first runs the official `ric-dep/bin/install` script. Only after it
returns successfully does it create the policy ConfigMap and run the Job. The
Job uses the A1 Mediator ClusterIP Service on port `10000`.

Uninstall the policy resources and the official Near-RT-RIC platform with:

```bash
./rics/near-rt-ric/uninstall.sh
```

The wrapper removes the policy Job and ConfigMap before calling the official
`ric-dep/bin/uninstall` script.
