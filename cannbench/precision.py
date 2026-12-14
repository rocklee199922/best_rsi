"""Provide the frozen benchmark contract and evidence to RSI roles."""

import ast
from functools import lru_cache
from pathlib import Path
import re
import subprocess

from harness.model_policy import precision_cases
from cannbench.diagnostics import latest, classify
from harness.runtime import file_digest, nonempty_text, read_json


UPSTREAM = Path(__file__).resolve().parent / ".upstream"
THRESHOLDS = "src/kernel_eval/utils/thresholds.py"
COMPARE = "src/kernel_eval/utils/compare.py"


@lru_cache(maxsize=16)
def runner_rules(revision):
    rules = {"revision": revision, "sources": [THRESHOLDS, COMPARE, "src/kernel_eval/eval/accuracy_eval.py",
                                               "src/kernel_eval/eval/evaluator.py"]}
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        return rules
    def read_source(path):
        return subprocess.run(["git", "-C", str(UPSTREAM), "show", f"{revision}:{path}"],
                              check=True, capture_output=True, timeout=5).stdout.decode("utf-8")
    try:
        source = ast.parse(read_source(THRESHOLDS))
        for node in source.body:
            if (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
                    and node.target.id == "PRECISION_THRESHOLDS" and isinstance(node.value, ast.Dict)):
                rules["default_threshold_expressions"] = {
                    k.value: ast.unparse(v) for k, v in zip(node.value.keys, node.value.values)
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)}
                break
        compare = read_source(COMPARE)
        if "if overall_mere < threshold and overall_mare < mare_threshold:" in compare and "mare_threshold = 10 * threshold" in compare:
            rules["float_relative_error_first_check"] = "MERE < threshold 且 MARE < 10 × threshold。超出后按评测器的小值域、相消等规则判定。"
    except (OSError, subprocess.SubprocessError, UnicodeError, SyntaxError):
        pass  # An unavailable revision has no inferred numerical defaults.
    return rules


def document_precision(text):
    sections = re.split(r"(?m)(?=^##[ \t]+)", text)
    return "\n\n".join(section.strip() for section in sections
                       if re.search(r"精度|数值特性|accuracy|precision", section.partition("\n")[0], re.I)
                       and section.startswith("## "))


def previous_failures(request, run):
    report = latest(request)
    if report.get("outcome") != "precision_failed":
        return None
    candidate = report.get("cannbench", {}).get("results", {}).get("candidate", {})
    failed = {str(k): v for k, v in candidate.get("cases", {}).items() if v.get("passed") is False}
    summary = {"version": report.get("version"), "cases": {}}
    for case, entry in report.get("precision", {}).items():
        if entry.get("passed") is False:
            summary["cases"][case] = {"status": failed.get(case, {}).get("status"), "detail": entry.get("detail")}
            if entry.get("invariant_checks"):
                summary["cases"][case]["invariant_checks"] = entry["invariant_checks"]
    if not candidate.get("report") or not report.get("artifact_subdir") or type(report.get("round")) is not int:
        return summary
    work = run / "rounds" / f"{report['round']:03d}" / report["artifact_subdir"]
    path = (work / candidate["report"]).resolve()
    if not path.is_relative_to(run.resolve()) or not path.is_file():
        return summary
    summary["official_report"] = str(path)
    ids = {v.get("case_id"): k for k, v in failed.items()}
    for op in read_json(path).get("operators", []):
        if op.get("operator") != request["operator"]:
            continue
        for row in op.get("cases", []):
            case = ids.get(str(row.get("case_id")))
            if case not in summary["cases"]:
                continue
            evidence = summary["cases"][case]
            if row.get("error_msg"):
                evidence["official_message"] = row["error_msg"]
            if row.get("perf_recheck"):
                evidence["recheck"] = row["perf_recheck"]
            outputs = (row.get("accuracy") or {}).get("output_results") or []
            evidence["failed_outputs"] = [out for out in outputs if out.get("passed") is False]
    return summary


