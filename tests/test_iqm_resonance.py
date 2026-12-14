"""IQM Resonance adapter: offline tests (no token, no network).

The timeline/event tests run anywhere. The rest need the [iqm] extra and
are skipped without it.
"""
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from latency_benchmark.backends.iqm_resonance import (
    IQMResonanceBackendAdapter, _TimedIQMJob, stage_durations, timeline_entries,
)

T0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)
TIMELINE = [  # (status, seconds after T0); out of order on purpose
    ("execution_started", 5.0), ("received", 0.0), ("validation_started", 0.1),
    ("validation_ended", 0.2), ("compilation_started", 0.3), ("compilation_ended", 1.3),
    ("pending_execution", 1.5), ("execution_ended", 7.5),
    ("post_processing_started", 7.6), ("post_processing_ended", 8.0), ("ready", 8.1),
]


def fake_result():
    entries = [SimpleNamespace(status=s, source="server", timestamp=T0 + timedelta(seconds=dt))
               for s, dt in TIMELINE]
    return SimpleNamespace(_metadata={
        "timeline": entries,
        "parameters": SimpleNamespace(calibration_set_id="cal-123"),
    })


def test_stage_durations_from_timeline():
    d = stage_durations(timeline_entries(fake_result()))
    assert d["validation"] == pytest.approx(0.1)
    assert d["compilation"] == pytest.approx(1.0)
    assert d["queue"] == pytest.approx(3.5)
    assert d["execution"] == pytest.approx(2.5)
    assert d["post_processing"] == pytest.approx(0.4)
    assert d["server_total"] == pytest.approx(8.1)
    assert "fetch_calibration" not in d          # absent stages are skipped


def test_extract_timing_events_and_result_metadata():
    a = IQMResonanceBackendAdapter(quantum_computer="garnet")
    ev = a.extract_timing_events(fake_result(), job_db_id=7)
    names = [e["event_name"] for e in ev]
    assert names[0] == "iqm.timeline.received"   # sorted by timestamp
    assert "iqm.stage.execution" in names and "iqm.stage.queue" in names
    assert all(e["timing_job_id"] == 7 and e["circuit_index"] is None for e in ev)
    meta = a.result_metadata(fake_result())
    assert meta["calibration_set_id"] == "cal-123"
    assert meta["server_stages_s"]["execution"] == pytest.approx(2.5)
    assert a.extract_timing_events(SimpleNamespace(_metadata={}), 1) == []


def test_token_in_config_is_rejected():
    with pytest.raises(ValueError):
        IQMResonanceBackendAdapter(quantum_computer="garnet", token="secret")


def test_missing_token_fails_before_network(monkeypatch):
    pytest.importorskip("iqm.qiskit_iqm")
    monkeypatch.delenv("IQM_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="IQM_TOKEN"):
        IQMResonanceBackendAdapter(quantum_computer="garnet").get_backend()


def test_result_polls_at_adapter_interval():
    pytest.importorskip("iqm.iqm_server_client")
    calls = {}

    class Tracker:
        def wait_for_completion(self, **kw):
            calls.update(kw)

    inner = SimpleNamespace(_job_tracker=Tracker(), result=lambda **kw: "R",
                            job_id=lambda: "job-1")
    a = IQMResonanceBackendAdapter(quantum_computer="garnet", polling_interval=0.05)
    job = _TimedIQMJob(inner, a, submit_utc=T0)
    assert job.result() == "R" and job.job_id() == "job-1"
    assert calls["polling_interval"] == 0.05
    assert a._last_job is job and job.results_utc is not None


def test_single_qubit_depth_survives_iqm_transpile():
    pytest.importorskip("iqm.qiskit_iqm")
    from latency_benchmark.experiments.families import build_circuit_batch
    c = build_circuit_batch(n_circuits=1, n_qubits=2, depth=16,
                            circuit_family="single_qubit", seed=1)[0]
    kept = IQMResonanceBackendAdapter(quantum_computer="fake-garnet")
    merged = IQMResonanceBackendAdapter(quantum_computer="fake-garnet",
                                        optimize_single_qubits=True)
    d_kept = kept.transpile_circuit(c, None, seed_transpiler=42).depth()
    d_merged = merged.transpile_circuit(c, None, seed_transpiler=42).depth()
    assert d_kept > d_merged    # the default must not collapse the depth axis


@pytest.mark.parametrize("family,axis,values", [
    ("single_qubit", "batch", "1,3"),
    ("qft", "width", "2,4"),
])
def test_fake_garnet_end_to_end(tmp_path, family, axis, values):
    pytest.importorskip("iqm.qiskit_iqm")
    db = tmp_path / "iqm.sqlite"
    subprocess.run(
        [sys.executable, "-m", "latency_benchmark.run_experiment",
         "--backend", "iqm_fake_garnet", "--family", family, "--axis", axis,
         "--values", values, "--repetitions", "1", "--shots", "50",
         "--output-db", str(db)],
        check=True,
    )
    rows = sqlite3.connect(db).execute(
        "select backend, success, metadata_json from timing_jobs").fetchall()
    assert len(rows) == len(values.split(","))
    for backend, ok, meta in rows:
        assert (backend, ok) == ("iqm_fake_garnet", 1)
        bm = json.loads(meta)["backend_metadata"]
        assert bm["quantum_computer"] == "fake-garnet" and bm["fake"] is True
