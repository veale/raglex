#!/bin/bash
#SBATCH --job-name=raglex-search-runtime
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=2
#SBATCH --mem=4G
#SBATCH --time=00:15:00
#SBATCH --gres=tmpfs:8G
#SBATCH --output=runtime-%j.log
set -euo pipefail
umask 077
: "${TMPDIR:?Request node-local scratch from Slurm}"
export APPTAINER_TMPDIR="$TMPDIR"
export APPTAINER_CACHEDIR="$TMPDIR/cache"
sha256sum --check runtime.sha256
cp runtime.tar "$TMPDIR/"
apptainer build "$TMPDIR/runtime.sif" "docker-archive://$TMPDIR/runtime.tar"
apptainer exec "$TMPDIR/runtime.sif" postgres --version
apptainer exec "$TMPDIR/runtime.sif" python --version
cp "$TMPDIR/runtime.sif" runtime.sif.tmp
mv runtime.sif.tmp runtime.sif