def attach(request, run, settings_path):
    role, action = request.get("role"), request.get("action")
    is_reference = role in ("tester", "acceptor") and action == "reference"
    if (role not in ("designer", "implementer", "acceptor") and not is_reference) or "cannbench_precision" in request:
        return
    official = settings_path.parent / "official"
    contract = {"sources": {name: str(official / name) for name in ("proto.yaml", "desc.md", "cases.yaml", "golden.py")
                            if (official / name).is_file() and (official / name).stat().st_size},
                "runner": runner_rules(read_json(settings_path).get("runner_revision"))}
    if "proto.yaml" in contract["sources"]:
        contract["operator_proto"] = (official / "proto.yaml").read_text(encoding="utf-8-sig").strip()
    if "desc.md" in contract["sources"]:
        contract["operator_precision_notes"] = document_precision((official / "desc.md").read_text(encoding="utf-8-sig"))
    if is_reference:
        request["cannbench_precision"] = contract
        return
    if failure := previous_failures(request, run):
        failure["failure_cases"] = classify(latest(request), failure["cases"])
        contract["last_attempt"] = failure
        contract["diagnostic_guidance"] = (
            "先区分输出 dtype、形状与数值误差。dtype/形状失败先对照 proto 和实际输出。"
            "归约误差可查 ascendc-precision-debug 的 patterns/reduce-accumulation-order.md；"
            "NaN 可查 patterns/numerical-stability.md。用失败用例、怀疑的步骤及预期观测描述假设。"
            "官方报告未给元素下标或中间值时，可向测试者请求能区分两种解释的补测。")
    contract["designer_guidance"] = (
        " 根据 cannbench_precision 中的官方输出契约、算子阈值覆盖、用例与 Golden 设计和复盘。"
        " 区分接口返回的 dtype 和用于比对的表示；按实际输出及检查器选择数值或精确比较规则。"
        " 有失败时在方案中指出用例、失败输出、官方判据和待验证的改动。"
        " 缺少阈值依据时注明未知；使用同一实现覆盖约定的输入范围。")
    request["cannbench_precision"] = contract


def repair_targets(report, run, operator):
    if not report or report.get("outcome") != "precision_failed" or "cannbench" not in report:
        return {}
    rows = report["cannbench"].get("results", {}).get("candidate", {}).get("cases", {})
    cases = [case for case in precision_cases(report, run / "rounds" / f"{report['round']:03d}")
             if rows.get(case, {}).get("passed") is False]
    if not cases:
        return {}
    details = previous_failures({"measurement": report, "operator": operator}, run)["cases"]
    return {case: ("output_dtype" if "dtype 不匹配" in details[case].get("official_message", "")
                   else "official_precision") for case in cases}


REPAIR_FORMAT = (
    "已确认的官方失败要由新的算子实现修复。precision_repair 返回对象：cases 为本次针对的失败用例编号字符串数组，"
    "check 填这些用例在 targets 中对应的值，change 写明修复该官方检查的具体代码改动，"
    "files 填要改的算子实现、绑定或构建文件的候选内相对路径数组，expected 填 official_pass。"
    "output_dtype 对应返回张量的接口类型。补测已有源码应在 assess 选择 available_tests 中的项目，"
    "写明其结果将如何区分修复方案；补测归在原候选，官方用例复验通过才能确认修复。"
)


def highlight_repair(request):
    recovery = request.get("precision_recovery")
    if not recovery:
        return
    action = request["action"]
    if action == "design":
        instruction = ("返回 structure、hypothesis、expected_signal，并在同一 JSON 顶层返回 precision_repair。"
                       "此前确认性复测的计划已被退回。旧的失败结论只覆盖测过的方案，"
                       "请考虑尚未验证的实现或接口路径。") + REPAIR_FORMAT
    elif action == "assess" and request.get("repeated_precision_failure"):
        instruction = PROBE_PLAN
    elif action == "assess":
        instruction = "repair 需在顶层返回 precision_repair；针对性补测需返回 precision_probe_cases，重新设计用 redesign。"
    else:
        instruction = "按 precision_repair 改动指定的实现文件。提交摘要说明如何修复列出的官方失败检查。"
    cases = "、".join(f"{case}({check})" for case, check in recovery["targets"].items())
    header = f"本次优先修复官方失败用例 {cases}。{instruction}"
    if recovery.get("previous_return"):
        header += " 上一次退回原因：" + recovery["previous_return"]
    original = request.get("role_instructions", "")
    if not original.startswith(header):
        request["role_instructions"] = header + "\n" + original


