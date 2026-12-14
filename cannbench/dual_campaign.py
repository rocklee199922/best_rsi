"""Schedule native two-role RSI phases from a migrated CANNBench campaign."""
import argparse
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
import time

from harness.experiments import PROJECT
from harness.runtime import read_json, run_lock, write_json

DONE = {"passed", "exhausted"}


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def result(run):
    file = run / "state.json"
    return read_json(file) if file.is_file() else {"phase": "setup", "status": "ready"}


def serve(manifest, workers, first=(), *, one_per_run=False):
    tasks = read_json(manifest)["tasks"]
    runs = PROJECT / "cannbench/runs"
    names = [task["run"] for task in tasks]
    if one_per_run:
        workers = len(names)
    if len(first) != len(set(first)) or set(first) - set(names):
        raise ValueError("Each priority run must occur once in the campaign")
    pending = deque([*first, *(name for name in names if name not in first)])
    unlimited = {task["run"] for task in tasks if task["target"] is None}
    active = {}
    ready_at = {}
    status_path = manifest.parent / "status.json"
    status = read_json(status_path) if status_path.exists() else {"runs": {}}
    entries = status["runs"]
    logs = manifest.parent / "worker-logs"
    logs.mkdir(exist_ok=True)
    while pending or active:
        for name, worker in list(active.items()):
            code = worker.poll()
            if code is None:
                if one_per_run:
                    current = result(runs / name / "run")
                    entries[name].update(phase=current["phase"], round=current.get("round"),
                                         reason=current.get("reason"))
                continue
            del active[name]
            current = result(runs / name / "run")
            entry = entries[name]
            entry.update(exit=code, status=current["status"], phase=current["phase"],
                         round=current.get("round"), reason=current.get("reason"), finished_at=timestamp())
            print(timestamp(), name, code, current["status"], current["phase"], current.get("round"), flush=True)
            if current["status"] not in DONE and not current.get("precision_hold"):
                if code:
                    ready_at[name] = time.monotonic() + 120
                pending.append(name)
        # A restarted supervisor may have phase workers still finishing from
        # its predecessor. Count those locks before filling the available slots.
        outside = set()
        for name in pending:
            run = (runs / name / "run").resolve()
            if run.parent.parent != runs:
                raise ValueError(f"Invalid migrated run: {name}")
            if not (run / ".lock").exists():
                continue
            try:
                with run_lock(run):
                    pass
            except ValueError:
                outside.add(name)
        scans = len(pending)
        for _ in range(scans):
            if len(active) + len(outside) >= workers:
                break
            name = pending.popleft()
            run = (runs / name / "run").resolve()
            current = result(run)
            entry = entries.setdefault(name, {})
            if name in outside:
                entry.update(status="already_running", phase=current["phase"], round=current.get("round"))
                pending.append(name)
                continue
            if current["status"] in DONE or current.get("precision_hold"):
                entry.update(status=current["status"], phase=current["phase"], round=current.get("round"),
                             reason=current.get("reason"))
                continue
            if ready_at.get(name, 0) > time.monotonic():
                pending.append(name)
                continue
            try:
                with run_lock(run):
                    pass
            except ValueError:
                entry.update(status="already_running", phase=current["phase"], round=current.get("round"))
                pending.append(name)
                continue
            command = [sys.executable, "-B", "-u", str(PROJECT / "rsi.py"), "resume", str(run)]
            if not one_per_run:
                command.extend(["--steps", "1"])
            if name in unlimited and current.get("round_limit", 0) is not None:
                command.append("--unlimited-rounds")
            with (logs / (name + ".out")).open("ab") as out, (logs / (name + ".err")).open("ab") as err:
                worker = subprocess.Popen(command, cwd=PROJECT, stdout=out, stderr=err,
                                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            active[name] = worker
            entry.update(status="running", phase=current["phase"], round=current.get("round"), pid=worker.pid,
                         launched_at=timestamp())
            print(timestamp(), name, "PID", worker.pid, current["phase"], flush=True)
        status.update(pending=[name for name in pending if name not in outside],
                      active=[*active, *sorted(outside)], updated_at=timestamp(), worker_limit=workers,
                      one_per_run=one_per_run)
        write_json(status_path, status)
        if active or pending:
            time.sleep(5)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("manifest", type=Path)
    cli.add_argument("--workers", type=int, default=10)
    cli.add_argument("--one-per-run", action="store_true",
                     help="Give each experiment its own worker and run its phases continuously")
    cli.add_argument("--first", action="append", default=[], metavar="RUN",
                     help="Start this existing run ahead of the ordinary queue")
    args = cli.parse_args()
    if args.workers < 1:
        cli.error("--workers must be positive")
    manifest = args.manifest.resolve(strict=True)
    with run_lock(manifest.parent):
        serve(manifest, args.workers, args.first, one_per_run=args.one_per_run)


if __name__ == "__main__":
    main()
