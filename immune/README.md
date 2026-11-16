# Vendored immune adapter

`adapter.py` is a verbatim copy of the Universal Integrity Fabric v4.1.1
immune adapter (`~/workspace/bct/integrity-fabric-v4/integration/adapter.py`).

It is vendored into the repo so the immune layer loads on GitHub Actions
and on Render, where the workspace path does not exist. The adapter is
stdlib-only: when the fabric module (`jga_universal_integrity_fabric_v4_1_1__11_zj45.py`)
and `cryptography` are absent it falls back to stdlib checks (hash /
linkage / replay / quarantine) and reports `fabric_available: false`.
The fabric-loaded path is covered by the adapter's own suite, not by the
app suite.

`ava_braid.py` searches for the adapter in this order: the
`JGA_IMMUNE_ADAPTER_DIR` env var, the workspace path, `~/workspace/...`,
then this `immune/` directory. Local dev still prefers the canonical
workspace copy; CI and Render use the vendored one.

Status: HARDENED PROTOTYPE (see the adapter docstring and LAYERING.md in
the fabric source). Detection, not a proof of production security.
