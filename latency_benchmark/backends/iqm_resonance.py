"""IQM Resonance (cloud) adapter, plus offline IQM fakes for dry runs.

IQM is the one platform here that exposes a server-side timeline per job
(received, validation, calibration fetch, compilation, queue, execution,
post-processing, ready). This adapter stores every timeline entry and the
derived stage durations in ``timing_events`` via ``extract_timing_events``,
so the walltime measured on the client can be decomposed directly -- the
ground truth the project uses to interpret aggregate-only backends (QMIO).

Measurement choices (all config-visible, recorded in metadata_json):

* Result polling. ``IQMJob.result()`` polls the server at a fixed 1.0 s,
  which would quantise walltime_result_wait to whole seconds. The job
  returned by this adapter waits on the IQM job tracker itself at
  ``polling_interval`` (default 0.2 s) and then calls ``result()``, which
  returns immediately because the job is already terminal.
* ``memory`` (default False): IQM's own default (True) downloads every
  per-shot bitstring, adding a download cost that scales with shots. The
  other backends return counts only, so counts only is the comparable
  setting. Set True to measure the memory-download path.
* ``optimize_single_qubits`` (default False): IQM's transpiler merges
  consecutive single-qubit gates by default, which would collapse the
  depth axis for the single_qubit family. Off, so transpiled depth is
  comparable with QMIO/QExa20 at the same optimization_level.
* ``dd_mode`` (default "disabled"): dynamical decoupling inserts pulses
  server-side and can change execution time; fixed explicitly so it does
  not silently follow a server default.

Credentials: IQM_TOKEN in the environment. IQMProvider rejects a token
passed both as argument and via environment, so only the environment is
used; it is never stored or printed.

Offline: ``quantum_computer: fake-garnet`` (or another IQM fake) runs the
same transpile path on IQM's fake backend with no network or token. Fakes
have no server timeline, so no timing events; their walltimes are local
simulation, useful only to test the pipeline.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .base import BackendAdapter

DEFAULT_URL = "https://resonance.iqm.tech/"
FAKES = {
    "fake-garnet": "IQMFakeGarnet",
    "fake-apollo": "IQMFakeApollo",
    "fake-adonis": "IQMFakeAdonis",
    "fake-deneb": "IQMFakeDeneb",
}

# (event name, start status(es), end status). Statuses are IQM server
# timeline names. A tuple of starts means "first one present wins".
# Observed on Resonance/Garnet (iqm-client 37, 2026-12): created, received,
# validation_*, compilation_*, execution_*, post_processing_*, ready,
# completed -- no fetch_calibration_*, save_sweep_metadata_* or
# pending_execution, so "queue" falls back to compilation_ended.
STAGES = (
    ("intake", "created", "received"),
    ("validation", "validation_started", "validation_ended"),
    ("fetch_calibration", "fetch_calibration_started", "fetch_calibration_ended"),
    ("compilation", "compilation_started", "compilation_ended"),
    ("save_sweep_metadata", "save_sweep_metadata_started", "save_sweep_metadata_ended"),
    ("queue", ("pending_execution", "compilation_ended"), "execution_started"),
    ("execution", "execution_started", "execution_ended"),
    ("post_processing", "post_processing_started", "post_processing_ended"),
    ("finalize", "ready", "completed"),
)
# server_total runs from the first entry to the first of these present.
TERMINAL = ("completed", "ready")
EVENT_PREFIX = "iqm"


def _iso(ts) -> Optional[str]:
    if ts is None:
        return None
    return ts.isoformat() if hasattr(ts, "isoformat") else str(ts)


def _parse(ts) -> Optional[datetime]:
    if isinstance(ts, datetime):
        return ts
    try:
        return datetime.fromisoformat(str(ts))
    except ValueError:
        return None


def timeline_entries(result) -> List[Dict[str, Any]]:
    """Server timeline of a qiskit Result from IQMJob.result(), as a list of
    {status, source, timestamp(datetime)}. Empty for fakes."""
    raw = None
    try:
        raw = result._metadata.get("timeline")
    except Exception:
        raw = None
    out = []
    for e in raw or []:
        status = getattr(e, "status", None)
        status = str(getattr(status, "value", status))
        source = getattr(e, "source", None)
        source = str(getattr(source, "value", source)) if source is not None else None
        ts = _parse(getattr(e, "timestamp", None))
        if ts is not None:
            out.append({"status": status, "source": source, "timestamp": ts})
    out.sort(key=lambda e: e["timestamp"])
    return out


def _first(entries):
    first = {}
    for e in entries:
        first.setdefault(e["status"], e["timestamp"])
    return first


def _stage_start(first, start):
    for s in (start if isinstance(start, tuple) else (start,)):
        if s in first:
            return first[s]
    return None


def stage_durations(entries: List[Dict[str, Any]]) -> Dict[str, float]:
    """Named stage durations in seconds. First occurrence of each status
    wins; stages whose start or end is missing are left out. Named stages
    need not cover every gap -- see step_durations for a full partition."""
    first = _first(entries)
    out = {}
    for name, start, end in STAGES:
        t0 = _stage_start(first, start)
        if t0 is not None and end in first:
            out[name] = (first[end] - t0).total_seconds()
    if entries:
        end = next((first[s] for s in TERMINAL if s in first), entries[-1]["timestamp"])
        out["server_total"] = (end - entries[0]["timestamp"]).total_seconds()
    return out


def step_durations(entries: List[Dict[str, Any]]) -> List[tuple]:
    """(from_status, to_status, seconds) between consecutive timeline
    entries. Sums exactly to last - first, whatever the status names."""
    return [(a["status"], b["status"], (b["timestamp"] - a["timestamp"]).total_seconds())
            for a, b in zip(entries, entries[1:])]


class _TimedIQMJob:
    """Wraps an IQMJob so result() polls at the adapter's interval and the
    client-side wall clock around submit/return is kept for the record."""

    def __init__(self, job, adapter: "IQMResonanceBackendAdapter", submit_utc: datetime):
        self._job = job
        self._adapter = adapter
        self.submit_utc = submit_utc
        self.returned_utc: Optional[datetime] = None
        self.results_utc: Optional[datetime] = None

    def job_id(self):
        return self._job.job_id()

    def result(self, timeout: Optional[float] = None):
        tracker = getattr(self._job, "_job_tracker", None)
        kwargs = {} if timeout is None else {"timeout": timeout}
        if tracker is not None and self._adapter.polling_interval:
            from iqm.iqm_server_client import DEFAULT_TIMEOUT_SECONDS
            tracker.wait_for_completion(
                timeout_secs=timeout if timeout is not None else DEFAULT_TIMEOUT_SECONDS,
                polling_interval=self._adapter.polling_interval,
                progress_callback=lambda *a, **k: None,  # no tqdm bars in job logs
            )
        result = self._job.result(**kwargs)
        self.results_utc = datetime.now(timezone.utc)
        self._adapter._last_job = self
        return result

    def __getattr__(self, item):
        return getattr(self._job, item)


class _TimedIQMBackend:
    """Delegates to the IQM backend; run() injects the adapter's submission
    options and returns a _TimedIQMJob."""

    def __init__(self, backend, adapter: "IQMResonanceBackendAdapter"):
        self._backend = backend
        self._adapter = adapter

    def run(self, circuits, shots: int, **kwargs):
        opts = self._adapter.submission_options()
        opts.update(kwargs)
        submit = datetime.now(timezone.utc)
        job = self._backend.run(circuits, shots=shots, **opts)
        timed = _TimedIQMJob(job, self._adapter, submit)
        timed.returned_utc = datetime.now(timezone.utc)
        return timed

    def __getattr__(self, item):
        return getattr(self._backend, item)


class IQMResonanceBackendAdapter(BackendAdapter):
    name = "iqm_resonance"

    def __init__(self, quantum_computer: str = "garnet", iqm_url: Optional[str] = None,
                 calibration_set_id: Optional[str] = None, use_timeslot: bool = False,
                 memory: bool = False, dd_mode: str = "disabled",
                 polling_interval: float = 0.2, optimize_single_qubits: bool = False,
                 **kwargs):
        if kwargs.get("token"):
            raise ValueError("Do not put the IQM token in the config; set IQM_TOKEN in .env")
        self.options = dict(kwargs)
        self.quantum_computer = str(quantum_computer).lower()
        self.fake = self.quantum_computer in FAKES
        self.iqm_url = iqm_url
        self.calibration_set_id = calibration_set_id
        self.use_timeslot = bool(use_timeslot)
        self.memory = bool(memory)
        self.dd_mode = str(dd_mode).lower()
        self.polling_interval = float(polling_interval) if polling_interval else 0.0
        self.optimize_single_qubits = bool(optimize_single_qubits)
        self._raw = None
        self._backend = None
        self._resolved_url = None
        self._last_job: Optional[_TimedIQMJob] = None

    # ----------------------------------------------------------- backend
    def get_backend(self):
        if self._backend is not None:
            return self._backend
        if self.fake:
            import iqm.qiskit_iqm as qiqm
            self._raw = getattr(qiqm, FAKES[self.quantum_computer])()
            self._backend = self._raw          # local simulation, nothing to wrap
            return self._backend
        if not os.environ.get("IQM_TOKEN"):
            raise RuntimeError("IQM_TOKEN is not set. Put it in .env (see .env.example).")
        from iqm.qiskit_iqm import IQMProvider
        self._resolved_url = self.iqm_url or os.environ.get("IQM_SERVER_URL") or DEFAULT_URL
        provider = IQMProvider(self._resolved_url, quantum_computer=self.quantum_computer)
        kwargs = {"calibration_set_id": self.calibration_set_id} if self.calibration_set_id else {}
        self._raw = provider.get_backend(**kwargs)
        self._backend = _TimedIQMBackend(self._raw, self)
        return self._backend

    def submission_options(self) -> Dict[str, Any]:
        from iqm.iqm_client import CircuitCompilationOptions, DDMode
        return {
            "circuit_compilation_options": CircuitCompilationOptions(dd_mode=DDMode(self.dd_mode)),
            "memory": self.memory,
            "use_timeslot": self.use_timeslot,
        }

    # --------------------------------------------------------- transpile
    def transpile_circuit(self, circuit, backend, optimization_level: int = 0,
                          initial_layout=None, decompose_to_basis: bool = False,
                          seed_transpiler=None):
        """IQM's own transpiler (handles Crystal and Star/MOVE topologies).
        decompose_to_basis is a QExa20 workaround and is ignored here."""
        from iqm.qiskit_iqm import transpile_to_IQM
        if self._raw is None:
            self.get_backend()
        layout = (circuit.metadata or {}).get("initial_layout") or initial_layout
        return transpile_to_IQM(
            circuit, self._raw,
            initial_layout=layout,
            optimize_single_qubits=self.optimize_single_qubits,
            optimization_level=optimization_level,
            seed_transpiler=seed_transpiler,
        )

    # ---------------------------------------------------------- metadata
    def metadata(self):
        meta = {
            "backend_options": dict(self.options),
            "quantum_computer": self.quantum_computer,
            "fake": self.fake,
            "iqm_url": self._resolved_url,
            "use_timeslot": self.use_timeslot,
            "memory": self.memory,
            "dd_mode": self.dd_mode,
            "polling_interval": self.polling_interval,
            "optimize_single_qubits": self.optimize_single_qubits,
        }
        cal = getattr(self._raw, "_calibration_set_id", None)
        if cal is not None:
            meta["calibration_set_id"] = str(cal)
        try:
            from importlib.metadata import version
            meta["iqm_client_version"] = version("iqm-client")
        except Exception:
            pass
        return meta

    def result_metadata(self, result) -> Dict[str, Any]:
        """Per-job facts only known after the result: calibration set used,
        client-side UTC wall clock around submit and result, and the server
        stage durations (also stored as timing_events)."""
        out: Dict[str, Any] = {}
        params = None
        try:
            params = result._metadata.get("parameters")
        except Exception:
            pass
        cal = getattr(params, "calibration_set_id", None)
        if cal is not None:
            out["calibration_set_id"] = str(cal)
        job = self._last_job
        if job is not None:
            out["client_submit_utc"] = _iso(job.submit_utc)
            out["client_run_returned_utc"] = _iso(job.returned_utc)
            out["client_result_utc"] = _iso(job.results_utc)
        stages = stage_durations(timeline_entries(result))
        if stages:
            out["server_stages_s"] = stages
        return out

    def extract_timing_events(self, result, job_db_id: int) -> List[Dict[str, Any]]:
        """One event per timeline entry (iqm.timeline.*, duration = seconds
        since the first entry), one per named stage (iqm.stage.*), and one
        per consecutive pair of entries (iqm.step.a->b), which partitions
        the server time exactly.
        circuit_index is NULL: IQM times the whole job, not each circuit."""
        entries = timeline_entries(result)
        if not entries:
            return []
        t0 = entries[0]["timestamp"]
        events = [{
            "timing_job_id": job_db_id, "circuit_index": None,
            "event_name": f"{EVENT_PREFIX}.timeline.{e['status']}",
            "timestamp": _iso(e["timestamp"]),
            "duration": (e["timestamp"] - t0).total_seconds(),
        } for e in entries]
        first = _first(entries)
        starts = {name: start for name, start, _ in STAGES}
        for name, dur in stage_durations(entries).items():
            ts = _stage_start(first, starts[name]) if name in starts else t0
            events.append({
                "timing_job_id": job_db_id, "circuit_index": None,
                "event_name": f"{EVENT_PREFIX}.stage.{name}",
                "timestamp": _iso(ts), "duration": dur,
            })
        for (a, b, dur), e in zip(step_durations(entries), entries):
            events.append({
                "timing_job_id": job_db_id, "circuit_index": None,
                "event_name": f"{EVENT_PREFIX}.step.{a}->{b}",
                "timestamp": _iso(e["timestamp"]), "duration": dur,
            })
        return events
