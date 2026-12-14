"""Run CANNBench staged evaluation as an RSI measure command."""

import argparse
from contextlib import ExitStack, contextmanager
import io
import json
import math
from pathlib import Path, PurePosixPath
import random
import shlex
import shutil
from statistics import fmean, quantiles
import subprocess
import sys
import tarfile
import time


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


from harness import batch_selection as batch


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


# Operators whose specification carries structural invariants measured by invariant_probe.py.  The probe
# only runs when the request itself asks for those invariants, so other CANNBench tasks are unaffected.
INVARIANT_PROBE_OPERATORS = {"GroupedMatmul", "GroupedMatmulSwigluQuant"}
INVARIANT_PROBE_SECONDS = 600
PAIR_COUNT = 2
MAX_DISCARDED_PAIRS = 3


class MeasurementUnavailable(ValueError):
    """A measurement interrupted by the device, transport or timing collection."""


class CandidateTimingUnavailable(MeasurementUnavailable):
    """The candidate passed accuracy but its official timings are incomplete."""


class LeaseTransportUnavailable(MeasurementUnavailable):
    """The SSH connection ended before a device could be reserved."""


def jump_options(settings):
    jump = settings.get("ssh_jump_host")
    if not jump:
        return []
    if not isinstance(jump, str) or jump.startswith("-") or not all(c.isalnum() or c in "-._" for c in jump):
        raise ValueError("Expected a single SSH jump-host alias")
    return ["-J", jump]


def remote_command(settings, script, *, direct=False):
    options = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]
    jump = [] if direct else jump_options(settings)
    command = "bash -c " + shlex.quote(script)
    destination = settings.get("ssh_relay_target")
    if jump and destination:
        if (destination.startswith("-") or not destination
                or not all(c.isalnum() or c in "@.-_" for c in destination)):
            raise ValueError("Expected an SSH destination on the relay")
        # Reuse the authenticated LAN connection for leases and pair transfers. Distribute
        # channels across sockets so jobs on different devices can run concurrently.
        socket = f'ControlPath=~/.ssh/rsi-cannbench-{settings["device_id"] % 8}-%C'
        inner = [*options, "-o", "ControlMaster=auto", "-o", "ControlPersist=180", "-o", socket,
                 destination, command]
        return [*options, jump[1], shlex.join(inner)]
    return [*options, *jump, settings["ssh_host"], command]


class CandidateFailed(ValueError):
    """The candidate itself failed the official evaluation; retrying cannot change it."""


def missing_merged_profiler_output(row):
    recheck = row.get("perf_recheck") or {}
    return (recheck.get("status") == "performance_validation_failed"
            and recheck.get("kind") == "challenge_execution"
            and "merged profiler session did not produce a stable" in (recheck.get("error_msg") or ""))


def parse_report(report, operator, cases, exit_code, *, correctness_only=False, speedup_only=False):
    """Return official facts. Raise for runs that cannot decide candidate fitness."""
    stage = report["result_stage"]
    if stage == "compile_failed" and exit_code:
        return {"compile_failed": True}
    if stage != ("correctness" if correctness_only else "final"):
        raise ValueError(f"Expected a CANNBench final report, got {stage}")
    matches = [item for item in report["operators"] if item["operator"] == operator]
    if len(matches) != 1:
        raise ValueError(f"Expected one official result for {operator}")
    result = matches[0]
    prefix = result["rel_path"] + "_" if result.get("rel_path") else ""
    rows = {str(item["case_id"]).removeprefix(prefix): item for item in result["cases"]}
    if (len(rows) != len(result["cases"]) or set(rows) != set(cases)
            or result["total_cases"] != len(cases)):
        raise ValueError(f"CANNBench case coverage differs: expected {cases}, got {list(rows)}")
    summary = report.get("summary", {})
    if summary.get("reference_invalid_cases") or any(row.get("failure_type") == "reference_invalid"
                                                    for row in rows.values()):
        raise ValueError("CANNBench reference invalid")
    if summary.get("score_valid") is False and not speedup_only:
        raise MeasurementUnavailable("CANNBench reference invalid or score unavailable")

    output = {}
    undecided = []
    for case in cases:
        row = rows[case]
        if missing_merged_profiler_output(row):
            raise MeasurementUnavailable(f"{case}: CANNBench input-challenge profiler did not export stable results")
        status, failure = row["status"], row.get("failure_type")
        recheck = (row.get("perf_recheck") or {}).get("status")
        if status == "success" and not failure and not recheck:
            passed = True
        elif ((status == "failed" and failure in {"precision_mismatch", "compile_runtime_error"})
              or (recheck == "precision_unstable" and failure != "reference_invalid")):
            passed = False
        else:
            # Skipped because the runner could not continue (cascade after a device error).
            # Decide it after the whole report is read: a skip that follows a genuine
            # candidate failure is a consequence of that failure, not an environment problem.
            undecided.append((case, row, status, failure, recheck))
            continue
        latency = row.get("elapsed_us") if passed else None
        score = row.get("perf_score")
        if passed and not correctness_only and (row.get("perf_collection_failed") or not finite(latency) or latency <= 0):
            undecided.append((case, row, status, failure, "perf_unmeasured"))
            continue
        if score is not None and not finite(score):
            if not speedup_only:
                raise ValueError(f"{case}: invalid CANNBench score")
            score=None
        output[case] = {"passed": passed, "case_id": str(row["case_id"]),
                        "status": recheck or failure or status, "elapsed_us": latency,
                        "perf_score": score}
        if finite(row.get("baseline_perf_us")) and row["baseline_perf_us"] > 0:
            output[case]["baseline_perf_us"] = row["baseline_perf_us"]
    if undecided:
        if any(not item["passed"] for item in output.values()):
            # The candidate already failed: blame it for the skipped cases so the run gets a
            # verdict instead of retrying the same frozen source forever.
            for case, row, status, failure, recheck in undecided:
                precision_ok = (status == "success" and not failure and recheck == "perf_unmeasured"
                                and (row.get("accuracy") or {}).get("passed") is True)
                output[case] = {"passed": precision_ok, "case_id": str(row["case_id"]),
                                "status": recheck or failure or status, "elapsed_us": None,
                                "perf_score": None}
        else:
            case, _row, status, failure, recheck = undecided[0]
            error = MeasurementUnavailable if recheck == "perf_unmeasured" else ValueError
            raise error(f"{case}: CANNBench result unavailable ({status}, {failure}, {recheck})")
    passed = all(row["passed"] for row in output.values())
    score = result.get("score") if report.get("contains_performance") else None
    if passed and (exit_code != 0 or (not speedup_only and not correctness_only and not finite(score))):
        raise ValueError(f"CANNBench did not complete scoring (exit {exit_code})")
    return {"score": score if finite(score) else None, "cases": output, "device": report.get("device"),
            "environment": report.get("setup_info", {}).get("environment", {})}