PROBE_NAME = "precision_probe"
PROBE_PLAN = ("连续两个不同源码版本在同一官方用例精度失败。decision 必须填 precision_probe，"
              "precision_probe_plan 含 case（一个重复失败用例）、checkpoint（可观测中间步骤）、"
              "hypotheses（恰好两项，各含 explanation 和在该步骤可区分的 prediction）。")
PROBE_TRACE = ("执行 precision_probe_plan，用冻结用例和参考对照同一候选的中间步骤。"
               "把原始采集日志列在 evidence 中，另附 precision-trace.json，包含 version、candidate_sha256、"
               "case、raw_evidence（同一目录下已列入 evidence 的原始文件相对路径）和按计算顺序排列的 observations。"
               "每项含 checkpoint、reference、candidate、matches 布尔值和 comparison（实际比较判据）。"
               "包含所请求的 checkpoint，并说明观测范围。无法采集返回 unavailable 和原因。")


def repeated_failure(report, history, run, operator, targets):
    """Find adjacent independently measured sources with the same official failure."""
    digest, version = report.get("candidate_sha256"), report.get("version")
    if not targets or not digest or not version or report.get("evidence_kind") != "device":
        return None
    def measured_source(attempt):
        directory = attempt.get("artifact_subdir")
        if not directory or Path(directory).name != directory:
            return None
        root = run / "rounds" / f"{attempt['round']:03d}" / directory / "candidate"
        return runtime_signature(root) if root.is_dir() else None
    def previous_attempts():
        yield from reversed(history[:-1])
        for number in range(report["round"] - 1, 0, -1):
            archive = run / "rounds" / f"{number:03d}" / "report.json"
            if not archive.is_file():
                return
            yield from reversed(read_json(archive).get("attempts", []))
    remaining = dict(targets)
    current_rows = report["cannbench"]["results"]["candidate"]["cases"]
    for old in previous_attempts():
        source, other = old.get("candidate_sha256"), old.get("version")
        if not source or not other or old.get("evidence_kind") != "device":
            return None
        before = repair_targets(old, run, operator)
        rows = old.get("cannbench", {}).get("results", {}).get("candidate", {}).get("cases", {})
        remaining = {k: v for k, v in remaining.items() if before.get(k) == v
                     and current_rows[k].get("case_id") and current_rows[k]["case_id"] == rows[k].get("case_id")}
        if not remaining:
            return None
        if source == digest:
            continue
        if other == version:
            return None
        current_code, prior_code = measured_source(report), measured_source(old)
        if current_code is None or prior_code is None:
            return None
        if not current_code or not prior_code or current_code == prior_code:
            continue
        return {"previous_version": other, "previous_source": source, "current_version": version,
                "current_source": digest, "cases": remaining}
    return None


def probe_plan_valid(plan, repeated):
    if not isinstance(plan, dict) or not isinstance(plan.get("case"), str) or plan["case"] not in repeated["cases"]:
        return False
    options = plan.get("hypotheses")
    if not nonempty_text(plan.get("checkpoint")) or not isinstance(options, list) or len(options) != 2:
        return False
    for field in ("explanation", "prediction"):
        if not all(isinstance(h, dict) and nonempty_text(h.get(field)) for h in options):
            return False
        if options[0][field].strip().casefold() == options[1][field].strip().casefold():
            return False
    return True


