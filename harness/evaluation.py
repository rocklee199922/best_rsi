"""Validate independent measurements and produce the tester-to-designer contract."""

import math
from pathlib import Path
from runpy import run_path
from harness import batch_selection as batch
from harness.timing import filtered_timing
from statistics import fmean

from domains.ascendc.skills import ROOT
from harness.runtime import Blocked, nonempty_text, read_json

_roofline = run_path(str(ROOT / "vendor/cannbot/plugins-official/ops-perf-optimize/skills"
                         "/ops-profiling-report/scripts/report_common.py"))["roofline"]


def number(value):
    return type(value) in (float, int) and math.isfinite(value)


def require(condition, reason):
    if not condition:
        raise Blocked(f"Invalid measurement: {reason}")


def timing_stats(samples, side):
    values = samples[f"{side}_us"]
    groups = samples.get(f"{side}_trials_us")
    if groups is None:
        return filtered_timing(values)
    require(isinstance(groups, list) and groups and all(isinstance(group, list) and group for group in groups),
            f"{side} trial samples")
    require([value for group in groups for value in group] == values, f"{side} trial coverage")
    summaries = [filtered_timing(group) for group in groups]
    return {"mean_us": fmean(s["mean_us"] for s in summaries), "trials": summaries}


def required_invariants(spec):
    names = []
    for item in spec.get("math_semantics", {}).get("invariants", []):
        name = item.get("description") if isinstance(item, dict) else item
        require(nonempty_text(name) and name not in names, "unique invariant description")
        names.append(name)
    return names


def check_invariants(precision, names, evidence):
    for case, item in precision.items():
        checks = item.get("invariant_checks")
        require(isinstance(checks, dict) and set(checks) == set(names),
                f"{case}: missing or unexpected frozen invariant evidence")
        failed = []
        for name in names:
            check = checks[name]
            require(isinstance(check, dict) and check.get("evidence") in evidence,
                    f"{case}/{name}: expected measured evidence file")
            value = check.get("max_error")
            limit = check.get("tolerance")
            require(number(value) and value >= 0 and number(limit) and limit >= 0,
                    f"{case}/{name}: expected finite nonnegative maximum error and tolerance")
            if value > limit:
                failed.append(name)
        if failed:
            item["passed"] = False
            item["detail"] += "; failed frozen invariants: " + ", ".join(failed)


def benchmark_pairs(benchmark, required, cases, evidence, *, speedup_only=False, measured_cases=None):
    pairs = benchmark.get("pairs")
    if pairs is None and not required:
        return []
    require(isinstance(pairs, list) and pairs and (not required or len(pairs) == required),
            "CANNBench valid pair count")
    order = benchmark.get("order")
    require(order in (["baseline", "candidate"], ["candidate", "baseline"]), "CANNBench pair order")
    reports, sequences = set(), set()
    reference = benchmark["results"]["baseline"]
    for slot, pair in enumerate(pairs, 1):
        require(isinstance(pair, dict) and pair.get("slot") == slot
                and pair.get("order") == (order if slot % 2 else order[::-1]), "CANNBench alternating pair order")
        sequence = pair.get("sequence")
        require(type(sequence) is int and sequence > 0 and sequence not in sequences,
                "CANNBench unique pair sequence")
        sequences.add(sequence)
        sides = pair.get("results")
        require(isinstance(sides, dict) and set(sides) == {"baseline", "candidate"}, "CANNBench pair coverage")
        for side in sides.values():
            report = side.get("report")
            require(report in evidence and report not in reports and (speedup_only or number(side.get("score")))
                    and set(side.get("cases", {})) == set(cases), "CANNBench raw paired report and cases")
            reports.add(report)
            require(all(side.get(field) == reference.get(field) for field in ("device", "environment")),
                    "CANNBench shared pair device and environment")
            for case in (cases if measured_cases is None else measured_cases):
                row = side["cases"][case]
                elapsed = row.get("elapsed_us")
                require(row.get("passed") is True and number(elapsed) and elapsed > 0,
                        "CANNBench raw paired timing")
    discarded = benchmark.get("discarded_pairs", [])
    require(isinstance(discarded, list)
            and all(isinstance(pair, dict) and nonempty_text(pair.get("reason")) for pair in discarded),
            "CANNBench rejection reasons")
    return pairs