def environment_lines(settings):
    lines = []
    if settings.get("env_script"):
        lines.append("source " + shlex.quote(settings["env_script"]) + " || exit")
    if directories := settings.get("library_dirs"):
        lines.append("export LD_LIBRARY_PATH=" + shlex.quote(":".join(directories)) + '${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}')
    return lines


def measurement_queue(settings_file, request):
    experiment = settings_file.resolve().parent.parent
    policy = experiment.parent / "first-baseline-campaigns.json"
    if not policy.is_file():
        return None
    for name in json.loads(policy.read_text(encoding="utf-8-sig")):
        manifest = json.loads((experiment.parent / name / "manifest.json").read_text(encoding="utf-8-sig"))
        task = next((t for t in manifest["tasks"] if t["run"] == experiment.name), None)
        if task:
            status_path = experiment.parent / name / "status.json"
            if manifest.get("prefer_score_below") is not None and status_path.is_file():
                entry = json.loads(status_path.read_bytes())["tasks"].get(task["name"], {})
                if "below_score_priority" in entry:
                    return "first_baseline" if entry["below_score_priority"] else "optimization"
            return "first_baseline" if request.get("bootstrap") else "optimization"
    return None


@contextmanager
def reserve_batch_device(settings, pool, work, queue=None, *, one_scan=False, shared=False):
    """Hold the same remote flock used by fixed-device workers until this batch exits."""
    devices = pool["devices"]
    if (pool.get("ssh_host") != settings.get("ssh_host") or not settings.get("ssh_host")
            or not isinstance(devices, list) or not devices
            or any(type(d) is not int or d < 0 for d in devices)):
        raise ValueError("Invalid CANNBench device pool for this host")
    preferred = settings["device_id"]
    ordered = sorted(set(devices), key=lambda d: (d < preferred, d))
    script = """
allow_shared=SHARED
queue=QUEUE
if [[ -n "$queue" ]]; then
  exec 8>"/tmp/rsi-cannbench-first-baseline-$UID.lock" || exit 75
  if [[ "$queue" = first_baseline ]]; then flock -s 8 || exit 75; fi
fi
optimization_may_enter() {
  [[ "$queue" != optimization ]] || { flock -xn 8 && flock -u 8; }
}
mapping=$(timeout 15 npu-smi info -m) || exit 75
deadline=$((SECONDS + WAIT))
while (( SECONDS < deadline )); do
  if ! optimization_may_enter; then BUSY; continue; fi
  for id in DEVICES; do
    exec 9>"/tmp/rsi-cannbench-npu-$id.lock"
    if flock -n 9; then
      read -r board chip <<< "$(awk -v id="$id" '$1 ~ /^[0-9]+$/ && $3 == id {print $1, $2; exit}' <<< "$mapping")"
      if [[ -n "$chip" ]] && info=$(timeout 8 npu-smi info -t proc-mem -i "$board" -c "$chip"); then
        if [[ "$info" == *"No process in device"* ]]; then
          occupancy=idle
        elif [[ "$allow_shared" == 1 && "$info" == *"Process id:"* ]]; then
          occupancy=shared
        else
          exec 9>&-
          continue
        fi
        if ! optimization_may_enter; then exec 9>&-; break; fi
        if [[ -n "$queue" ]]; then exec 8>&-; fi
        echo "RSI_DEVICE $id $$ $occupancy"
        read -r release
        exit 0
      fi
    fi
    exec 9>&-
  done
  BUSY
done
exit 75
""".replace("SHARED", str(int(shared))).replace("QUEUE", shlex.quote(queue or "")).replace("DEVICES", " ".join(map(str, ordered))).replace("WAIT", str(int(settings.get("device_wait_seconds", 600)))).replace("BUSY", "exit 75" if one_scan else "sleep 5")
    ssh = remote_command(settings, script)
    record = work / "device-assignment.json"
    assignment = {"host": settings["ssh_host"], "preferred": preferred, "devices": devices, "status": "waiting"}
    if queue:
        assignment["queue"] = queue
    record.write_text(json.dumps(assignment), encoding="utf-8")
    with (work / "device-queue.log").open("ab") as log, subprocess.Popen(
            ssh, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True) as lease:
        try:
            for line in lease.stdout:
                fields = line.split()
                if len(fields) == 4 and fields[0] == "RSI_DEVICE" and fields[3] in ("idle", "shared"):
                    device, pid = map(int, fields[1:3])
                    occupancy = fields[3]
                    if device not in devices or pid <= 0:
                        raise MeasurementUnavailable("Invalid device lease")
                    break
            else:
                if lease.wait() == 255:
                    raise LeaseTransportUnavailable("SSH connection to device pool failed; see device-queue.log")
                raise MeasurementUnavailable("No available device lease; see device-queue.log")
            assignment.update(status="assigned", device_id=device, lease_pid=pid, occupancy=occupancy)
            if settings.get("ssh_jump_host"):
                assignment["ssh_jump_host"] = settings["ssh_jump_host"]
            record.write_text(json.dumps(assignment), encoding="utf-8")
            yield {**settings, "device_id": device, "lease_pid": pid, "occupancy": occupancy}
            if lease.poll() is not None:
                raise MeasurementUnavailable("Device lease lost during measurement")
        finally:
            try:
                lease.stdin.close()
            except BrokenPipeError:
                pass
            try:
                lease.wait(timeout=10)
            except subprocess.TimeoutExpired:
                lease.kill()
                lease.wait()


