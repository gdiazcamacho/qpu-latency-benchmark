#!/bin/bash
# Generic direct runner for REST-API backends that don't need a SLURM
# allocation (qexa20 via MQSS, IQM Resonance). Forwards all arguments to
# run_experiment, after checking the token the chosen --backend needs.
#
# Run from repo root, e.g.:
#   bash jobs/run_direct.sh --backend qexa20 --family qft --axis width
#   bash jobs/run_direct.sh --backend qexa20 --family single_qubit --axis batch --values 1 --repetitions 20
#   bash jobs/run_direct.sh --backend iqm_garnet --family single_qubit --axis shot
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [ -f .env ]; then
    echo "Loading credentials from .env"
    set -a
    source .env
    set +a
else
    echo "WARNING: .env not found — tokens must already be in environment"
fi

BACKEND=""
prev=""
for a in "$@"; do
    [ "$prev" = "--backend" ] && BACKEND="$a"
    case "$a" in --backend=*) BACKEND="${a#--backend=}" ;; esac
    prev="$a"
done

case "$BACKEND" in
    qexa20) TOKEN_VAR=MQSS_TOKEN ;;
    iqm_fake*) TOKEN_VAR="" ;;
    iqm_*) TOKEN_VAR=IQM_TOKEN ;;
    *) TOKEN_VAR="" ;;   # fake, or --backend-config: the adapter checks itself
esac
if [ -n "$TOKEN_VAR" ] && [ -z "${!TOKEN_VAR:-}" ]; then
    echo "ERROR: $TOKEN_VAR is not set (needed for --backend $BACKEND). Aborting."
    exit 1
fi

echo "========================================="
echo " QPU Latency Benchmark — direct run"
echo " $(date)"
echo " Repo: $REPO_ROOT"
echo " Args: $*"
echo "========================================="

echo "START $(date +%s.%N)"
python -m latency_benchmark.run_experiment "$@" --date-stamp
echo "END $(date +%s.%N)"
echo "========================================="
echo " Done — $(date)"
echo "========================================="