def summarize(raw, request, policy, work):
    bootstrap = request.get("bootstrap", False)
    for key in ("baseline_sha256", "candidate_sha256", "evidence_kind"):
        require(raw.get(key) == request[key], key)
    evidence = raw.get("evidence")
    require(isinstance(evidence, list) and evidence, "raw evidence files required")
    for name in evidence:
        require(nonempty_text(name) and not Path(name).is_absolute(), "relative evidence path")
        path = (work / name).resolve()
        require(path.is_relative_to(work) and path.is_file() and path.stat().st_size, name)
    compile_result = raw.get("compile")
    require(isinstance(compile_result, dict) and type(compile_result.get("passed")) is bool
            and nonempty_text(compile_result.get("detail")), "candidate build result")
    result = {"schema": "operator-test/v1", "round": request["round"], "attempt": request["attempt"],
              "baseline_sha256": request["baseline_sha256"], "candidate_sha256": request["candidate_sha256"],
              "environment": request["environment"], "evidence_kind": request["evidence_kind"],
              "compile": compile_result, "precision": {}, "performance": {},
              "profiling": {}, "evidence": evidence, "outcome": "compile_failed"}
    benchmark = raw.get("cannbench")
    if request.get("cannbench_pair_count"):
        require(benchmark is not None, "CANNBench paired result required")
    if benchmark is not None:
        require(isinstance(benchmark, dict) and isinstance(benchmark.get("results"), dict),
                "CANNBench result")
        result["cannbench"] = benchmark
    if not compile_result["passed"]:
        return result
    precision = raw.get("precision")
    cases = request["cases"]
    require(isinstance(precision, dict) and set(precision) == set(cases), "precision case coverage")
    for item in precision.values():
        require(isinstance(item, dict) and type(item.get("passed")) is bool
                and nonempty_text(item.get("detail")), "precision verdict and error detail")
    precision = {case: dict(item) for case, item in precision.items()}
    potential_enabled = batch.has_potential(request)
    initially_passed = {k:v for k,v in precision.items() if v["passed"]}
    if potential_enabled and len(initially_passed) != len(cases) and raw.get("potential_unavailable"):
        result.update(outcome="precision_failed", precision=precision, potential_unavailable=raw["potential_unavailable"])
        return result
    if (len(initially_passed) == len(cases) or potential_enabled and batch.enough_cases(len(initially_passed), len(cases))) and request.get("specification") and request.get("selection_policy") != batch.CANNBENCH_POLICY:
        names = required_invariants(read_json(Path(request["specification"])))
        if names:
            check_invariants(initially_passed, names, evidence)
    result["precision"] = precision
    passed = [k for k in cases if precision[k]["passed"]]
    partial = len(passed) != len(cases)
    if partial:
        result["outcome"] = "precision_failed"
        if not potential_enabled or not batch.enough_cases(len(passed), len(cases)):
            return result
        if raw.get("potential_unavailable"):
            result["potential_unavailable"] = raw["potential_unavailable"]
            return result
        if benchmark:
            candidate = benchmark["results"].get("candidate", {})
            times = candidate.get("cases", {})
            if (not all(number(times.get(k, {}).get("elapsed_us")) and times[k]["elapsed_us"] > 0 for k in passed)
                    or not bootstrap and len(benchmark.get("pairs", [])) != request.get("cannbench_pair_count")):
                result["potential_unavailable"] = "Incomplete measured timings for the passing subset"
                return result
        elif not all(k in raw.get("timings", {}) for k in passed):
            result["potential_unavailable"] = "Missing timings for the passing subset"
            return result
    if benchmark is not None:
        sides = benchmark["results"]
        expected = {"candidate"} if bootstrap else {"candidate", "baseline"}
        require(set(sides) == expected, "CANNBench candidate and baseline coverage")
        speedup_only=batch.active(request)
        for side in sides.values():
            require(side.get("report") in evidence and (speedup_only or number(side.get("score")))
                    and set(side.get("cases", {})) == set(cases), "CANNBench score and cases")
        pairs = [] if bootstrap else benchmark_pairs(benchmark, request.get("cannbench_pair_count"), cases, evidence, speedup_only=speedup_only, measured_cases=passed)
        for case in passed:
            performance = {"timing_source": "CANNBench elapsed_us"}
            for name, side in sides.items():
                row = side["cases"][case]
                elapsed = row.get("elapsed_us")
                require(row.get("passed") is True and number(elapsed) and elapsed > 0,
                        f"{case}/{name}: CANNBench kernel timing")
                if pairs:
                    values = [pair["results"][name]["cases"][case]["elapsed_us"] for pair in pairs]
                    elapsed = fmean(values)
                    require(math.isclose(row["elapsed_us"], elapsed, rel_tol=1e-12),
                            f"{case}/{name}: CANNBench pair mean")
                    performance[f"{name}_us"] = values
                    performance["pair_count"] = len(values)
                performance[f"{name}_mean_us"] = elapsed
            result["performance"][case] = performance
        return result if partial else compare(result, request, policy)
    for field in (("timings",) if partial else ("timings", "profiling")):
        require(isinstance(raw.get(field), dict) and (set(passed) <= set(raw[field]) if partial else set(raw[field]) == set(cases)), field)
    for case in passed:
        samples = raw["timings"][case]
        require(isinstance(samples, dict), "paired timing object")
        for name in (("candidate_us",) if bootstrap else ("baseline_us", "candidate_us")):
            seq = samples.get(name)
            require(isinstance(seq, list) and len(seq) >= policy["min_samples"]
                    and all(number(x) and x > 0 for x in seq), f"{case}/{name}")
        candidate_stats = timing_stats(samples, "candidate")
        candidate = candidate_stats["mean_us"]
        performance = {**samples, "candidate_mean_us": candidate, "candidate_stats": candidate_stats}
        if not bootstrap:
            require(len(samples["baseline_us"]) == len(samples["candidate_us"]), "paired sample counts")
            baseline_stats = timing_stats(samples, "baseline")
            baseline = baseline_stats["mean_us"]
            performance.update(baseline_mean_us=baseline, baseline_stats=baseline_stats)
        result["performance"][case] = performance
        if partial:
            continue
        profile = raw["profiling"][case]
        require(isinstance(profile, dict) and isinstance(profile.get("counters"), dict)
                and profile["counters"] and all(number(x) for x in profile["counters"].values()),
                f"{case}/profiling counters")
        inputs = profile.get("roofline_inputs", {})
        require(isinstance(inputs, dict) and set(inputs) <= {"hbm_bytes", "flops", "peak_bw", "peak_flops"},
                "roofline input keys")
        if inputs:
            require(nonempty_text(profile.get("input_source")), "roofline input provenance")
        result["profiling"][case] = {**profile, "roofline": _roofline(candidate, **inputs)}
    return result if partial else compare(result, request, policy)