@contextmanager
def measurement_device(settings_file, settings, pool, work, queue=None):
    policy_file = settings_file.resolve().parent.parent.parent / "measurement-hosts.json"
    policy = json.loads(policy_file.read_text(encoding="utf-8-sig")) if policy_file.is_file() else {}
    hosts = [(settings, pool)]
    if (policy and settings.get("ssh_host") == policy["source_host"]
            and settings.get("runner_revision") == policy["runner_revision"]
            and settings.get("build_soc") == policy["build_soc"]):
        for host in policy["additional_hosts"]:
            name = host["ssh_host"]
            if not name or name.startswith("-") or any(c.isspace() for c in name):
                raise ValueError("Expected an SSH hostname or alias in measurement-hosts.json")
            overrides = {k: host[k] for k in ("ssh_host", "checkout", "env_script", "library_dirs")}
            overrides["ssh_jump_host"] = host.get("ssh_jump_host")
            overrides["ssh_relay_target"] = host.get("ssh_relay_target")
            hosts.append(({**settings, **overrides}, {"ssh_host": name, "devices": host["devices"]}))
    placement_file = settings_file.resolve().parent.parent / "handoff/next-measurement-route.json"
    placement = json.loads(placement_file.read_text(encoding="utf-8-sig")) if placement_file.is_file() else None
    if placement:
        selected = next(((runtime, devices) for runtime, devices in hosts
                         if runtime["ssh_host"] == placement["host"]), None)
        available = placement["devices"]
        if (selected is None or not isinstance(available, list) or not available
                or any(type(card) is not int or card not in selected[1]["devices"] for card in available)):
            raise ValueError("Requested measurement route is outside this run's approved device pool")
        runtime, devices = selected
        runtime = {**runtime, "device_id": available[0]}
        if placement.get("direct"):
            runtime.update(ssh_jump_host=None, ssh_relay_target=None)
        scans = ((False, [(runtime, {**devices, "devices": available})]),)
    else:
        # Check every host for an idle card first. Prefer the primary when sharing.
        idle_hosts = hosts.copy()
        random.shuffle(idle_hosts)
        scans = ((False, idle_hosts), (True, hosts))
    deadline = time.monotonic() + settings.get("device_wait_seconds", 600)
    with ExitStack() as leases:
        while time.monotonic() < deadline:
            for shared, candidates in scans:
                for runtime, devices in candidates:
                    with (work / "device-queue.log").open("a", encoding="utf-8") as log:
                        mode = "allow_shared" if shared else "idle"
                        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} probing {runtime['ssh_host']} {mode}", file=log)
                    routes = [runtime]
                    if runtime.get("ssh_jump_host"):
                        routes.append({**runtime, "ssh_jump_host": None})
                    for route in routes:
                        try:
                            assigned = leases.enter_context(reserve_batch_device(
                                route, devices, work, queue=queue, one_scan=True, shared=shared))
                        except LeaseTransportUnavailable:
                            continue
                        except MeasurementUnavailable:
                            break
                        # Never switch devices inside a batch.
                        if placement:
                            placement_file.unlink()
                        yield assigned
                        return
            time.sleep(min(random.uniform(6, 12), max(0, deadline - time.monotonic())))
    raise MeasurementUnavailable("No available device lease across measurement hosts; see device-queue.log")


def occupancy_check():
    return [
        'info=$(timeout 10 npu-smi info -t proc-mem -i "$board" -c "$chip") || exit 75',
        'if [[ "$info" == *"No process in device"* ]]; then echo "RSI occupancy=idle";',
        'elif [[ "$info" == *"Process id:"* ]]; then echo "RSI occupancy=shared";',
        'else echo "RSI NPU: unknown device status"; exit 75; fi',
    ]


def device_queue(settings):
    device = settings["device_id"]
    wait = settings.get("device_wait_seconds", 600)
    lock = [
        f'exec 9>/tmp/rsi-cannbench-npu-{device}.lock',
        f'flock -w {wait} 9 || {{ echo "RSI NPU {device}: queue timeout"; exit 75; }}']
    if "lease_pid" in settings:
        owner = int(settings["lease_pid"])
        lock = [f'test "$(readlink /proc/{owner}/fd/9)" = /tmp/rsi-cannbench-npu-{device}.lock || exit 75']
    return [*lock,
        f'location=$(timeout 10 npu-smi info -m | awk -v id={device} \'$1 ~ /^[0-9]+$/ && $3 == id {{print $1, $2; exit}}\')',
        'read -r board chip <<< "$location"',
        'test -n "$chip" || { echo "RSI NPU: cannot resolve physical chip"; exit 75; }',
        *occupancy_check(),
        f'echo "RSI NPU {device}: reserved"',
    ]


def runner_script(settings, timeout, *, case_id=None, correctness_only=False, probe_names=None,
                  reserve_device=True, stream_cases=None):
    argv = ["bash", "scripts/run_evaluation.sh",
            "--task-dir", settings["task_dir"], "--operator", settings["operator"],
            "--device-id", str(settings["device_id"])]
    if correctness_only:
        argv.append("--no-perf")
    if case_id is not None:
        argv.extend(("--case-id", case_id))
    lines = ["set -e", "cd " + shlex.quote(settings["checkout"]) + " || exit", *environment_lines(settings)]
    if revision := settings.get("runner_revision"):
        lines.extend(['revision=$(git rev-parse HEAD) || exit',
                      'printf "CANNBench revision %s\\n" "$revision"',
                      'test "$revision" = ' + shlex.quote(revision) + ' || { echo "CANNBench revision changed"; exit 1; }'])
    if soc := settings.get("build_soc"):
        lines.append("export CANN_BENCH_SOURCE_BUILD_ARGS=" + shlex.quote("--soc=" + soc))
    if settings.get("isolate_python"):
        lines.extend(['venv="$(dirname "$1")/.rsi-venv"',
                      'python3 -m venv --system-site-packages "$venv" || exit',
                      'source "$venv/bin/activate" || exit'])
    if settings.get("ssh_host") and reserve_device:
        lines.extend(device_queue(settings))
    evaluate = shlex.join(["timeout", "--kill-after=5", str(timeout), *argv]) + ' --source-dir "$1" --reports-dir "$2"'
    if stream_cases and not correctness_only:
        # Run the installed CANNBench once; leave the official checkout untouched.
        helper = Path(__file__).with_name("precision_stream.py").read_text(encoding="utf-8")
        evaluate = (shlex.join(["python3", "-c", helper]) + ' "$2" ' +
                    shlex.join([settings["operator"], json.dumps(stream_cases)]) + " " + evaluate)
    lines.append("rc=0; " + evaluate + " || rc=$?" if probe_names else evaluate)
    if probe_names:
        # Measure the operator specification's structural invariants with the candidate wheel that the
        # evaluation just installed into the active venv.  The probe never changes the evaluation verdict:
        # it only writes reports/invariants.json, which the controller merges into the measurement.
        lines.extend([
            'if (( rc != 0 )); then (( rc == 1 )) && compgen -G "$2/cann_final_eval_*.json" >/dev/null || exit "$rc"; fi',
            'probe="$(dirname "$1")/probe.py"',
            'names="$(dirname "$1")/invariants-names.json"',
            f'ASCEND_RT_VISIBLE_DEVICES={settings["device_id"]} RSI_PROBE_DEVICE=npu:0 '
            f'timeout --kill-after=5 {INVARIANT_PROBE_SECONDS} python3 "$probe" '
            + shlex.quote(settings["task_dir"])
            + ' "$2" "$names" "$1" > "$2/probe.log" 2>&1 || true',
            'exit "$rc"',
        ])
    return "\n".join(lines)



def build_script(settings, timeout):
    arguments = ["timeout", "--kill-after=5", str(timeout), "bash", "build.sh"]
    if soc := settings.get("build_soc"):
        arguments.append("--soc=" + soc)
    lines = ["set -e", *environment_lines(settings)]
    lines.extend(['cd "$1" || exit', shlex.join(arguments) + " || exit",
                  'mkdir -p "$2"', 'cp dist/cann_bench-*.whl "$2/"'])
    return "\n".join(lines)


