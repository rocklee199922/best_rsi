"""SOL-ExecBench equations (1), (2) and (4), https://arxiv.org/abs/2603.19173.

All three latencies must use the same unit. The caller supplies the measured
candidate time, fixed scoring baseline and independently derived SOL bound.
"""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
from statistics import mean
from tempfile import NamedTemporaryFile


def roofline_bound(profile):
    """SOL-ExecBench Eq. 1, with bytes, FLOPs, per-second rates and microsecond output."""
    if not isinstance(profile, dict):
        raise ValueError("Expected roofline input record")
    for key in ("workload_source", "compute_source", "memory_source"):
        if not isinstance(profile.get(key), str) or not profile[key].strip():
            raise ValueError(f"Missing roofline provenance: {key}")
    for key in ("flops", "fused_bytes", "peak_flops_per_s", "bandwidth_bytes_per_s"):
        v = profile.get(key)
        if type(v) not in (float, int) or not math.isfinite(v) or v < 0 or (key != "flops" and v == 0):
            raise ValueError(f"Invalid roofline input: {key}")
    compute = 1e6 * profile["flops"] / profile["peak_flops_per_s"]
    memory = 1e6 * profile["fused_bytes"] / profile["bandwidth_bytes_per_s"]
    return dict(compute_lower_bound_us=compute, memory_lower_bound_us=memory,
                t_sol_us=max(compute, memory), bound_kind="roofline",
                bound_source="; ".join(profile[k] for k in ("workload_source", "compute_source", "memory_source")))


def score_trials(trials):
    """Summarize three independent cold-cache trials after removing warmups."""
    from harness.timing import filtered_timing

    if not isinstance(trials, list) or len(trials) != 3 or any(
            not isinstance(t, list) or len(t) != 50 for t in trials):
        raise ValueError("Expected 3 trials with exactly 50 timed samples after warmup")
    summaries = [filtered_timing(trial) for trial in trials]
    return mean(t["mean_us"] for t in summaries), summaries


def scored_measurement(raw, anchor):
    """Calculate the score from timings, preserving evidence if calibration fails."""
    from harness.timing import METHOD
    derived = {"value", "memory_only_estimate", "t_k_us", "t_b_us", "detail",
               "candidate_stats", "torch_stats", "measured_t_b_us", "timing_method", "missing_inputs"}
    result = {k: v for k, v in raw.items() if k not in derived}
    result["value"] = None
    if raw.get("bound_kind") == "memory_only":
        result.pop("t_sol_us", None)
    try:
        if "roofline_inputs" in raw:
            raw = {**raw, **roofline_bound(raw["roofline_inputs"])}
            result.update({k: raw[k] for k in ("bound_kind", "bound_source", "compute_lower_bound_us",
                                               "memory_lower_bound_us", "t_sol_us")})
        if not str(raw.get("reference", "")).startswith("torch."):
            raise ValueError("Missing native PyTorch reference")
        if raw.get("cold_cache") is not True or not raw.get("bound_source"):
            raise ValueError("Missing cold-cache protocol or independent bound provenance")
        if raw.get("bound_kind") not in ("roofline", "memory_only"):
            raise ValueError("Identify the bound as roofline or memory_only")
        if not raw.get("sku") or not raw.get("protocol_id"):
            raise ValueError("Missing device or benchmark protocol identification")
        memory = raw["memory_lower_bound_us"]
        bounds = [memory]
        if raw["bound_kind"] == "roofline":
            bounds.append(raw["compute_lower_bound_us"])
        if any(type(v) not in (float, int) or not math.isfinite(v) or v < 0 for v in bounds) or memory <= 0:
            raise ValueError("Expected finite positive hardware bound components")
        if not math.isclose(raw["t_sol_us"], max(bounds), rel_tol=1e-9):
            raise ValueError("SOL must equal the maximum of its documented bound components")
        tk, result["candidate_stats"] = score_trials(raw["trials"]["candidate"])
        result.update(t_k_us=tk, timing_method=METHOD)
        if "torch" in raw["trials"]:
            result["measured_t_b_us"], result["torch_stats"] = score_trials(raw["trials"]["torch"])
            if result["measured_t_b_us"] <= raw["t_sol_us"]:
                raise ValueError("Measured PyTorch time is at or below the modeled bound; audit calibration")
        if anchor:
            if anchor.get("timing_method", METHOD) != METHOD:
                raise ValueError("Frozen scoring calibration changed: timing_method")
            for key in ("sku", "reference", "protocol_id", "t_sol_us", "bound_source", "bound_kind"):
                if anchor.get(key) != raw.get(key):
                    raise ValueError(f"Frozen scoring calibration changed: {key}")
            tb = anchor["t_b_us"]
        else:
            if "measured_t_b_us" not in result:
                raise ValueError("First calibration requires native PyTorch trials")
            tb = result["measured_t_b_us"]
        result["t_b_us"] = tb
        if raw["bound_kind"] == "memory_only":
            if tk < memory or tb <= memory:
                raise ValueError("Measured latency conflicts with the memory bound; audit calibration")
            result.update(missing_inputs=["compute_lower_bound_us"],
                          detail="未计算：缺少有依据的计算侧下界，仅取得访存项")
        else:
            result["value"] = sol_score(tk, tb, raw["t_sol_us"], correct=True)
    except (KeyError, TypeError, ValueError) as exc:
        result["detail"] = str(exc)
    return result