def compare(result, request, policy):
    if batch.active(request):
        result["outcome"]="qualified"
        return result
    if request.get("bootstrap", False):
        result["outcome"] = "baseline_ready"
        return result
    differences = []
    for performance in result["performance"].values():
        baseline, candidate = performance["baseline_mean_us"], performance["candidate_mean_us"]
        change = 100 * (baseline - candidate) / baseline
        performance["reduction_pct"] = change
        differences.append(change)
    mean_gain = fmean(differences)
    result["mean_reduction_pct"] = mean_gain
    if "cannbench" in result:
        benchmark = result["cannbench"]
        sides = benchmark["results"]
        for name in ("candidate", "baseline"):
            score = sides.get(name, {}).get("score")
            require(number(score), f"{name}: CANNBench comparison score")
            if benchmark.get("pairs"):
                measured = fmean(pair["results"][name]["score"] for pair in benchmark["pairs"])
                require(score == measured, f"{name}: CANNBench paired mean score")
        score_delta = sides["candidate"]["score"] - sides["baseline"]["score"]
        result["cannbench_score_delta"] = score_delta
        performance_improved = mean_gain > 0 and score_delta > 0
    else:
        performance_improved = mean_gain > policy["min_gain_pct"]
    if mean_gain < 0:
        result["outcome"] = "regressed"
    elif performance_improved and request["candidate_sha256"] != request["baseline_sha256"]:
        result["outcome"] = "improved"
    else:
        result["outcome"] = "no_gain"
    if request["candidate_sha256"] == request["baseline_sha256"]:
        result["comparison_detail"] = "候选与基线的提交源码一致；本次耗时差属于同一源码的重复测量。"
    return result