def run_remote(settings, source, work, timeout, command, extra_files=None, baseline=None):
    """Stream the source to a fresh SSH work directory and return the official reports."""
    archive = work / "submission.tar.gz"
    received = work / "reports.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        def portable_member(member):
            # The NPU host and Windows controller may differ by several minutes.
            member.mtime = 0
            return member

        tar.add(source, arcname="source", filter=portable_member)
        if baseline is not None:
            tar.add(baseline, arcname="baseline/source", filter=portable_member)
        for name, data in (extra_files or {}).items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))
    script = "\n".join([
        "set -e", "echo RSI_REMOTE_STARTED >&2", "exec 3>&2", 'job=$(mktemp -d)', """trap 'rm -rf -- "$job"' EXIT""",
        'tar -xzf - -C "$job"', 'mkdir "$job/reports"',
        'rc=0', '(\nset -- "$job/source" "$job/reports"\n' + command
        + '\n) >"$job/runner.log" 2>&1 || rc=$?',
        'printf "%s\\n" "$rc" >"$job/exit-code"',
        # Ship machine-readable and human-readable stage output, without large profiler trees.
        'cd "$job"', 'shopt -s nullglob',
        'tar -czf - runner.log exit-code reports/cann_*_eval_* reports/cann_bench-*.whl'
        ' $(test -f reports/invariants.json && echo reports/invariants.json)'
        ' $(test -f reports/probe.log && echo reports/probe.log)'
        + (' reports/*/runner.log reports/*/exit-code reports/*/reports/cann_*_eval_*'
           ' reports/*/reports/invariants.json reports/*/reports/probe.log' if baseline is not None else ''),
    ])
    ssh_log = work / "ssh.log"
    deadline = time.monotonic() + timeout + 15
    for attempt in range(3):
        with archive.open("rb") as stdin, received.open("wb") as stdout, ssh_log.open("ab+") as stderr:
            start = stderr.tell()
            try:
                ssh = remote_command(settings, script, direct=attempt == 1)
                subprocess.run(ssh, stdin=stdin, stdout=stdout, stderr=stderr, check=True,
                               timeout=max(1, deadline - time.monotonic()))
                break
            except subprocess.CalledProcessError as error:
                stderr.seek(start)
                diagnostic = stderr.read().lower()
                # Only retry an SSH handshake that never reached the remote command.
                before_login = b"rsi_remote_started" not in diagnostic and (
                    b"banner exchange" in diagnostic or b"kex_exchange_identification" in diagnostic
                    or any(line.startswith(b"connection closed by ") for line in diagnostic.splitlines())
                    or b"session open refused" in diagnostic)
                if error.returncode != 255 or not before_login or attempt == 2 or time.monotonic() + 5 >= deadline:
                    raise
        time.sleep(random.uniform(2, 5))
    with tarfile.open(received, "r:gz") as tar:
        for member in tar:
            path = PurePosixPath(member.name)
            side = len(path.parts) >= 3 and path.parts[:2] in {
                ("reports", "baseline"), ("reports", "candidate")}
            parts = path.parts[2:] if side else path.parts
            report = (len(parts) == 2 and parts[0] == "reports"
                      and path.name.startswith("cann_") and path.suffix in {".json", ".md", ".html", ".whl"})
            probe = parts in {("reports", "invariants.json"), ("reports", "probe.log")}
            if member.isfile() and (parts in {("runner.log",), ("exit-code",)} or report or probe):
                tar.extract(member, path=work, filter="data")
    archive.unlink()
    received.unlink()
    return int((work / "exit-code").read_text(encoding="utf-8"))


def run_submission(settings, source, work, timeout, command, extra_files=None, baseline=None):
    work.mkdir()
    if not (source / "build.sh").is_file():
        raise ValueError(f"{source} must be a CANNBench submission project with build.sh")
    if baseline is not None and not (baseline / "build.sh").is_file():
        raise ValueError(f"{baseline} must be a CANNBench submission project with build.sh")
    if settings.get("ssh_host"):
        return run_remote(settings, source, work, timeout, command, extra_files=extra_files, baseline=baseline)
    staged = work / "source"
    shutil.copytree(source, staged)
    if baseline is not None:
        shutil.copytree(baseline, work / "baseline/source")
    for name, data in (extra_files or {}).items():
        (work / name).write_bytes(data)
    with (work / "runner.log").open("wb") as log:
        return subprocess.run(["bash", "-c", command, "cannbench", str(staged), str(work / "reports")],
                              stdout=log, stderr=subprocess.STDOUT, timeout=timeout + 10).returncode


def run_side(settings, request, side, work, timeout, *, correctness_only=False, case_id=None,
             probe_names=None, extra_files=None):
    command = runner_script(settings, timeout, case_id=case_id, correctness_only=correctness_only,
                            probe_names=probe_names,
                            stream_cases=request.get("cases") if side == "candidate" and request.get("early_precision") else None)
    transport_timeout = timeout + (settings.get("device_wait_seconds", 600) if settings.get("ssh_host") else 0)
    if probe_names:
        transport_timeout += INVARIANT_PROBE_SECONDS + 5
    exit_code = run_submission(settings, Path(request[side]), work, transport_timeout, command,
                               extra_files=extra_files)

    return read_side(settings, request, side, work, exit_code, correctness_only=correctness_only)


def read_side(settings, request, side, work, exit_code, *, correctness_only=False):
    if exit_code == 75:
        raise MeasurementUnavailable(f"{side}: CANNBench NPU {settings['device_id']} unavailable, see {work / 'runner.log'}")
    early_stop = side == "candidate" and exit_code == 42 and request.get("early_precision")
    if early_stop:
        correctness_only = True
    stage = "correctness" if correctness_only else "final"
    reports = sorted((work / "reports").glob(f"cann_{stage}_eval_*.json"))
    if not reports:
        reports = sorted((work / "reports").glob("cann_compile_failed_eval_*.json"))
    if len(reports) != 1:
        raise MeasurementUnavailable(f"{side}: expected one official report (exit {exit_code}), see {work / 'runner.log'}")
    result = parse_report(json.loads(reports[0].read_text(encoding="utf-8")), settings["operator"],
                          request["cases"], exit_code, correctness_only=correctness_only,
                          speedup_only=batch.active(request))
    if early_stop:
        from cannbench.precision_stream import verdict
        count = verdict(json.loads(reports[0].read_text(encoding="utf-8")), settings["operator"], request["cases"])
        if count is None or batch.enough_cases(count, len(request["cases"])):
            raise MeasurementUnavailable("Invalid early-stop evidence")
        result["timing_skipped"] = "below_half"
    return result, reports[0]


