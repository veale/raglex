#!/usr/bin/env python3
"""Run rolling Slurm and PostgreSQL waves for explicitly selected public sources."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import time

REPO = Path(__file__).resolve().parents[1]
REMOTE_ROOT = "Scratch/raglex-search-live"


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def local_job(production, directory, mode, *options):
    config = production["Config"]
    live_env = dict(item.split("=", 1) for item in config["Env"] if "=" in item)
    env = dict(os.environ, RAGLEX_PILOT_SOURCE_DSN=live_env["RAGLEX_DB_URL"],
               RAGLEX_PILOT_TEXT_DIR=live_env.get("RAGLEX_TEXT_DIR", live_env.get("RAGLEX_DATA_DIR", "/data") + "/text"))
    name = f"raglex-relay-{directory.name}-{mode}"
    active = subprocess.run(["docker", "inspect", "--format", "{{.State.Running}}", name],
                            capture_output=True, text=True)
    if active.stdout.strip() == "true":
        ended = subprocess.check_output(["docker", "wait", name], text=True).strip()
        if ended != "0":
            raise subprocess.CalledProcessError(int(ended), ["docker", "wait", name])
        return
    mounts = []
    for mount in production["Mounts"]:
        if mount["Destination"] in ("/data", "/corpora"):
            mounts.extend(("-v", f'{mount["Source"]}:{mount["Destination"]}:ro'))
    subprocess.run([
        "docker", "run", "--rm", "--name", name, "--network", production["HostConfig"]["NetworkMode"],
        "-e", "RAGLEX_PILOT_SOURCE_DSN", "-e", "RAGLEX_PILOT_TEXT_DIR",
        "-e", "PYTHONPATH=/relay-code", "-e", "RAGLEX_DATA_DIR=/relay-job",
        "-e", "RAGLEX_CATALOGUE=/relay-job/pilot.sqlite",
        "-v", f"{name}-jobs:/relay-job", "-v", f"{REPO}/src:/relay-code:ro",
        "-v", f"{directory}:/wave", *mounts, "--entrypoint", "python", config["Image"],
        "-m", "raglex.fulltext.hpc_pilot", mode, "/wave", *options,
    ], env=env, check=True)


def compile_wave(directory, manifest, host, ssh_config):
    ssh = ["ssh", "-F", str(ssh_config), host]
    rsync = ["rsync", "-a", "--partial-dir=.rsync-partial", "-e", f"ssh -F {shlex.quote(str(ssh_config))}"]
    remote = f"{REMOTE_ROOT}/{directory.name}"
    shard_count = len(manifest["shards"])
    results = directory / "myriad"
    results.mkdir(exist_ok=True)
    result_flags = ["--ignore-existing", "--include=shard-*.json", "--include=rows-*.csv.gz", "--exclude=*"]
    history_path = directory / "slurm-jobs.json"
    if history_path.exists():
        jobs = json.loads(history_path.read_text())
    else:
        quota = subprocess.check_output([*ssh, "gquota"], text=True).splitlines()
        used = next((line.split(":")[1].strip() for line in quota if line.startswith("Current Usage:")), "")
        if used.endswith("GiB") and float(used.removesuffix("GiB")) >= 900:
            raise RuntimeError("The Myriad account is near its 1 TiB quota")
        subprocess.run([*ssh, f"umask 077; mkdir -p {remote}/corpus {remote}/src && "
                              f"ln -sfn ../runtime/runtime.sif {remote}/runtime.sif"], check=True)
        subprocess.run([*rsync, "--exclude=__pycache__", f"{REPO}/src/", f"{host}:{remote}/src/"], check=True)
        subprocess.run([*rsync, str(REPO / "hpc/myriad-search-pilot.sh"), f"{host}:{remote}/"], check=True)
        subprocess.run([*rsync, str(directory / "input.json"),
                        *(str(directory / item["file"]) for item in manifest["shards"]),
                        f"{host}:{remote}/corpus/"], check=True)
        jobs = []

    def submit(indices, exclude=()):
        array = ",".join(str(i) for i in indices)
        if len(indices) == shard_count:
            array = f"1-{shard_count}"
        constraint = f"--exclude={','.join(exclude)} " if exclude else ""
        job = subprocess.check_output(
            [*ssh, f"cd {remote} && sbatch --parsable --qos=1cpu72h "
                   f"{constraint}--array={array}%128 myriad-search-pilot.sh"], text=True,
        ).strip()
        jobs.append({"id": job, "tasks": len(indices), "excluded_nodes": list(exclude)})
        write_json(history_path, jobs)
        print(f"{directory.name} Myriad job {job} for {len(indices)} shards", flush=True)

    if not jobs:
        submit(list(range(1, shard_count + 1)))
    deadline = time.monotonic() + 7200
    while time.monotonic() < deadline:
        download = subprocess.run([*rsync, *result_flags, f"{host}:{remote}/corpus/myriad/", f"{results}/"],
                                  capture_output=True, text=True)
        missing = [i for i in range(1, shard_count + 1)
                   if not ((results / f"shard-{i:04d}.json").exists()
                           and (results / f"rows-{i:04d}.csv.gz").exists())]
        if not missing:
            return
        accounting = subprocess.check_output(
            [*ssh, f"sacct -X -j {jobs[-1]['id']} -n -P -o JobID,State,NodeList"], text=True,
        )
        if "|PENDING" in accounting:
            queue = subprocess.check_output(
                [*ssh, f"squeue -j {jobs[-1]['id']} -r -h -o '%i|%T|%r'"], text=True,
            )
            # Slurm can indefinitely hold a failed launch in PENDING. Retire
            # those attempts so the normal missing-shard retry can replace them.
            held = [task for task, state, reason in (line.split("|", 2) for line in queue.splitlines())
                    if state == "PENDING" and reason == "launch failed requeued held"]
            if held:
                subprocess.run([*ssh, "scancel", *held], check=True)
        if download.returncode == 0 and len(accounting.splitlines()) == jobs[-1]["tasks"] and all(
                state.split("|")[1].split()[0] in {"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT",
                                                   "NODE_FAIL", "BOOT_FAIL", "OUT_OF_MEMORY", "PREEMPTED"}
                for state in accounting.splitlines()):
            if len(jobs) >= 3:
                raise RuntimeError(f"Cannot retrieve shards {missing} from {jobs}")
            failed = {}
            for task, state, node in (line.split("|", 2) for line in accounting.splitlines()):
                if (state == "FAILED" and task.replace("_", "").isdigit()
                        and node.replace("-", "").isalnum()):
                    failed.setdefault(node, task)
            excluded = set(jobs[-1].get("excluded_nodes", ()))
            for node, task in failed.items():
                result = subprocess.run(
                    [*ssh, f"grep -qF 'determine user account information' {remote}/search-{task}.log"],
                    capture_output=True,
                )
                if result.returncode == 0:
                    excluded.add(node)
            submit(missing, sorted(excluded))
        time.sleep(15)
    raise RuntimeError(f"Myriad jobs {jobs} did not publish every shard before the deadline")


def export_wave(production, directory, source, cursor, size):
    if shutil.disk_usage(directory.parent).free < 20 * 1024**3:
        raise RuntimeError("The relay volume has less than 20 GiB available")
    directory.mkdir(exist_ok=True)
    if not (directory / "input.json").exists():
        local_job(production, directory, "export", "--outstanding", "--shard-size", "125",
                  "--doc-types", '["judgment","decision","opinion"]',
                  "--sources", json.dumps({source: size}), "--after", json.dumps({source: cursor}))
    manifest = json.loads((directory / "input.json").read_text())
    if list(manifest["requested"]) != [source] or manifest["after"].get(source, "") != cursor:
        raise ValueError(f"Export checkpoint did not match {directory}")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spool", required=True, type=Path)
    parser.add_argument("--first-wave", type=Path)
    parser.add_argument("--wait-for-first-manifest", action="store_true")
    parser.add_argument("--ssh-config", required=True, type=Path)
    parser.add_argument("--ssh-host", required=True)
    parser.add_argument("--production-container", default="raglex-raglex-api-1")
    parser.add_argument("--size", type=int, default=20000)
    parser.add_argument("sources", nargs="+")
    args = parser.parse_args()
    production = json.loads(subprocess.check_output(["docker", "inspect", args.production_container]))[0]
    spool = args.spool.resolve()
    spool.mkdir(parents=True, exist_ok=True)
    state_path = spool / "checkpoint.json"
    state = (json.loads(state_path.read_text()) if state_path.exists()
             else {"sources": args.sources, "source_index": 0, "cursor": "", "wave": 1})
    if state["sources"] != args.sources:
        parser.error("This spool already belongs to a different source sequence")

    def directory_for(checkpoint):
        if checkpoint["wave"] == 1 and args.first_wave:
            return args.first_wave.resolve()
        return spool / f"rolling-{checkpoint['wave']:06d}"

    def prepare(checkpoint):
        directory = directory_for(checkpoint)
        if checkpoint["wave"] == 1 and args.wait_for_first_manifest:
            deadline = time.monotonic() + 1200
            while not (directory / "input.json").exists() and time.monotonic() < deadline:
                time.sleep(5)
        return export_wave(production, directory, args.sources[checkpoint["source_index"]],
                           checkpoint["cursor"], args.size)

    with ThreadPoolExecutor(max_workers=2) as stages:
        upcoming = stages.submit(prepare, state)
        while state["source_index"] < len(args.sources):
            manifest = upcoming.result()
            directory = directory_for(state)
            source = args.sources[state["source_index"]]
            following = {**state, "wave": state["wave"] + 1}
            if source in manifest["exhausted"]:
                following.update(source_index=state["source_index"] + 1, cursor="")
            else:
                following["cursor"] = manifest["scanned_through"][source]
                if following["cursor"] == state["cursor"]:
                    raise RuntimeError(f"The {source} export cursor did not advance")
            if following["source_index"] < len(args.sources):
                upcoming = stages.submit(prepare, following)
            if manifest["documents"]:
                compiling = stages.submit(compile_wave, directory, manifest, args.ssh_host, args.ssh_config)
                result_dir = directory / "myriad"
                while not any(result_dir.glob("shard-*.json")) and not compiling.done():
                    time.sleep(5)
                if compiling.done():
                    compiling.result()
                for attempt in range(3):
                    try:
                        local_job(production, directory, "publish", "--wait-seconds", "7200",
                                  "--gin-pending-mib", "48", "--background-gin-cleanup")
                        break
                    except subprocess.CalledProcessError:
                        if attempt == 2:
                            raise
                        time.sleep(30)
                compiling.result()
                receipts = list((directory / "published").glob("shard-*.json"))
                if len(receipts) != len(manifest["shards"]):
                    raise RuntimeError(f"{directory} is missing publication receipts")
                following["published"] = state.get("published", 0) + sum(
                    json.loads(receipt.read_text())["published"] for receipt in receipts)
            state = following
            write_json(state_path, state)
            print(f"{directory.name} committed; next checkpoint {state}", flush=True)
    print("Selected public-source ranges exhausted; the local backfill handles final reconciliation.", flush=True)


if __name__ == "__main__":
    main()
