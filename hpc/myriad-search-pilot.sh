#!/bin/bash
#SBATCH --job-name=raglex-search
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=1
#SBATCH --mem=4G
#SBATCH --time=00:25:00
#SBATCH --gres=tmpfs:8G
#SBATCH --output=search-%A_%a.log
set -euo pipefail
umask 077
: "${SLURM_ARRAY_TASK_ID:?Submit this worker as a Slurm array}"
: "${TMPDIR:?Request node-local scratch from Slurm}"
root=$(pwd)
work=$(mktemp -d "$TMPDIR/raglex-search.XXXXXX")
apptainer exec --cleanenv --bind "$root:/batch,$work:/work" "$root/runtime.sif" \
    bash -se -- "$SLURM_ARRAY_TASK_ID" "${RAGLEX_PILOT_CORPUS:-corpus}" "${RAGLEX_PILOT_STRIDE:-}" \
    "${RAGLEX_PILOT_GROUP_WIDTH:-1}" "${SLURM_CPUS_PER_TASK:-1}" <<'WORKER'
set -euo pipefail
umask 077
export PYTHONPATH=/batch/src
export RAGLEX_PILOT_WORK_DSN='host=/work/socket dbname=raglex_pilot user=pilot'
mkdir /work/socket
initdb --locale=en_US.utf8 --encoding=UTF8 --auth=trust -U pilot -D /work/pg >/work/initdb.log
trap 'pg_ctl -D /work/pg -m fast -w stop >/dev/null 2>&1 || true' EXIT
pg_ctl -D /work/pg -l /work/postgres.log -o "-k /work/socket -c listen_addresses=''" -w start
createdb -h /work/socket -U pilot raglex_pilot
task=$1
directory="/batch/$2"
stride=$3
width=$4
if (( width < 1 || width > $5 )); then
    echo "Worker count must fit the allocated CPUs" >&2
    exit 1
fi
compile() {
    local args=(myriad "$directory" --shard "$1")
    if [[ -n $stride ]]; then
        args+=(--stride "$stride")
    fi
    python -m raglex.fulltext.hpc_pilot "${args[@]}"
}
if (( width == 1 )); then
    compile "$task"
else
    : "${stride:?Set the total worker count when grouping workers}"
    shards=$(python -c 'import json,sys; print(len(json.load(open(sys.argv[1]))["shards"]))' "$directory/input.json")
    pids=()
    for ((worker=(task-1)*width+1; worker<=task*width && worker<=shards; worker++)); do
        compile "$worker" &
        pids+=("$!")
    done
    status=0
    for pid in "${pids[@]}"; do
        wait "$pid" || status=1
    done
    exit "$status"
fi
WORKER