def pair_side_verdict(side, work, speedup_only=False):
    """Classify one finished pair side without parsing: failed, unavailable or complete.

    Only a side that actually produced a final official report may be blamed on the
    candidate. A side that died without a report (device preempted, transport cut,
    cascade) is an environment problem and must stay retryable.
    """
    report_dir = work / "reports" / side
    code_path = report_dir / "exit-code"
    if not code_path.is_file():
        return "unavailable"
    code = int(code_path.read_text())
    if code == 75:
        return "unavailable"
    finals = sorted(report_dir.glob("reports/cann_final_eval_*.json"))
    if not finals:
        # No official verdict was produced, so the failure cannot be attributed to
        # the candidate source; treat it as a measurement that has to be retried.
        return "unavailable"
    if len(finals) != 1:
        return "unavailable"
    report = json.loads(finals[0].read_text(encoding="utf-8"))
    if any(missing_merged_profiler_output(row)
           for operator in report.get("operators", ()) for row in operator.get("cases", ())):
        return "unavailable"
    summary = report.get("summary", {})
    if summary.get("reference_invalid_cases"):
        return "unavailable"
    if not speedup_only and summary.get("score_valid") is False and not summary.get("reference_invalid_cases"):
        return "unavailable"
    if (code in (0, 1) and summary.get("total_cases", 0) > 0
            and summary.get("passed_cases") == summary["total_cases"]
            and summary.get("performance_unmeasured_cases", 0) > 0):
        return "timing_incomplete"
    return "failed" if code else "complete"


def attach_invariants(raw, names, evidence, work):
    """Merge the device probe's invariant measurements into the precision records."""
    path = work / evidence
    if not path.is_file():
        log = work / evidence.parent / "probe.log"
        detail = ""
        if log.is_file():
            detail = "; probe log: " + log.read_text(encoding="utf-8", errors="replace")[-800:]
        raise ValueError(f"invariant probe produced no evidence: {evidence}{detail}")
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if payload.get("names") != list(names):
        raise ValueError("invariant probe measured different invariants than the specification")
    kinds = payload.get("kinds") or []
    if len(kinds) != len(names) or len(set(kinds)) != len(kinds):
        raise ValueError("Incomplete or duplicate invariant probe mapping")
    evidence_name = evidence.as_posix()
    for case, row in raw["precision"].items():
        if not row["passed"]:
            continue
        entry = (payload.get("cases") or {}).get(str(case))
        if not entry:
            detail = (payload.get("errors") or {}).get(str(case), "not measured")
            raise ValueError(f"{case}: invariant probe did not run ({detail})")
        checks = {}
        for name, kind in zip(names, kinds):
            values = entry["checks"][kind]
            checks[name] = {"max_error": values["max_error"], "tolerance": values["tolerance"],
                            "evidence": evidence_name}
        row["invariant_checks"] = checks
    if evidence_name not in raw["evidence"]:
        raw["evidence"].append(evidence_name)


def interface_defect(directory):
    """True when the runner log shows the wheel exposed no callable operator interface.

    A submission that registers nothing in its `cann_bench` package is a defect of the candidate,
    not of the device or the transport, so it has to become a build verdict instead of an
    environment failure.  The staged runner prints `prepare_skip_build` only from the traceback of
    that scan, which keeps the detection independent of the log encoding.
    """
    log = directory / "runner.log"
    if not log.is_file():
        return False
    text = log.read_text(encoding="utf-8", errors="replace")
    return "prepare_skip_build" in text or "scan_interfaces" in text


def invariant_probe_path(request, settings):
    if settings["operator"] in INVARIANT_PROBE_OPERATORS:
        return Path(__file__).with_name("invariant_probe.py")
    if not request.get("reference"):
        raise ValueError("No frozen reference directory for invariant probe")
    reference = Path(request["reference"]).resolve(strict=True)
    probe = reference / "invariant_probe.py"
    if not probe.is_file() or probe.resolve().parent != reference:
        raise ValueError(f"Acceptor must supply an executable probe for the frozen invariants: {probe}")
    return probe


def measure_once(settings, request, work):
    timeout = settings["timeout_seconds"]
    sides = ["candidate"] if request.get("bootstrap") else ["candidate", "baseline"]
    if len(sides) == 2 and (request["round"] + request["attempt"]) % 2:
        sides.reverse()
    probe_names = None
    probe_files = None
    if request.get("selection_policy") != batch.CANNBENCH_POLICY and request.get("required_invariants"):
        probe_names = list(request["required_invariants"])
        probe_files = {
            "probe.py": invariant_probe_path(request, settings).read_bytes(),
            "invariants-names.json": json.dumps({"names": probe_names}, ensure_ascii=False).encode("utf-8"),
        }
    raw = {key: request[key] for key in ("baseline_sha256", "candidate_sha256", "evidence_kind")}
    raw.update(compile={"passed": True, "detail": "CANNBench staged evaluation"}, evidence=[],
               cannbench={"operator": settings["operator"], "order": [], "results": {}})
    for side in sides:
        directory = work / f"cannbench-{side}"
        try:
            result, report = run_side(settings, request, side, directory, timeout,
                                      probe_names=probe_names if side == "candidate" else None,
                                      extra_files=probe_files if side == "candidate" else None)
        except MeasurementUnavailable as error:
            scoped = str(settings.get("task_dir", "")).endswith("kimi_delta_attention")
            if side != "candidate" or not scoped or not interface_defect(directory):
                raise
            log = (directory / "runner.log").relative_to(work).as_posix()
            raw["evidence"].append(log)
            raw["compile"] = {"passed": False,
                              "detail": f"CANNBench: the submitted cann_bench wheel exposes no callable "
                                        f"operator interface ({error})"}
            return raw

        raw["evidence"].extend(path.relative_to(work).as_posix() for path in (report, directory / "runner.log"))
        raw["cannbench"]["order"].append(side)
        result["report"] = report.relative_to(work).as_posix()
        raw["cannbench"]["results"][side] = result
        if result.get("compile_failed"):
            if side == "baseline":
                raise ValueError("The frozen baseline failed CANNBench compilation")
            raw["compile"] = {"passed": False, "detail": "CANNBench reported compile_failed"}
            return raw
        if side == "baseline" and not all(row["passed"] for row in result["cases"].values()):
            raise ValueError("The frozen baseline failed CANNBench correctness")
        if side == "candidate":
            raw["precision"] = {case: {"passed": row["passed"], "detail": "CANNBench " + row["status"]}
                                for case, row in result["cases"].items()}
            if not all(row["passed"] for row in result["cases"].values()):
                break
    if probe_names and raw.get("compile", {}).get("passed") is not False:
        candidate = raw["cannbench"]["results"].get("candidate", {})
        if candidate and needs_speed_evidence(request, raw["precision"]):
            attach_invariants(raw, probe_names, Path("cannbench-candidate/reports/invariants.json"), work)
    results = raw["cannbench"]["results"]
    if set(results) == {"candidate", "baseline"}:
        candidate, baseline = results["candidate"], results["baseline"]
        for field in ("device", "environment"):
            if baseline[field] != candidate[field]:
                raise ValueError(f"CANNBench candidate and baseline report different {field}")
    return raw


