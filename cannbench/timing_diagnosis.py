"""Recognize a reproducible candidate-side timing violation in official test artifacts."""

import json
import math
import re
import shutil

from harness.runtime import read_json, write_json


COPY_LIMIT = re.compile(r"excessive aclrtMemcpy\s*\(aclrtMemcpy=(\d+)\s*>\s*(\d+) across measured candidate windows\)")
PROTOCOL = ("operator", "cases", "environment", "version", "candidate_sha256", "baseline_sha256",
            "baseline_version", "evidence_kind", "timing_policy", "cannbench_pair_count",
            "bootstrap", "executable", "specification", "required_invariants")


def inspect_report(path, request, revision):
    side = path.parent.parent
    if (side / "exit-code").read_text().strip() not in {"0", "1"}:
        return None
    with (side / "runner.log").open(encoding="utf-8", errors="replace") as log:
        if not any(line.strip() == f"CANNBench revision {revision}" for _, line in zip(range(12), log)):
            return None
    data = read_json(path)
    summary = data.get("summary", {})
    if (data.get("result_stage") != "final" or summary.get("score_valid") is not True
            or summary.get("reference_invalid_cases") != 0 or data.get("passed_cases") != len(request["cases"])
            or not data.get("timestamp") or not data.get("eval_code")):
        return None
    ops = data.get("operators", [])
    if len(ops) != 1 or ops[0].get("operator") != request["operator"]:
        return None
    cases, limits = {}, {}
    prefix = ops[0]["rel_path"] + "_"
    for row in ops[0]["cases"]:
        case = str(row["case_id"]).removeprefix(prefix)
        if (case in cases or row.get("status") != "success" or row.get("failure_type")
                or (row.get("accuracy") or {}).get("passed") is not True):
            return None
        us = row.get("elapsed_us")
        detail = row.get("performance_error_msg") or (row.get("perf_recheck") or {}).get("error_msg") or ""
        recheck = (row.get("perf_recheck") or {}).get("status")
        timed = type(us) in (float, int) and math.isfinite(us) and us > 0 and not row.get("perf_collection_failed")
        if timed and not recheck:
            cases[case] = {"elapsed_us": us}
            continue
        if recheck not in (None, "perf_unmeasured"):
            return None
        match = COPY_LIMIT.search(detail)
        if recheck == "perf_unmeasured" and match and int(match[1]) > int(match[2]):
            limits[case] = int(match[2])
            cases[case] = {"elapsed_us": None, "reason": match[0], "copy_count": int(match[1]), "limit": limits[case]}
        else:
            cases[case] = {"elapsed_us": None, "reason": detail[:600] or "No valid official kernel timing"}
    if set(cases) != set(request["cases"]):
        return None
    return {"id": data["eval_code"], "timestamp": data["timestamp"], "limits": limits, "cases": cases,
            "protocol": [revision, data["framework_version"], data["tasks_version"], data["perf_metric"],
                         data["score_weight_profile"], data["setup_info"]["environment"]]}