def freeze(path, record):
    """Publish a complete, immutable calibration even when two experiments finish together."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as f:
        tmp = Path(f.name)
        json.dump(record, f, ensure_ascii=False, indent=2, allow_nan=False)
    try:
        try:
            if os.name == "nt":
                os.rename(tmp, path)  # Windows rename refuses an existing destination.
            else:
                os.link(tmp, path)
        except FileExistsError:
            pass
        return json.loads(path.read_text(encoding="utf-8"))
    finally:
        tmp.unlink(missing_ok=True)


def benchmark_score(raw, outcome, request, registry, *, reference_digest=None, source=None, profile=None):
    """Score a passing device measurement against a project-wide calibration."""
    from harness.timing import METHOD
    failed = outcome in ("compile_failed", "precision_failed")
    if not failed and outcome not in ("baseline_ready", "improved", "regressed", "no_gain", "qualified"):
        return {"value": None, "detail": "Missing accepted correctness verdict"}
    if request.get("evidence_kind") == "fixture":
        return {"value": None, "detail": "Hardware calibration requires device measurements"}
    if not raw or (not failed and not raw.get("trials")):
        return {"value": None, "detail": (raw or {}).get("detail", "Missing SOL trials")}
    raw = dict(raw)
    try:
        profile = profile if profile is not None else raw.get("roofline_inputs")
        if profile is not None:
            for k in ("sku", "protocol_id", "reference"):
                if profile[k] != raw[k]:
                    raise ValueError(f"Roofline profile does not match measurement: {k}")
            if profile["operator"] != request["operator"] or profile["cases"] != request["cases"]:
                raise ValueError("Roofline profile does not match workload")
            raw["roofline_inputs"] = profile
        if failed:
            if profile is None:
                return {"value": None, "detail": f"{outcome}；缺少完整的 SOL 数据"}
            roofline_bound(profile)
            return {"value": sol_score(correct=False), "detail": outcome}
        if raw.get("bound_kind") == "roofline" and "roofline_inputs" not in raw:
            raise ValueError("Full SOL requires sourced FLOPs, fused bytes and matched hardware rates")
        if "roofline_inputs" in raw:
            raw.update(roofline_bound(raw["roofline_inputs"]))
        elif raw.get("bound_kind") == "memory_only":
            for k in ("fused_bytes", "bandwidth_bytes_per_s"):
                if type(raw.get(k)) not in (int, float) or not math.isfinite(raw[k]) or raw[k] <= 0:
                    raise ValueError("Memory estimate requires sourced fused bytes and HBM bandwidth")
            expected = 1e6 * raw["fused_bytes"] / raw["bandwidth_bytes_per_s"]
            if not math.isclose(expected, raw["memory_lower_bound_us"], rel_tol=1e-9):
                raise ValueError("Memory bound disagrees with fused bytes and HBM bandwidth")
        # Include protocol, frozen workload and native reference, never the candidate or run ID.
        spec = request.get("specification")
        contract = json.loads(Path(spec).read_text(encoding="utf-8-sig")) if spec else request.get("goal")
        if not contract:
            raise ValueError("Missing frozen workload identity")
        env = request["environment"]
        device_env = {k: env[k] for k in ("soc", "cann", "os", "device_id", "torch_version",
                                          "torch_npu_version", "clock_mhz") if k in env}
        # Older adapters record the board, tools and PyTorch version in probe stdout.
        if isinstance(env.get("probed"), str):
            device_env["probe_stdout"] = env["probed"].partition("[stderr]")[0].strip()
        scope = dict(operator=request["operator"], cases=request["cases"], contract=contract,
                     reference_digest=reference_digest, method=METHOD,
                     environment=device_env,
                     **{k: raw[k] for k in ("sku","reference","protocol_id")})
        key = hashlib.sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        directory = Path(registry) / key
        ref_path = directory / "torch.json"
        bound_keys = ("sku","reference","protocol_id","bound_kind","bound_source","t_sol_us")
        bound = {k: raw[k] for k in bound_keys}
        if bound["bound_kind"] not in ("roofline", "memory_only"):
            raise ValueError("Unknown SOL bound kind")
        bound_path = directory / (bound["bound_kind"] + ".json")
        ref = json.loads(ref_path.read_text(encoding="utf-8")) if ref_path.exists() else None
        # An adapter may omit reference trials when resuming a previously calibrated run.
        anchor = {**bound, "t_b_us": ref["t_b_us"], "timing_method": METHOD} if ref else None
        result = scored_measurement(raw, anchor)
        if result.get("value") is None and result.get("missing_inputs") != ["compute_lower_bound_us"]:
            return result
        if ref is None:
            ref = freeze(ref_path, dict(scope=scope, t_b_us=result["measured_t_b_us"], source=source,
                                        torch_stats=result["torch_stats"]))
        inputs = profile if profile is not None else {k: raw[k] for k in ("fused_bytes", "bandwidth_bytes_per_s")}
        calibration = freeze(bound_path, dict(**bound, source=source, inputs=inputs))
        if calibration["inputs"] != inputs:
            raise ValueError("Frozen bound inputs changed; review the benchmark calibration")
        result = scored_measurement(raw, {**calibration, "t_b_us": ref["t_b_us"], "timing_method": METHOD})
        result.update(calibration_id=key, calibration_path=str(ref_path), anchor_source=ref["source"])
        return result
    except (KeyError, TypeError, AttributeError, ValueError, OSError) as exc:
        return {"value": None, "detail": f"SOL calibration unavailable: {exc}"}


def score_report(raw, report, request, config, run, work):
    from harness.runtime import read_json
    registry = Path(__file__).resolve().parents[1] / ".rsi" / "sol-calibrations" / "v1"
    result = benchmark_score(raw.get("sol"), report["outcome"], request, registry,
                             reference_digest=read_json(run / "state.json").get("reference_sha256"),
                             source=str(work / "measure" / "stdout"), profile=config.get("sol_roofline"))
    if request["operator"] == "moe_swiglu_fp16" and result.get("calibration_path"):
        anchor = Path(result["calibration_path"])
        evidence = anchor.with_name("swiglu-ub-v1.json")
        if evidence.is_file():
            from domains.ascendc.calibration.swiglu_9382.analysis import summarize
            try:
                result["compute_probe"] = dict(**summarize(read_json(evidence), read_json(anchor)["scope"]),
                                               evidence=str(evidence))
            except (KeyError, TypeError, ValueError, OSError) as exc:
                result["compute_probe_detail"] = f"Throughput probe unavailable: {exc}"
    return result


def sol_score(t_k=None, t_b=None, t_sol=None, *, correct):
    """Return one problem's correctness-weighted score on the paper's 0–1 scale."""
    if type(correct) is not bool:
        raise ValueError("correct must be True or False")
    if not correct:
        return 0.0
    for name, value in (("t_k", t_k), ("t_b", t_b), ("t_sol", t_sol)):
        if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} must be a finite positive latency")
    if t_b <= t_sol or t_k < t_sol:
        raise ValueError("Review timings and SOL bound: expected t_b > t_sol and t_k >= t_sol")
    return 1.0 / (1.0 + (t_k - t_sol) / (t_b - t_sol))


def suite_score(problem_scores):
    """Arithmetic mean across problems, including zeros for failed validation."""
    scores = list(problem_scores)
    if not scores or any(type(s) not in (float, int) or not 0 <= s <= 1 for s in scores):
        raise ValueError("Expected a nonempty collection of problem scores in [0, 1]")
    return mean(scores)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--t-k", type=float, help="measured candidate latency")
    parser.add_argument("--t-b", type=float, help="fixed scoring baseline latency")
    parser.add_argument("--t-sol", type=float, help="theoretical latency bound")
    verdict = parser.add_mutually_exclusive_group(required=True)
    verdict.add_argument("--correct", dest="correct", action="store_true")
    verdict.add_argument("--incorrect", dest="correct", action="store_false")
    args = parser.parse_args()
    try:
        print(sol_score(args.t_k, args.t_b, args.t_sol, correct=args.correct))
    except ValueError as error:
        parser.error(str(error))