def pair_timeout(settings, *, probe=False):
    wait = settings.get("device_wait_seconds", 600)
    return 2 * (settings["timeout_seconds"] + 5) + wait + 30 + (
        INVARIANT_PROBE_SECONDS + 5 if probe else 0)


def measurement_timeout(settings, *, bootstrap=False):
    probe = settings["operator"] in INVARIANT_PROBE_OPERATORS
    if bootstrap:
        return pair_timeout(settings, probe=probe)
    return (PAIR_COUNT + MAX_DISCARDED_PAIRS) * (pair_timeout(settings, probe=probe) + 20)


def pair_script(settings, order, probe_names, stream_cases=None):
    lines = ["set -e", *environment_lines(settings), *device_queue(settings)]
    for index, side in enumerate(order):
        destination = f'"$2/{side}"'
        source = '"$1"' if side == "candidate" else '"$(dirname "$1")/baseline/source"'
        command = runner_script(settings, settings["timeout_seconds"], reserve_device=False,
                                probe_names=probe_names if side == "candidate" else None,
                                stream_cases=stream_cases if side == "candidate" else None)
        if index:
            lines.extend(occupancy_check())
        lines.extend([
            f'mkdir -p {destination}/reports', 'rc=0',
            f'bash -c {shlex.quote(command)} cannbench {source} {destination}/reports'
            f' > {destination}/runner.log 2>&1 || rc=$?',
            f'printf "%s\\n" "$rc" > {destination}/exit-code',
        ])
        if side == "candidate" and stream_cases:
            lines.append('if (( rc == 42 )); then exit 0; fi')
    return "\n".join(lines)


def run_pair(settings, request, work, order, probe_names):
    files = None
    if probe_names:
        files = {"probe.py": invariant_probe_path(request, settings).read_bytes(),
                 "invariants-names.json": json.dumps({"names": probe_names}, ensure_ascii=False).encode()}
    try:
        code = run_submission(settings, Path(request["candidate"]), work,
                              pair_timeout(settings, probe=bool(probe_names)),
                              pair_script(settings, order, probe_names, request.get("cases") if request.get("early_precision") else None), extra_files=files,
                              baseline=Path(request["baseline"]))
    except (subprocess.SubprocessError, tarfile.ReadError) as exc:
        raise MeasurementUnavailable(f"Pair transport or timeout failure ({type(exc).__name__})") from exc
    if code == 75:
        raise MeasurementUnavailable(f"NPU {settings['device_id']} unavailable during the pair")
    if code:
        raise MeasurementUnavailable(f"Paired runner exited with status {code}")
    return read_pair_reports(settings, request, work, order)


def read_pair_reports(settings, request, work, order):
    # A candidate that genuinely failed its own evaluation is a verdict, not noise.
    speedup_only=batch.active(request)
    candidate_code = work / "reports/candidate/exit-code"
    if request.get("early_precision") and candidate_code.is_file() and candidate_code.read_text().strip() == "42":
        raise CandidateFailed("Candidate passed fewer than half the cases")
    candidate_verdict = pair_side_verdict("candidate", work, speedup_only)
    if candidate_verdict == "timing_incomplete":
        if pair_side_verdict("baseline", work, speedup_only) != "complete":
            raise MeasurementUnavailable("Paired reference measurement unavailable")
        raise CandidateTimingUnavailable("candidate: perf_unmeasured in the official paired report")
    if candidate_verdict == "failed" and not batch.has_potential(request):
        raise CandidateFailed("The candidate failed its own CANNBench evaluation")
    results = {}
    for side in order:
        side_work = work / "reports" / side
        code_path = side_work / "exit-code"
        if not code_path.is_file():
            raise MeasurementUnavailable(f"{side}: paired runner did not return an exit status")
        result, report = read_side(settings, request, side, side_work, int(code_path.read_text()))
        result["report"] = report.relative_to(work.parent).as_posix()
        results[side] = result
    return results


def pair_evidence(folder, work):
    return sorted(p.relative_to(work).as_posix() for p in folder.rglob("*") if p.is_file()
                  and (p.name in {"runner.log", "ssh.log", "probe.log", "invariants.json", "exit-code"}
                       or p.name.startswith("cann_") and p.suffix == ".json") and p.stat().st_size)


def slow_pair(pairs, cases):
    """Flag widespread slowdowns, retaining ordinary variation in individual cases."""
    for side in ("baseline", "candidate"):
        affected = {slot: 0 for slot in pairs}
        for case in cases:
            values = {slot: pair["results"][side]["cases"][case]["elapsed_us"]
                      for slot, pair in pairs.items()}
            q1, _, q3 = quantiles(values.values(), n=4, method="inclusive")
            fence = q3 + 1.5 * (q3 - q1)
            for slot, elapsed in values.items():
                others = fmean(v for k, v in values.items() if k != slot)
                if elapsed > fence and elapsed >= 1.20 * others:
                    affected[slot] += 1
        slot = max(affected, key=affected.get)
        if affected[slot] * 2 >= len(cases):
            return slot, f"{side}: systemic high outlier in {affected[slot]}/{len(cases)} cases"
    return None


def merge_pairs(pairs, cases, measured_cases=None):
    results = {}
    for side in ("baseline", "candidate"):
        samples = [pair["results"][side] for pair in pairs]
        merged = dict(samples[0], score=fmean(sample["score"] for sample in samples) if all(finite(sample.get("score")) for sample in samples) else None, cases={})
        for case in cases:
            rows = [sample["cases"][case] for sample in samples]
            if measured_cases is not None and case not in measured_cases:
                merged["cases"][case] = dict(rows[0], elapsed_us=None, perf_score=None)
                continue
            scores = [row["perf_score"] for row in rows]
            merged["cases"][case] = dict(rows[0], elapsed_us=fmean(row["elapsed_us"] for row in rows),
                                         perf_score=fmean(scores) if all(finite(v) for v in scores) else None)
        results[side] = merged
    return results


def write_pair_progress(work, pairs, discarded, status, current=None):
    path = work / "paired-progress.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"status": status, "accepted": sorted(pairs), "discarded": discarded,
                               "current": current}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def needs_speed_evidence(request, precision):
    count = sum(row["passed"] is True for row in precision.values())
    return bool(count) and (count == len(precision) or batch.has_potential(request)
                            and batch.enough_cases(count, len(precision)))


def needs_anchor(request, raw):
    precision = raw.get("precision", {})
    if (request.get("selection_policy") == batch.CANNBENCH_POLICY
            or not needs_speed_evidence(request, precision) or raw.get("potential_unavailable")):
        return False
    names = request.get("required_invariants")
    if names and request.get("selection_policy") == batch.POLICY:
        from harness.evaluation import check_invariants
        passed = {k:dict(v) for k,v in precision.items() if v["passed"]}
        check_invariants(passed, names, raw["evidence"])
        return batch.enough_cases(sum(v["passed"] for v in passed.values()), len(precision))
    return True


