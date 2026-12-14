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
    IQMResonanceBackendAdapter, _TimedIQMJob, stage_durations, step_durations, timeline_entries,
)

T0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)
TIMELINE = [  # observed on Garnet 2026-12-14 (job 01a27433-fd5a...); shuffled on purpose
    ("execution_started", 0.2532), ("created", 0.0), ("received", 0.0608),
    ("validation_started", 0.0878), ("validation_ended", 0.0888),
    ("compilation_started", 0.1137), ("compilation_ended", 0.1723),
    ("execution_ended", 0.5871), ("post_processing_started", 0.5884),
    ("post_processing_ended", 0.5990), ("ready", 0.6018), ("completed", 0.7190),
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
    assert d["intake"] == pytest.approx(0.0608)
    assert d["compilation"] == pytest.approx(0.0586)
    assert d["queue"] == pytest.approx(0.0809)        # no pending_execution: from compilation_ended
    assert d["execution"] == pytest.approx(0.3339)
    assert d["finalize"] == pytest.approx(0.1172)
    assert d["server_total"] == pytest.approx(0.7190) # through completed, not ready
    assert "fetch_calibration" not in d               # absent stages are skipped


def test_queue_prefers_pending_execution():
    entries = timeline_entries(fake_result()) + [
        {"status": "pending_execution", "source": "server", "timestamp": T0 + timedelta(seconds=0.2)}]
    entries.sort(key=lambda e: e["timestamp"])
    assert stage_durations(entries)["queue"] == pytest.approx(0.0532)


def test_steps_partition_server_time():
    entries = timeline_entries(fake_result())
    steps = step_durations(entries)
    assert len(steps) == len(entries) - 1
    assert sum(d for _, _, d in steps) == pytest.approx(0.7190)


def test_extract_timing_events_and_result_metadata():
    a = IQMResonanceBackendAdapter(quantum_computer="garnet")
    ev = a.extract_timing_events(fake_result(), job_db_id=7)
    names = [e["event_name"] for e in ev]
    assert names[0] == "iqm.timeline.created"   # sorted by timestamp
    assert "iqm.stage.execution" in names and "iqm.stage.queue" in names
    assert "iqm.step.compilation_ended->execution_started" in names
    assert len(ev) == 12 + 8 + 11        # timeline + named stages + steps
    assert all(e["timing_job_id"] == 7 and e["circuit_index"] is None for e in ev)
    meta = a.result_metadata(fake_result())
    assert meta["calibration_set_id"] == "cal-123"
    assert meta["server_stages_s"]["execution"] == pytest.approx(0.3339)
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