def repeated_violation(work, request, revision):
    """Use only separate executions of this version under its frozen measurement protocol."""
    if not (request.get("version") and request.get("candidate_sha256") and revision
            and request.get("evidence_kind") == "device"):
        return None
    seen = {}
    first_observation = None
    pattern = f"{request['attempt']:02}-test-*"
    stages = sorted(work.parent.glob(pattern), key=lambda p: p.stat().st_mtime_ns, reverse=True)
    for stage in stages:
        logs = stage / "measure"
        origin = logs / "request.json"
        if not origin.is_file() or (logs / "reused-from.json").exists():
            continue
        prior = read_json(origin)
        if any(prior.get(k) != request.get(k) for k in PROTOCOL):
            continue
        # Only an actual timing refusal can contribute. A transport timeout,
        # missing reference or successful remeasurement must not become a repair.
        err = logs / "stderr"
        if not err.is_file():
            continue
        reason = err.read_text(encoding="utf-8", errors="replace")[-3000:]
        if not any(s in reason for s in ("perf_unmeasured", "did not collect valid kernel timing")):
            if (logs / "stdout").is_file() and (logs / "stdout").stat().st_size:
                return None
            continue
        reports = (stage.glob("cannbench-candidate/reports/cann_final_eval_*.json") if request.get("bootstrap")
                   else stage.glob("pair-*/reports/candidate/reports/cann_final_eval_*.json"))
        for path in reports:
            try:
                if not request.get("bootstrap"):
                    from cannbench.adapter import pair_side_verdict
                    if pair_side_verdict("baseline", path.parents[3]) != "complete":
                        continue
                sample = inspect_report(path, request, revision)
            except (OSError, ValueError, TypeError, KeyError):
                continue
            if not sample:
                return None
            missing = [k for k, row in sample["cases"].items() if row["elapsed_us"] is None]
            if not first_observation:
                first_observation = {"kind": "timing_incomplete", "candidate": request["version"],
                                     "source": str(path), "precision_passed": len(sample["cases"]),
                                     "valid_timings": len(sample["cases"]) - len(missing),
                                     "cases": sample["cases"], "failed_timing_cases": missing,
                                     "next": "remeasure_same_candidate"}
            if not missing or set(missing) != set(sample["limits"]):
                write_json(work / "timing-observation.json", first_observation)
                return None
            key = json.dumps([sample["protocol"], sample["limits"]], sort_keys=True)
            previous = seen.get(key)
            if not previous:
                seen[key] = (sample, path)
                continue
            other, other_path = previous
            if other["id"] == sample["id"] or other["timestamp"] == sample["timestamp"]:
                continue
            # Retried tester handoffs must retain the two original source paths.
            evidence = []
            originals = []
            for i, src in enumerate((path, other_path), 1):
                dest = work / "timing-evidence" / f"{i}-{src.name}"
                dest.parent.mkdir(exist_ok=True)
                shutil.copyfile(src, dest)
                evidence.append(dest.relative_to(work).as_posix())
                originals.append(src.relative_to(work.parent.parent.parent).as_posix())
            diagnosis = {"kind": "candidate_window_copy_limit", "candidate": request["version"],
                         "candidate_sha256": request["candidate_sha256"], "runner_revision": revision,
                         "original_reports": originals, "reports": evidence[:], "cases": other["cases"],
                         "failed_timing_cases": sorted(sample["limits"]), "precision_passed": len(sample["cases"]),
                         "valid_timings": len(sample["cases"]) - len(sample["limits"])}
            write_json(work / "timing-diagnosis.json", diagnosis)
            return diagnosis
    if first_observation:
        write_json(work / "timing-observation.json", first_observation)
    return None


def rejection_report(diagnosis, request):
    rows = {k: {"case_id": k, "passed": v["elapsed_us"] is not None, "precision_passed": True,
                "elapsed_us": v["elapsed_us"], "perf_score": None,
                "status": "perf_unmeasured" if v["elapsed_us"] is None else "success"}
            for k, v in diagnosis["cases"].items()}
    return {"schema": "operator-test/v1", "round": request["round"], "attempt": request["attempt"],
            "baseline_sha256": request["baseline_sha256"], "candidate_sha256": request["candidate_sha256"],
            "environment": request["environment"], "evidence_kind": "device",
            "compile": {"passed": True, "detail": "Candidate executed in both official measurements"},
            "precision": {k: {"passed": True, "detail": "Official accuracy passed"} for k in rows},
            "performance": {}, "profiling": {}, "outcome": "timing_failed", "timing_diagnosis": diagnosis,
            "evidence": [*diagnosis["reports"], "timing-diagnosis.json"],
            "cannbench": {"operator": request["operator"], "results": {"candidate": {
                "report": diagnosis["reports"][-1], "cases": rows, "score": None}}},
            "sol": {"value": None, "detail": "Incomplete valid candidate timings"}}
