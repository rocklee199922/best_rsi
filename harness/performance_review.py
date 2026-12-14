"""Evidence for deciding when to revisit an operator design, independent of promotion."""

from pathlib import Path
from statistics import fmean

from harness.evaluation import number
from harness.experience import evidence_file
from harness.runtime import nonempty_text, read_json


WINDOW = 3
NOISE = 0.015
REFERENCE_GAP = 10
TIMED = {"baseline_ready", "improved", "no_gain", "regressed", "qualified"}


def enabled(root, config):
    override = root / "performance-review.json"
    policy = read_json(override) if override.is_file() else config
    flag = policy.get("performance_review", False)
    if type(flag) is not bool:
        raise ValueError("performance_review must be a boolean")
    return flag


def timings(report):
    rows = report.get("performance", {})
    if report.get("outcome") not in TIMED or not rows or report.get("evidence_kind") != "device":
        return {}
    values = {case: row.get("candidate_mean_us") for case, row in rows.items()}
    return values if all(number(v) and v > 0 for v in values.values()) else {}


def device(report):
    bench = report.get("cannbench", {})
    env = report.get("environment", {})
    return bench.get("measurement_host", env.get("measurement_host")), bench.get("device_id", env.get("device_id"))


def series(root, history, current, values):
    """Distinct evaluated sources on this device and contract, in submission order."""
    samples = {}
    def add(item):
        if item is not current and (item.get("architecture_review") or {}).get("disposition") == "reopen":
            samples.clear()
            return
        digest = item.get("candidate_sha256")
        times = timings(item)
        if (digest and times.keys() == values.keys() and device(current) == device(item)
                and current.get("environment") == item.get("environment")):
            samples.setdefault(digest, (item.get("version"), times))

    if None not in device(current):
        for path in sorted((root / "rounds").glob("*/report.json")):
            if int(path.parent.name) < current["round"]:
                for item in read_json(path)["attempts"]:
                    add(item)
        for item in history:
            add(item)
    return list(samples.values())


def benchmark_reference(report):
    side = report.get("cannbench", {}).get("results", {}).get("candidate", {})
    rel = side.get("report")
    if not rel or rel not in report.get("evidence", []):
        return {}
    try:
        path = evidence_file(Path(report["artifact_dir"]), rel)
        raw = read_json(path)
        matches = [op for op in raw["operators"] if op["operator"] == report["cannbench"]["operator"]]
        if raw.get("result_stage") != "final" or len(matches) != 1:
            return {}
        rows = {str(row["case_id"]): row for row in matches[0]["cases"]}
        references = {}
        for case, entry in side["cases"].items():
            row = rows[str(entry["case_id"])]
            provenance = (row.get("baseline_source") or {}).get("baseline_perf_us") or {}
            ref = row.get("baseline_perf_us")
            if (row.get("status") == "success" and number(ref) and ref > 0
                    and provenance.get("fallback_used") is False and provenance.get("source")
                    and provenance.get("source_hardware") and provenance["source_hardware"] == provenance.get("requested_hardware")):
                references[case] = ref
        return references
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def diagnose(root, history):
    current = history[-1]
    values = timings(current)
    if not values:
        return None
    samples = series(root, history, current, values)
    reasons = []
    window = {}
    if len(samples) > WINDOW:
        # Match cases with equal weight so large shapes do not set the trend by themselves.
        initial = samples[0][1]
        ratios = [fmean(times[k] / initial[k] for k in values) for _, times in samples]
        prior, recent = min(ratios[:-WINDOW]), min(ratios[-WINDOW:])
        if recent >= prior * (1 - NOISE):
            reasons.append("plateau")
            window = {"versions": [v for v, _ in samples[-WINDOW:]], "prior_best": prior,
                      "recent_best": recent, "noise_fraction": NOISE}
    refs = benchmark_reference(current)
    hot = []
    for case in sorted(values, key=values.get, reverse=True)[:3]:
        row = {"case": case, "candidate_us": values[case]}
        if case in refs:
            row.update(reference_us=refs[case], ratio=values[case] / refs[case])
        hot.append(row)
    if any(row.get("ratio", 0) >= REFERENCE_GAP for row in hot):
        reasons.append("reference_gap")
    if not reasons:
        return None
    return {"triggers": reasons, "version": current.get("version"), "comparable_versions": len(samples),
            "window": window, "slowest_cases": hot,
            "reference_evidence": current.get("cannbench", {}).get("results", {}).get("candidate", {}).get("report")}


