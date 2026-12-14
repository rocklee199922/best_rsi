"""Publish read-only RSI score snapshots for version-scores.html (python -m cannbench.live_scores)."""

import argparse
from contextlib import ExitStack
from functools import lru_cache
import hashlib
import json
import math
import re
import sys
import time
from pathlib import Path
from statistics import fmean

from harness.runtime import run_lock


HERE = Path(__file__).resolve().parent
RUNS = HERE / "runs"
DEST = RUNS / "version-scores"
POLL_SECONDS = 5
# The first upload batch predates job receipts in this repository.
SUBMISSION_BATCH = Path("campaign-legacy/submissions/default/manifest.json")
REFERENCE_ROOT = RUNS / "official-reference-910c"
PUBLISHED_910C = HERE / ".upstream/tasks/metadata/910c.json"


def script_call(name, *args):
    values = (json.dumps(v, ensure_ascii=True, allow_nan=False, separators=(",", ":")) for v in args)
    return f"window.{name}({','.join(values)});\n"


@lru_cache(maxsize=128)
def public_cases_digest(path, mtime_ns, size):
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def publish(path, content):
    temp = path.with_suffix(".tmp")
    temp.write_text(content, encoding="utf-8")
    for attempt in range(5):
        try:
            temp.replace(path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(.1)


class ScoreReader:
    def __init__(self):
        self.cache = {}

    def read(self, path, project):
        stat = path.stat()
        key = (stat.st_mtime_ns, stat.st_size)
        cached = self.cache.get(path)
        if cached is None or key != cached[0]:
            value = project(json.loads(path.read_bytes()))
            self.cache[path] = (key, value)
        return self.cache[path][1]

    def operator(self, task):
        experiment = RUNS / task["run"]
        run = experiment / "run"
        cfg = self.read(experiment / "template/cannbench.json", lambda value: value)
        name, cases = cfg["operator"], set(map(str, cfg["cases"]))
        points = {}
        promoted = set()
        tree = run / "evolution.json"
        tree_url = tree.relative_to(HERE).as_posix()
        if tree.is_file():
            nodes = self.read(tree, lambda j: [(v["id"], v["round"], v.get("outcome"), v.get("report"), v.get("promoted"))
                                               for v in j["nodes"]])
            for version, number, outcome, report, became_baseline in nodes:
                match = re.search(r"_v(\d+)$", version)
                if not match:  # Imported ancestors may not have a generated version number.
                    continue
                if became_baseline:
                    promoted.add(version)
                points[version] = dict(version=version, round=number, attempt=int(match[1]), score=None,
                                       passed=None, total=len(cases), correct=False, outcome=outcome,
                                       evidence=tree_url)
                if report and (run / report).is_file():
                    path = run / report
                    item = self.read(path, lambda j: measured(j, cases))
                    if item and item["version"] == version:
                        points[version] = dict(item, evidence=path.relative_to(HERE).as_posix())

        state = run / "state.json"
        if state.is_file():
            history = self.read(state, lambda j: [measured(a, cases) for a in j.get("history", [])])
            for item in filter(None, history):
                prior = points.get(item["version"])
                if prior and prior["evidence"] != tree_url and all(prior.get(k) == v for k, v in item.items()):
                    continue
                points[item["version"]] = dict(item, evidence=state.relative_to(HERE).as_posix())

        # A round can archive multiple versions. Its verdict alone only describes the final attempt.
        for path in run.glob("rounds/[0-9][0-9][0-9]/report.json"):
            attempts = self.read(path, lambda j: [measured(a, cases) for a in j["attempts"]])
            for item in filter(None, attempts):
                points[item["version"]] = dict(item, evidence=path.relative_to(HERE).as_posix())
        versions = sorted(points.values(), key=lambda v: (v["round"], v["attempt"]))
        for version in versions:
            version["promoted"] = version["version"] in promoted
        reference = self.reference(cfg, cases, experiment / "template/official/cases.yaml")
        return dict(id=task["run"], name=name, versions=versions, reference=reference)

    def reference(self, cfg, cases, case_file):
        result = {"total": len(cases)}
        task = cfg["task_dir"].removeprefix("tasks/")
        level, slug = task.split("/")
        if cfg.get("build_soc") != "ascend910_93":
            return result
        if PUBLISHED_910C.is_file():
            published = self.read(PUBLISHED_910C, lambda value: value)
            records = published.get(level, {}).get(slug, {})
            metadata = published.get("_metadata", {})
            flagged = set(metadata.get("imputed_baseline_cases", [])) | set(metadata.get("task_revision_cases", []))
            values = {case: records[case]["baseline_perf_us"] for case in cases
                      if finite(records.get(case, {}).get("baseline_perf_us"))
                      and records[case]["baseline_perf_us"] > 0}
            result.update(publishedCases=len(values),
                          estimateCases=sum(f"{task}/{case}" in flagged
                                            or records[case].get("baseline_status") == "model_estimate" for case in values),
                          publishedUs=fmean(values.values()) if len(values) == len(cases) and values else None,
                          publishedEvidence=PUBLISHED_910C.relative_to(HERE).as_posix())
        registry = REFERENCE_ROOT / "registry.json"
        if registry.is_file():
            index = self.read(registry, lambda value: value)
            if index["runner_revision"] == cfg.get("runner_revision"):
                result["registered"] = task in index["registered"]
                result["native"] = task in index.get("native", [])
        folder = REFERENCE_ROOT / "measurements" / level / slug
        checkpoint = folder / "result.json"
        if not checkpoint.is_file():
            return result
        entry = self.read(checkpoint, lambda value: value)
        stat = case_file.stat()
        if (entry.get("revision") != cfg.get("runner_revision") or entry.get("operator") != cfg["operator"]
                or entry.get("task") != cfg["task_dir"] or
                entry.get("contract_digest") != public_cases_digest(case_file, stat.st_mtime_ns, stat.st_size)):
            return result
        result["status"] = entry["status"]
        result["log"] = (folder / entry["log"]).relative_to(HERE).as_posix()
        if entry["status"] == "incomplete":
            probes = []
            for receipt in sorted((REFERENCE_ROOT / "probe" / level / slug).glob("**/result.json")):
                check = self.read(receipt, lambda value: value)
                if (check.get("contract_digest") != entry["contract_digest"] or check.get("revision") != entry["revision"]
                        or check.get("operator") != cfg["operator"] or not check.get("report")):
                    continue
                path = receipt.parent / check["report"]
                rows = self.read(path, lambda value: value["operators"][0]["cases"])
                if len(rows) != 1:
                    continue
                case = rows[0]["case_id"].rsplit("_", 1)[-1]
                if case in cases:
                    probes.append({"case": case, "missingKernel": "cannot be found" in str(rows[0].get("error_msg"))
                                   and "JSON configuration file of operator" in str(rows[0].get("error_msg")),
                                   "url": path.relative_to(HERE).as_posix()})
            if probes:
                result["probes"] = probes
        if entry.get("report"):
            report = folder / entry["report"]
            def summarize(raw):
                if (len(raw["operators"]) != 1 or raw["operators"][0]["operator"] != cfg["operator"]
                        or raw["total_cases"] != len(cases)):
                    return {}
                rows = {r["case_id"].rsplit("_", 1)[-1]: dict(r, passed=r["status"] == "success")
                        for r in raw["operators"][0]["cases"]}
                if set(rows) != cases:
                    return {}
                if raw["passed_cases"] == 0 and all(
                        "CANNBench reference does not implement this input" in str(r.get("error_msg"))
                        for r in rows.values()):
                    return dict(status="unsupported_inputs", evidence=report.relative_to(HERE).as_posix())
                if raw["passed_cases"] == 0 and all(
                        "SoC version ascend910_93 verification failed" in str(r.get("error_msg"))
                        for r in rows.values()):
                    return dict(status="unsupported_soc", evidence=report.relative_to(HERE).as_posix())
                if raw["passed_cases"] == 0 and any(
                        s in str(r.get("error_msg")) for r in rows.values()
                        for s in ("libopapi.so not found", "GEInitializeV2 initialize failed",
                                  "SetPrecisionMode:", "ModuleNotFoundError:")):
                    return dict(status="runtime_error", evidence=report.relative_to(HERE).as_posix())
                timing = case_latency(rows, cases)
                return dict(localUs=timing["us"], localCases=timing["count"], passed=raw["passed_cases"],
                            localScore=(raw.get("overall_score") if raw["summary"].get("score_valid")
                                        and finite(raw.get("overall_score")) else None),
                            evidence=report.relative_to(HERE).as_posix())
            result.update(self.read(report, summarize))
        return result

    def snapshot(self):
        operators = {}
        campaign_runs = {}
        for manifest in sorted(RUNS.glob("campaign-*/manifest.json")):
            tasks = self.read(manifest, lambda j: j["tasks"])
            campaign_runs[manifest.parent] = {task["run"] for task in tasks}
            for task in tasks:
                if task["run"] not in operators:
                    operators[task["run"]] = self.operator(task)
        by_version = {}
        for op in operators.values():
            for point in op["versions"]:
                by_version.setdefault((op["name"], point["version"]), {})[op["id"]] = point
        for campaign, runs in campaign_runs.items():
            for path in sorted(campaign.glob("submissions/*/manifest.json")):
                legacy = path == RUNS / SUBMISSION_BATCH
                receipts = self.read(path, legacy_submissions if legacy else standard_submissions)
                for name, version, run, date, job in receipts:
                    matches = by_version.get((name, version), {})
                    allowed = {run} if run else runs if legacy else matches.keys()
                    candidates = [p for r, p in matches.items() if r in allowed]
                    if len(candidates) == 1:
                        candidates[0]["submittedOn"] = date
                        if job:
                            candidates[0]["submissionJob"] = job
        website = DEST / "website-results.json"
        if website.is_file():
            receipts = self.read(website, lambda value: value["receipts"])
            for record in receipts:
                matches = by_version.get((record.get("operator"), record.get("version")), {})
                if record.get("run"):
                    matches = {k: v for k, v in matches.items() if k == record["run"]}
                elif len(matches) > 1:
                    # Older receipts belong to the archived submission, even when a fresh run reuses its version label.
                    matches = {k: v for k, v in matches.items() if v.get("submittedOn")}
                if len(matches) == 1:
                    point = next(iter(matches.values()))
                    point.setdefault("website", []).append({k: record[k] for k in
                        ("job", "set", "status", "score", "benchmark", "passed", "total", "finished")})
        return sorted(operators.values(), key=lambda op: (op["name"].casefold(), op["id"]))


def legacy_submissions(manifest):
    return [(r["operator"], r["version"], None, None, None) for r in manifest["candidates"]]


def standard_submissions(manifest):
    sources = {(r["operator"], r["version"]): r["run"]
               for r in manifest.get("plan", []) + manifest.get("current_ranking", []) if r.get("run")}
    records = []
    for r in manifest.get("submissions", []):
        job = r.get("job", {})
        if job.get("case_set", "standard") != "standard" or not re.fullmatch(r"job_[\w-]+", job.get("id") or ""):
            continue
        if not r.get("submitted_at"):
            continue
        key = (r["operator"], r["version"])
        records.append((*key, r.get("run") or sources.get(key), r["submitted_at"][:10], job["id"]))
    return records


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def case_latency(rows, cases):
    values = [r["elapsed_us"] for key, r in rows.items() if key in cases and r.get("passed") is True
              and finite(r.get("elapsed_us")) and r["elapsed_us"] > 0]
    return {"count": len(values), "us": fmean(values) if values else None}


def measured(attempt, cases):
    version = attempt.get("version")
    if not version:
        return None
    benchmark = attempt.get("cannbench", {})
    sides = benchmark.get("results", {})
    result = sides.get("candidate", {})
    score = result.get("score")
    if attempt.get("evidence_kind") != "device" or not finite(score):
        score = None
    precision = attempt.get("precision", {})
    passed = sum(precision.get(k, {}).get("passed") is True for k in cases)
    rows = result.get("cases", {})
    correct = (attempt.get("outcome") != "timing_failed" and attempt.get("evidence_kind") == "device"
               and attempt.get("compile", {}).get("passed") is True
               and set(precision) == cases == set(rows) and passed == len(cases)
               and all(v.get("passed") is True for v in rows.values()))
    # Build repairs can create several candidate versions before the first test attempt.
    suffix = re.search(r"_v(\d+)$", version)
    version_number = int(suffix[1]) if suffix else attempt["attempt"]
    point = dict(version=version, round=attempt["round"], attempt=version_number, score=score,
                 passed=passed if precision else None, total=len(cases), correct=correct,
                 outcome=attempt.get("outcome"))
    baseline = sides.get("baseline", {})
    if attempt.get("evidence_kind") == "device":
        point["latency"] = case_latency(rows, cases)
        if baseline:
            point["baselineLatency"] = case_latency(baseline.get("cases", {}), cases)
    if (correct and score is not None and finite(baseline.get("score"))
            and set(baseline.get("cases", {})) == cases
            and all(row.get("passed") is True for row in baseline["cases"].values())):
        gain = attempt.get("mean_reduction_pct")
        times = attempt.get("performance", {})
        if not finite(gain) and cases and set(times) == cases:
            reductions = [row.get("reduction_pct") for row in times.values()]
            if all(map(finite, reductions)):
                gain = fmean(reductions)
        point["comparison"] = dict(baseline=attempt.get("baseline_version"),
                                   baselineScore=baseline["score"], scoreDelta=score - baseline["score"],
                                   gainPct=gain if finite(gain) else None, pairs=len(benchmark.get("pairs", [])),
                                   dualRule=finite(attempt.get("cannbench_score_delta")))
    return point


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--once", action="store_true", help="publish one snapshot and exit")
    once = cli.parse_args().once
    DEST.mkdir(exist_ok=True, parents=True)
    reader = ScoreReader()
    previous, revision = None, ""
    with ExitStack() as stack:
        try:
            stack.enter_context(run_lock(DEST))
        except ValueError:
            if once:
                raise
            return  # Opening the dashboard again reuses this directory's existing publisher.
        while True:
            try:
                snapshot = reader.snapshot()
                if snapshot != previous:
                    next_revision = str(time.time_ns())
                    publish(DEST / "snapshot.js", script_call("receiveVersionScores", next_revision, snapshot))
                    revision = next_revision
                    previous = snapshot
                publish(DEST / "pulse.js", script_call("receiveScorePulse", time.time_ns() // 1_000_000, revision, True))
            except (OSError, ValueError, KeyError) as error:
                if once:
                    raise
                print(f"Score refresh: {error}", file=sys.stderr, flush=True)
                if revision:
                    try:
                        publish(DEST / "pulse.js", script_call("receiveScorePulse", time.time_ns() // 1_000_000, revision, False))
                    except OSError:
                        pass  # A stale pulse already tells open pages that refresh has stopped.
            if once:
                break
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