def write_round_markdown(folder, report):
    lines = [f"# 第 {report['round']} 轮算子报告", "", f"**结果**　`{report['outcome']}`", "",
             f"**结构**　{report['design']['structure']}", "",
             f"**假设**　{report['design']['hypothesis']}", "",
             f"**预期信号**　{report['design']['expected_signal']}", "",
             f"**证据类型**　`{report['attempts'][0]['evidence_kind']}`", ""]
    for attempt in report["attempts"]:
        sub = attempt["artifact_subdir"]
        title = attempt.get("version") or f"第 {attempt['attempt']} 次实现"
        lines.extend([f"## {title}", "",
                      f"{attempt['implementation']}。编译记录见 {attempt['compile']['detail']}。", "",
                      f"测试结论 `{attempt['outcome']}`，交给 `{attempt['route']}`。", ""])
        if ranking := attempt.get("weighted_rank"):
            item = ranking["candidate"]
            mix = (f"延迟分 {item['latency_score']:.3f} × 70% + CANNBench 分 {item['bench_score']:.3f} × 30%"
                   if item["bench_score"] is not None else f"延迟分 {item['latency_score']:.3f} × 100%")
            pool = "、".join(row["version"] for row in ranking["pool"])
            lines.extend([f"综合分 **{item['score']:.3f}**（{mix}）。前三按得分排序为 {pool}。", ""])
        if attempt.get("comparison_detail"):
            lines.extend([attempt["comparison_detail"], ""])
        if diag := attempt.get("performance_diagnosis"):
            lines.extend(["性能诊断触发条件：" + "、".join(diag["triggers"]), ""])
            review = attempt.get("architecture_review")
            if reason := attempt.get("architecture_review_unresolved"):
                lines.extend(["架构重审未形成可核验结论：" + reason, ""])
            if review:
                lines.extend([f"设计者选择 {review['disposition']}。{review['mechanism']}。下一步：{review['next_action']}", ""])
                if isinstance(review.get("evidence"), str) and review["evidence"] in diag["probes"]:
                    lines.extend([f"[架构补测证据](<{review['evidence']}>)", ""])
        if "mean_reduction_pct" in attempt:
            lines.extend([f"各用例等权平均耗时降幅 {attempt['mean_reduction_pct']:.3f}%。", ""])
        if "cannbench_score_delta" in attempt:
            lines.extend([f"同场 CANNBench 总分变化 {attempt['cannbench_score_delta']:+.6g} 分。", ""])
        benchmark = attempt.get("cannbench")
        if benchmark:
            sides = benchmark["results"]
            def display_score(value):
                return f"{value:.4g}" if number(value) else "—"

            candidate, baseline = sides.get("candidate", {}), sides.get("baseline", {})
            if diagnosis := attempt.get("timing_diagnosis"):
                lines.extend([f"官方精度通过 {diagnosis['precision_passed']}/{len(report['cases'])}，"
                              f"有效计时 {diagnosis['valid_timings']}/{len(report['cases'])}。"
                              f"候选计时窗口拷贝超限用例 {', '.join(diagnosis['failed_timing_cases'])}。", ""])
                lines.extend(f"- [独立测量 {i}](<{sub}/{path}>)"
                             for i, path in enumerate(diagnosis["reports"], 1))
                lines.append("")
            pairs = benchmark.get("pairs", [])
            score_label = "CANNBench 算子分均值" if pairs and attempt.get("performance") else "CANNBench 算子分"
            lines.extend([f"**{score_label}**　候选 {display_score(candidate.get('score'))}，"
                          f"当前自研基线 {display_score(baseline.get('score'))}。", ""])
            if candidate.get("cases"):
                timing_label = "平均核耗时" if pairs and attempt.get("performance") else "核耗时"
                lines.extend([f"| 官方用例 | 候选状态 | 候选{timing_label} µs | 自研基线{timing_label} µs | 候选性能分 |",
                              "| --- | --- | ---: | ---: | ---: |"])
                for case, item in candidate["cases"].items():
                    reference = baseline.get("cases", {}).get(case, {})
                    # A failed candidate can be reported without a paired baseline
                    # entry, so every field here must tolerate a missing reference.
                    lines.append(f"| {case} | {item.get('status', '—')} | {display_score(item.get('elapsed_us'))} | "
                                 f"{display_score(reference.get('elapsed_us'))} | "
                                 f"{display_score(item.get('perf_score'))} |")
                lines.append("")
            if pairs:
                lines.extend(["**同卡配对测量**", ""])
                for pair in pairs:
                    order = " → ".join(pair["order"])
                    sources = " · ".join(f"[{name}](<{sub}/{pair['results'][name]['report']}>)"
                                         for name in pair["order"])
                    lines.append(f"- 第 {pair['slot']} 组（执行序号 {pair['sequence']}）{order}，{sources}")
                lines.append("")
                if attempt["performance"]:
                    lines.extend(["| 用例 | 候选各组 µs | 基线各组 µs | 平均耗时降幅 |",
                                  "| --- | --- | --- | ---: |"])
                    for case, item in attempt["performance"].items():
                        candidate_us = " / ".join(display_score(v) for v in item["candidate_us"])
                        baseline_us = " / ".join(display_score(v) for v in item["baseline_us"])
                        lines.append(f"| {case} | {candidate_us} | {baseline_us} | {item['reduction_pct']:.2f}% |")
                    lines.append("")
            for rejected in benchmark.get("discarded_pairs", []):
                lines.extend([f"- 第 {rejected['slot']} 组（执行序号 {rejected['sequence']}）已剔除。"
                              f"{rejected['reason']}", ""])
        if "sol" in attempt:
            score = attempt["sol"]
            partial = score.get("bound_kind") == "memory_only"
            display = (f"{score['value']:.6f}" if score["value"] is not None and not partial
                       else score.get("detail", "未评分"))
            lines.extend([f"**SOL 评分**　{display}", ""])
            probe = score.get("compute_probe")
            if probe:
                lines.extend([f"片上 SwiGLU 计算链实测吞吐　"
                              f"{probe['rates']['swiglu']['elements_per_second']/1e9:.2f} G元素/s，"
                              f"按本轮输出规模折算 {probe['compute_chain_us']:.3f} µs。", ""])
            bound_key = "memory_lower_bound_us" if partial else "t_sol_us"
            if all(score.get(k) is not None for k in ("t_k_us", "t_b_us", bound_key, "bound_kind")):
                bound = "融合访存项" if partial else "理论下界"
                text = (f"候选 {score['t_k_us']:.3f} µs，固定 PyTorch 锚点 {score['t_b_us']:.3f} µs，"
                        f"{bound} {score[bound_key]:.3f} µs。")
                if score.get("measured_t_b_us") is not None:
                    text += f"本次 PyTorch 实测 {score['measured_t_b_us']:.3f} µs。"
                lines.extend([text, ""])
        if attempt["precision"] and not benchmark:
            current = any("candidate_mean_us" in t for t in attempt["performance"].values())
            statistic, label = ("mean", "去异常均值") if current else ("median", "历史中位数")
            lines.extend([f"| 用例 | 精度 | 基线{label} µs | 候选{label} µs | 时延降幅 | Roofline |",
                          "| --- | --- | ---: | ---: | ---: | --- |"])
            for case, precision in attempt["precision"].items():
                timing = attempt["performance"].get(case, {})
                roof = attempt["profiling"].get(case, {}).get("roofline", {})
                change = timing.get("reduction_pct")
                pct = f"{change:.2f}%" if change is not None else "—"
                lines.append(f"| {case} | {precision['passed']} | {timing.get(f'baseline_{statistic}_us','—')} | "
                             f"{timing.get(f'candidate_{statistic}_us','—')} | {pct} | {roof.get('cost_bound','—')} |")
            lines.append("")
        lines.extend([attempt["observation"], "", attempt["limitations"], "",
                      f"[完整测量与计数器]({sub}/report.json)", ""])
        for name in attempt["evidence"]:
            lines.append(f"- [{name}](<{sub}/{name}>)")
        for item in attempt.get("supplements", []):
            lines.extend(["",f"**补测 {item['name']}**　{item['status']}",item.get("question",""),item["detail"],
                          item["observation"],item["limitations"],
                          f"[补测原始结果]({item['directory']}/measure/stdout)"])
        lines.append("")
    (folder / "report.md").write_text("\n".join(lines), encoding="utf-8")