def recover_unrankable(settings, request, previous):
    """A failed anchor must not discard a complete, independently unrankable verdict."""
    from harness.runtime import tree_digest, read_json
    if not request.get("bootstrap") or request.get("selection_policy") != batch.POLICY:
        return None
    directory = previous / "cannbench-candidate"
    if not (directory / "exit-code").is_file() or not (previous / "torch-reference").is_dir():
        return None
    if (tree_digest(previous / "candidate") != request["candidate_sha256"]
            or tree_digest(previous / "reference") != tree_digest(Path(request["reference"]))):
        return None
    result, path = read_side(settings, request, "candidate", directory, int((directory / "exit-code").read_text()))
    if not result.get("cases"):
        return None
    result["report"] = path.relative_to(previous).as_posix()
    raw = {k:request[k] for k in ("baseline_sha256", "candidate_sha256", "evidence_kind")}
    raw.update(compile={"passed":True, "detail":"Recovered completed CANNBench evaluation"},
               precision={k:dict(passed=v["passed"],detail="CANNBench "+v["status"]) for k,v in result["cases"].items()},
               evidence=[result["report"], "cannbench-candidate/runner.log"],
               cannbench=dict(operator=settings["operator"],order=["candidate"],results={"candidate":result}))
    if request.get("required_invariants") and needs_speed_evidence(request,raw["precision"]):
        attach_invariants(raw,request["required_invariants"],Path("cannbench-candidate/reports/invariants.json"),previous)
    if needs_anchor(request,raw):
        return None
    if (previous/"device-assignment.json").is_file():
        device=read_json(previous/"device-assignment.json")
        raw["cannbench"].update(measurement_host=device["host"],device_id=device["device_id"])
        raw["evidence"].append("device-assignment.json")
    return raw


def measure(settings, request, work):
    raw=measure_candidate(settings,request,work)
    if request.get("need_pytorch_timing") and needs_anchor(request, raw):
        from cannbench.torch_anchor import measure_anchor
        anchor=measure_anchor(settings,request,work)
        candidate=raw["cannbench"]["results"]["candidate"]
        if any(anchor[k]!=candidate[k] for k in ("device","environment")):
            raise MeasurementUnavailable("PyTorch reference and candidate executed in different environments")
        raw["pytorch_timing"]={"kind":"native_pytorch","evidence":anchor["evidence"]}
        raw["evidence"].extend([anchor["evidence"],anchor["report"]])
    return raw