def read_probe(work, files, plan, report):
    """Validate a candidate-bound trace and retain the first observed difference."""
    if "precision-trace.json" not in files:
        raise ValueError("缺少 precision-trace.json")
    trace = read_json(work / "precision-trace.json")
    if not isinstance(trace, dict) or any(trace.get(k) != report[k] for k in ("version", "candidate_sha256")):
        raise ValueError("补测版本与被测候选不匹配")
    raw = trace.get("raw_evidence")
    if trace.get("case") != plan["case"] or raw == "precision-trace.json" or raw not in files:
        raise ValueError("缺少目标用例或独立的原始采集文件")
    rows = trace.get("observations")
    if not isinstance(rows, list) or not rows or not all(
            isinstance(r, dict) and nonempty_text(r.get("checkpoint")) and nonempty_text(r.get("comparison"))
            and r.get("reference") is not None and r.get("candidate") is not None and type(r.get("matches")) is bool
            for r in rows):
        raise ValueError("逐个中间步骤需要真实的参考值、候选值、比较判据和结果")
    if not any(r["checkpoint"] == plan["checkpoint"] for r in rows):
        raise ValueError("缺少设计者请求的中间步骤")
    return {"case": plan["case"], "checkpoint": plan["checkpoint"], "raw_evidence": raw,
            "first_observed_difference": next((r["checkpoint"] for r in rows if not r["matches"]), None)}


def runtime_file(name):
    if not nonempty_text(name):
        return False
    path = Path(name)
    if not path.parts or path.anchor or ".." in path.parts or any(
            p.lower() in {"test", "tests", "docs", "examples", "benchmarks", "__pycache__", ".git"}
            for p in path.parts):
        return False
    if path.stem.lower().startswith(("test_", "validate_", "benchmark_")):
        return False
    return (path.name.lower() == "cmakelists.txt" or path.suffix.lower() in {
        ".asc", ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".inl", ".inc", ".py", ".sh", ".cmake", ".s", ".asm"}
        or (path.parts[0] in {"csrc", "cann_bench"} and path.suffix.lower() in {".json", ".yaml", ".yml"}))


def plan_error(plan, targets):
    if not isinstance(plan, dict):
        return "缺少 precision_repair。请针对官方失败用例提交修改方案。"
    cases = plan.get("cases")
    if (not isinstance(cases, list) or not cases or not all(isinstance(k, str) and k in targets
            and targets[k] == plan.get("check") for k in cases)):
        return ("precision_repair.cases 应列出本次失败用例，check 填对应类型 "
                + "/".join(sorted(set(targets.values()))) + "，official_pass 是 expected 的值。")
    if plan.get("expected") != "official_pass" or not nonempty_text(plan.get("change")):
        return "需要具体修复改动，并将目标用例通过官方复验作为预期。"
    files = plan.get("files")
    if not isinstance(files, list) or not files or not all(runtime_file(f) for f in files):
        return "files 需要指向候选内实际执行的算子、绑定或构建源码。"
    return None


def runtime_signature(root):
    return {p.relative_to(root).as_posix(): file_digest(p) for p in root.rglob("*")
            if p.is_file() and runtime_file(p.relative_to(root).as_posix())}


def implementation_error(draft, parent, files, run, nodes, *, build_repair_of=None):
    current = runtime_signature(draft)
    old = runtime_signature(parent) if parent else {}
    if current == old:
        return "算子实现与父版本相同。原源码的确认性测量应由测试者作为补测执行。"
    # A build retry can fix the build while retaining the targeted change from its first draft.
    if build_repair_of:
        original = next((n for n in nodes if n["id"] == build_repair_of and n.get("source")), None)
        if original:
            old = runtime_signature(run / original["source"])
    if not any(current.get(Path(f).as_posix()) != old.get(Path(f).as_posix()) for f in files):
        return "本次方案指定的实现文件没有变化。诊断脚本和文档可以作为原候选的补测证据。"
    for node in reversed(nodes):
        if node.get("outcome") != "precision_failed" or not node.get("source"):
            continue
        source = run / node["source"]
        if source.is_dir() and runtime_signature(source) == current:
            return f"本次实现与已精度失败的 {node['id']} 一致。请依据官方诊断修改实现。"
    return None
