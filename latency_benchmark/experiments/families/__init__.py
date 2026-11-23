"""Circuit family registry.

A "family" groups related circuit builders and declares which sweep axes
are structurally valid for it. This is the single place that answers
"can I sweep depth for this family?" -- consulted by matrix.py to reject
nonsensical configs (e.g. sweeping logical_depth for the entangling
family, where depth is derived from n_qubits, not independently settable)
before they reach circuit building.
"""
import hashlib
import json
import warnings
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Set

import numpy as np

from qiskit import QuantumCircuit

from . import single_qubit
from . import entangling

# Axis names match matrix.py's canonical point-dict keys.
AXIS_N_CIRCUITS = "n_circuits"
AXIS_SHOTS = "shots"
AXIS_N_QUBITS = "n_qubits"
AXIS_DEPTH = "logical_depth"


@dataclass(frozen=True)
class FamilySpec:
    name: str
    build_fn: Callable[..., QuantumCircuit]
    valid_axes: Set[str]
    depth_is_independent: bool
    # True if build_fn accepts rng= and draws its rotation angles from it,
    # so circuits in a batch (and across jobs) can be made distinct.
    parametrized: bool = True


FAMILY_REGISTRY: Dict[str, FamilySpec] = {
    "measure_only": FamilySpec(
        name="measure_only",
        build_fn=single_qubit.build_measure_only_circuit,
        valid_axes={AXIS_N_CIRCUITS, AXIS_SHOTS, AXIS_N_QUBITS},
        depth_is_independent=False,  # no gates at all; depth is always 0
        parametrized=False,
    ),
    "single_qubit": FamilySpec(
        name="single_qubit",
        build_fn=single_qubit.build_single_qubit_layer_circuit,
        valid_axes={AXIS_N_CIRCUITS, AXIS_SHOTS, AXIS_N_QUBITS, AXIS_DEPTH},
        depth_is_independent=True,
    ),
    "qft": FamilySpec(
        name="qft",
        build_fn=entangling.build_qft_circuit,
        valid_axes={AXIS_N_CIRCUITS, AXIS_SHOTS, AXIS_N_QUBITS},
        depth_is_independent=False,
    ),
    "qft_no_swap": FamilySpec(
        name="qft_no_swap",
        build_fn=entangling.build_qft_no_swap_circuit,
        valid_axes={AXIS_N_CIRCUITS, AXIS_SHOTS, AXIS_N_QUBITS},
        depth_is_independent=False,
    ),
}


def get_family(name: str) -> FamilySpec:
    if name not in FAMILY_REGISTRY:
        raise ValueError(
            f"Unknown circuit family: {name!r}. "
            f"Available: {sorted(FAMILY_REGISTRY)}"
        )
    return FAMILY_REGISTRY[name]


BATCH_VARIATIONS = ("random", "identical")


def batch_seed(*parts) -> int:
    """Stable 63-bit seed from arbitrary JSON-serialisable parts (not Python's hash())."""
    blob = json.dumps(parts, sort_keys=True, default=str).encode()
    return int.from_bytes(hashlib.sha256(blob).digest()[:8], "big") >> 1


def build_circuit_batch(n_circuits: int, n_qubits: int, depth: int,
                         circuit_family: str, variation: str = "random",
                         seed: Optional[int] = None) -> list:
    """Build the circuits for one job.

    variation="random" (default): every circuit gets its own random rotation
    angles, drawn from `seed`, so no two circuits in a batch are the same and
    a backend can't compile one circuit and replay it N times. Gate structure
    and depth are unchanged, so timings stay comparable across N. Use a
    different seed per job (the orchestrator does) to also defeat caching
    across jobs. Reproducible: same seed, same circuits.

    variation="identical": N copies of one fixed circuit (the pre-0.3.0
    behaviour). Only useful to measure what reuse/caching buys on a backend.
    Real workloads don't batch identical circuits; they add shots instead.
    """
    if variation not in BATCH_VARIATIONS:
        raise ValueError(f"variation must be one of {BATCH_VARIATIONS}, got {variation!r}")
    spec = get_family(circuit_family)

    if variation == "random" and spec.parametrized:
        rng = np.random.default_rng(seed)
        circuits = []
        for i in range(n_circuits):
            circ = spec.build_fn(n_qubits=n_qubits, depth=depth, rng=rng)
            circ.name = f"{circuit_family}_nq{n_qubits}_d{depth}_r{i}"
            circuits.append(circ)
        return circuits

    if variation == "random" and n_circuits > 1:
        warnings.warn(f"family {circuit_family!r} has no parameters: its batches are identical copies")
    base = spec.build_fn(n_qubits=n_qubits, depth=depth)
    circuits = []
    for i in range(n_circuits):
        circ = base.copy()
        circ.name = f"{circuit_family}_nq{n_qubits}_d{depth}_i{i}"
        circuits.append(circ)
    return circuits
