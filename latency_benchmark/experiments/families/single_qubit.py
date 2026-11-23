"""Single-qubit circuit family: independent single-qubit gates per qubit.

Depth is an independent, freely-settable parameter here -- unlike the
entangling family, these circuits have no qubit-qubit interaction, so
depth and qubit count are orthogonal knobs.
"""
from qiskit import QuantumCircuit


def build_measure_only_circuit(n_qubits: int, **_ignored) -> QuantumCircuit:
    """Minimal circuit: just measurement. Cheapest possible probe --
    useful for isolating orchestration/queue overhead from any gate cost.
    It has no parameters, so circuits in a batch can't be made distinct:
    batches of this family are identical copies (see build_circuit_batch)."""
    qc = QuantumCircuit(n_qubits, n_qubits)
    qc.measure(range(n_qubits), range(n_qubits))
    return qc


def build_single_qubit_layer_circuit(n_qubits: int, depth: int, rng=None, **_ignored) -> QuantumCircuit:
    """Alternating RX/RY layers. With `rng`, every rotation angle is drawn at
    random from [0.2, 2.9] rad (away from 0 and pi, so nothing simplifies to
    an identity or a Pauli); without it, all angles are 0.5 (legacy).
    Gate count and depth are the same either way."""
    qc = QuantumCircuit(n_qubits, n_qubits)

    for layer in range(depth):
        for q in range(n_qubits):
            angle = 0.5 if rng is None else float(rng.uniform(0.2, 2.9))
            # Alternating RX/RY avoids compiling the whole thing into a
            # trivial identity too easily.
            if layer % 2 == 0:
                qc.rx(angle, q)
            else:
                qc.ry(angle, q)

    qc.measure(range(n_qubits), range(n_qubits))
    return qc