def measure_candidate(settings, request, work):
    if request.get("bootstrap"):
        return measure_once(settings, request, work)
    raw = {key: request[key] for key in ("baseline_sha256", "candidate_sha256", "evidence_kind")}
    first = ["baseline", "candidate"]
    if (request["round"] + request["attempt"]) % 2 == 0:
        first.reverse()
    pairs, discarded = {}, []
    benchmark = {"operator": settings["operator"], "order": first, "results": {}, "pairs": [],
                 "discarded_pairs": discarded}
    raw.update(compile={"passed": True, "detail": "CANNBench staged evaluation"}, evidence=[],
               cannbench=benchmark)
    names = (None if request.get("selection_policy") == batch.CANNBENCH_POLICY
             else request.get("required_invariants"))
    cases = request["cases"]
    precision = None
    measured_cases = None
    for sequence in range(1, PAIR_COUNT + MAX_DISCARDED_PAIRS + 1):
        slot = next(i for i in range(1, PAIR_COUNT + 1) if i not in pairs)
        order = first if slot % 2 else first[::-1]
        folder = work / f"pair-{sequence:02d}"
        pair = {"slot": slot, "sequence": sequence, "order": order}
        write_pair_progress(work, pairs, discarded, "running", pair)
        try:
            results = run_pair(settings, request, folder, order, names if precision is None else None)
            pair["results"] = results
            candidate, baseline = results["candidate"], results["baseline"]
            if baseline.get("compile_failed") or not all(r["passed"] for r in baseline["cases"].values()):
                raise ValueError("The frozen baseline failed CANNBench build or correctness")
            if candidate.get("compile_failed"):
                raw["compile"] = {"passed": False, "detail": "CANNBench reported compile_failed"}
            else:
                raw["precision"] = {case: {"passed": row["passed"], "detail": "CANNBench " + row["status"]}
                                    for case, row in candidate["cases"].items()}
            passed = [k for k in cases if raw.get("precision", {}).get(k, {}).get("passed")]
            partial = len(passed) != len(cases)
            if raw["compile"]["passed"] and partial and needs_speed_evidence(request, raw["precision"]):
                if any(not finite(candidate["cases"][k].get("elapsed_us")) for k in passed):
                    raw["potential_unavailable"] = "Missing candidate timing on a passing case"
            if measured_cases is not None and measured_cases != passed and raw["compile"]["passed"]:
                raw["potential_unavailable"] = "Accuracy changed across paired runs"
                for k in cases:
                    if k not in measured_cases or k not in passed:
                        raw["precision"][k] = {"passed":False, "detail":"Failed in at least one paired run"}
            if (not raw["compile"]["passed"] or not needs_speed_evidence(request, raw["precision"])
                    or raw.get("potential_unavailable")):
                raw["evidence"].extend(pair_evidence(folder, work))
                benchmark.update(results=results, order=order, pairs=list(pairs.values()))
                write_pair_progress(work, pairs, discarded, "candidate_failed")
                return raw
            reference = next(iter(pairs.values()))["results"]["baseline"] if pairs else baseline
            if baseline["device"] != f"npu:{settings['device_id']}":
                raise MeasurementUnavailable(f"Paired runner reported unexpected device {baseline['device']}")
            for field in ("device", "environment"):
                if candidate[field] != baseline[field] or baseline[field] != reference[field]:
                    raise MeasurementUnavailable(f"Paired runner reports different {field}")
            if precision is None:
                if names:
                    attach_invariants(raw, names, Path(candidate["report"]).parent / "invariants.json", work)
                precision = raw["precision"]
                measured_cases = passed
            pairs[slot] = pair
        except CandidateFailed:
            side_dir = folder / "reports" / "candidate"
            code = int((side_dir / "exit-code").read_text())
            candidate, official = read_side(settings, request, "candidate", side_dir, code)
            candidate["report"] = official.relative_to(work).as_posix()
            benchmark["results"] = {"candidate": candidate}
            if candidate.get("compile_failed"):
                raw["compile"] = {"passed": False, "detail": "CANNBench reported compile_failed"}
            else:
                if not any(not row["passed"] for row in candidate["cases"].values()):
                    raise MeasurementUnavailable("Paired evaluation did not establish a candidate failure")
                raw["precision"] = {k: {"passed": row["passed"], "detail": "CANNBench " + row["status"]}
                                    for k, row in candidate["cases"].items()}
            raw["evidence"].extend(p for p in pair_evidence(folder, work) if p not in raw["evidence"])
            write_pair_progress(work, pairs, discarded, "candidate_failed")
            return raw
        except CandidateTimingUnavailable as exc:
            write_pair_progress(work, pairs, discarded, "candidate_timing_unavailable", dict(pair, reason=str(exc)))
            raise
        except MeasurementUnavailable as exc:
            discarded.append(dict(pair, reason=str(exc)))
            if ("lease_pid" in settings and len(discarded) >= 2
                    and discarded[-2]["sequence"] == sequence - 1
                    and all("unavailable during the pair" in item["reason"] for item in discarded[-2:])):
                write_pair_progress(work, pairs, discarded, "blocked")
                raise MeasurementUnavailable(
                    f"NPU {settings['device_id']} became unavailable twice; release it and retry a fresh batch") from exc
        raw["evidence"].extend(p for p in pair_evidence(folder, work) if p not in raw["evidence"])
        if len(pairs) == PAIR_COUNT:
            flagged = slow_pair(pairs, measured_cases)
            if flagged is None:
                benchmark["pairs"] = [pairs[i] for i in sorted(pairs)]
                benchmark["results"] = merge_pairs(benchmark["pairs"], cases, measured_cases)
                raw["precision"] = precision
                write_pair_progress(work, pairs, discarded, "complete")
                return raw
            slot, reason = flagged
            discarded.append(dict(pairs.pop(slot), reason=reason))
    write_pair_progress(work, pairs, discarded, "blocked")
    last = discarded[-1]["reason"] if discarded else "missing measurements"
    raise MeasurementUnavailable(f"Need {PAIR_COUNT} valid paired groups; got {len(pairs)}. Last rejection: {last}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("settings", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--build", action="store_true", help="RSI target build gate")
    mode.add_argument("--preflight", type=Path, metavar="SOURCE", help="run a submission without agent roles")
    parser.add_argument("--no-perf", action="store_true", help="only evaluate correctness in preflight")
    parser.add_argument("--output", type=Path, help="new output directory for preflight")
    parser.add_argument("--case-id", help="one official case ID for preflight")
    args = parser.parse_args()
    try:
        settings = json.loads(args.settings.read_text(encoding="utf-8-sig"))
        if host := settings.get("ssh_host"):
            if not isinstance(host, str) or host.startswith("-") or any(ch.isspace() for ch in host):
                raise ValueError("Expected an SSH hostname or alias")
        for key in ("checkout", "operator", "task_dir"):
            if not isinstance(settings[key], str) or not settings[key].strip():
                raise ValueError(f"{key} must be a nonempty string")
        if type(settings["device_id"]) is not int or settings["device_id"] < 0:
            raise ValueError("device_id must be a nonnegative integer")
        if type(settings["timeout_seconds"]) is not int or settings["timeout_seconds"] <= 0:
            raise ValueError("timeout_seconds must be a positive integer per side")
        wait = settings.get("device_wait_seconds", 600)
        if type(wait) is not int or wait <= 0:
            raise ValueError("device_wait_seconds must be a positive integer")
        if args.preflight:
            if args.output is None:
                raise ValueError("--preflight requires --output")
            args.output.resolve().parent.mkdir(parents=True, exist_ok=True)
            cases = [args.case_id] if args.case_id is not None else settings["cases"]
            request = {"candidate": str(args.preflight.resolve()), "cases": cases}
            pool_file = args.settings.parent / "device-pool.json"
            if pool_file.is_file():
                work = args.output.resolve()
                work.mkdir()
                pool = json.loads(pool_file.read_text(encoding="utf-8-sig"))
                with measurement_device(args.settings, settings, pool, work) as assigned:
                    result, report = run_side(assigned, request, "candidate", work / "measurement",
                                              settings["timeout_seconds"], correctness_only=args.no_perf,
                                              case_id=args.case_id)
            else:
                result, report = run_side(settings, request, "candidate", args.output.resolve(),
                                          settings["timeout_seconds"], correctness_only=args.no_perf,
                                          case_id=args.case_id)
            normalized = json.dumps({"report": report.relative_to(args.output.resolve()).as_posix(), **result},
                                    ensure_ascii=True, allow_nan=False, indent=2)
            (args.output / "result.json").write_text(normalized + "\n", encoding="utf-8")
            print(normalized)
            return int(not result.get("cases") or not all(r["passed"] for r in result["cases"].values()))
        request = json.load(sys.stdin.buffer)
        if request["evidence_kind"] != "device":
            raise ValueError("CANNBench adapter requires device evidence")
        if args.build:
            source = Path(request["candidate"])
            if not (source / "build.sh").is_file():
                log = Path("candidate-build.log")
                log.write_text("The CANNBench candidate is missing the required build.sh.\n", encoding="utf-8")
                print(json.dumps({"passed": False, "evidence": [log.name]}))
                return 0
            work = Path.cwd() / "cannbench-build"
            timeout = min(settings["timeout_seconds"], max(1, request["timeout_seconds"] - 20))
            code = run_submission(settings, source, work, timeout,
                                  build_script(settings, timeout))
            shutil.copyfile(work / "runner.log", "candidate-build.log")
            wheels = sorted((work / "reports").glob("cann_bench-*.whl"))
            if code == 0 and len(wheels) != 1:
                raise ValueError("CANNBench build did not return one wheel")
            if code == 0:
                shutil.copyfile(wheels[0], request["artifact"])
            result = {"passed": code == 0, "evidence": ["candidate-build.log"]}
        else:
            if not request.get("bootstrap") and request.get("cannbench_pair_count") != PAIR_COUNT:
                raise ValueError(f"Restart the RSI controller to enable the {PAIR_COUNT}-pair CANNBench protocol")
            pool_file = args.settings.parent / "device-pool.json"
            if pool_file.is_file():
                pool = json.loads(pool_file.read_text(encoding="utf-8-sig"))
                queue = measurement_queue(args.settings, request)
                with measurement_device(args.settings, settings, pool, Path.cwd(), queue=queue) as assigned:
                    result = measure(assigned, request, Path.cwd())
                    result["cannbench"]["measurement_host"] = assigned["ssh_host"]
                    result["cannbench"]["device_id"] = assigned["device_id"]
                    result["cannbench"]["occupancy_at_lease"] = assigned["occupancy"]
                    result["evidence"].append("device-assignment.json")
            else:
                result = measure(settings, request, Path.cwd())
        print(json.dumps(result, ensure_ascii=True, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, tarfile.TarError) as error:
        print(f"CANNBench adapter: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