PROBE_FILE = "architecture-probe.json"
PROBE_GUIDE = (
    "按设计者的问题区分两种解释。在候选副本上补测，保留冻结源码。若以同场 A/B 支持重开，"
    "把原始设备输出与 architecture-probe.json 一起列入 evidence。JSON 包含 candidate_sha256、case、"
    "mechanism、control_us 和 variant_us（相同输入同设备的配对正数数组）、raw_file（另一个原始证据文件）。"
    "写明 measurement_host、device_id，确认 same_inputs 与 correctness_passed。若做分段 profiling，可改填同场 component_us 与 total_us 数组，"
    "component_us 是所指非重叠阶段耗时，total_us 是端到端耗时；原始 trace 列入 evidence。"
    "无法取得数据时返回 unavailable 和原因。")


def probe_results(report):
    evidence = {}
    for item in report.get("supplements", []):
        files = item.get("evidence", [])
        if item.get("status") != "completed" or PROBE_FILE not in files:
            continue
        folder = Path(report["artifact_dir"]).parent / item["directory"]
        try:
            data = read_json(evidence_file(folder, PROBE_FILE))
            profile = "component_us" in data
            control = data["total_us"] if profile else data["control_us"]
            variant = data["component_us"] if profile else data["variant_us"]
            if (data["candidate_sha256"] != report["candidate_sha256"] or data["case"] not in report["performance"]
                    or not nonempty_text(data.get("measurement_host")) or data.get("device_id") is None
                    or data.get("same_inputs") is not True
                    or not nonempty_text(data["mechanism"]) or data["correctness_passed"] is not True
                    or data["raw_file"] == PROBE_FILE or data["raw_file"] not in files
                    or not isinstance(control, list) or not isinstance(variant, list)
                    or len(control) < 2 or len(control) != len(variant)
                    or not all(number(v) and v > 0 for v in control + variant)):
                continue
            evidence_file(folder, data["raw_file"])
            ratio = fmean(variant) / fmean(control)
            result = {"case": data["case"], "mechanism": data["mechanism"], "raw_file": data["raw_file"],
                      "host": data["measurement_host"], "device_id": data["device_id"]}
            if profile:
                if any(v > c for c, v in zip(control, variant)):
                    continue
                result.update(measured_time_share_pct=100 * ratio, supports_reopen=ratio > NOISE)
            else:
                result.update(mean_gain_pct=100 * (1 - ratio),
                              supports_reopen=1 - ratio > NOISE and all(v < c for c, v in zip(control, variant)))
            evidence[item["directory"] + "/" + PROBE_FILE] = result
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return evidence


GUIDE = ("本轮触发性能诊断。区分平台期与距榜单参考较远；参考耗时只描述差距。"
         "需要证据时选择 available_tests 中的补测，在 reason 写出用例、机制、对照和什么结果会改变方向。"
         "最终另返回 architecture_review 对象，包含 disposition(tune/reopen/defer)、mechanism 和 next_action。"
         "reopen 必须用 evidence 引用 performance_diagnosis.probes 中 supports_reopen 为真的条目。"
         "证据不足、补测不可用时可选 defer；仍有可测的局部改动可选 tune。区分实测与机制假设，"
         "同时改变多个因素只报告整体收益；要归因则隔离变量或补测。禁止从参考耗时推定参考实现用了哪种架构。顶层 JSON 格式举例："
         '{"decision":"continue","reason":"实测结果及理由","architecture_review":{"disposition":"tune",'
         '"mechanism":"待验证的机制","next_action":"下个单变量试验"}}。')


def validate(answer, probes):
    if not isinstance(answer, dict) or answer.get("disposition") not in {"tune", "reopen", "defer"}:
        return "请返回 architecture_review.disposition：tune、reopen 或 defer。"
    if not all(nonempty_text(answer.get(k)) for k in ("mechanism", "next_action")):
        return "请给出机制判断和可执行的下一步。"
    if answer["disposition"] == "reopen" and not any(
            key == answer.get("evidence") and value["supports_reopen"] for key, value in probes.items()):
        return "重开需引用本候选有收益的同场补测；可先请求 tester_probe，或暂缓重开。"
