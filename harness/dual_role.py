"""Two-role candidate ranking, trace inheritance and operator-named skills."""
import math
import re
from pathlib import Path
from statistics import fmean

from harness import batch_selection
from harness.runtime import Blocked, read_json, run_lock, write_json


PROJECT = Path(__file__).resolve().parents[1]


PROMOTION = ("每个算子的前三仅收录正确且源码不同的候选。分数采用冻结参考，"
             "已收录用 70% 延迟分 + 30% CANNBench 分，未收录用 100% 延迟分。"
             "空位按验收填入，池满时严格超过第 3 名才晋级。")


def lane_number(state):
    return batch_selection.slot(state) if batch_selection.active(state) else 1 + (state["round"] - 1) % 3


def parent_for(state):
    if batch_selection.active(state):
        return batch_selection.default_parent(state)
    history = state.get("trace_lanes", {}).get(str(lane_number(state)), [])
    return history[-1] if history else None


def candidate_event(state, tree):
    node = next((n for n in reversed(tree["nodes"]) if n.get("source") == state["candidate"]), None)
    if node is None:
        raise Blocked("Submitted source missing from evolution tree")
    return node


def record_trace(state, tree):
    node = candidate_event(state, tree)
    entries = state.setdefault("trace_lanes", {}).setdefault(str(lane_number(state)), [])
    if not any(e["version"] == node["id"] for e in entries):
        entries.append({"version": node["id"], "round": state["round"], "source": node["source"],
                        "digest": node["source_digest"], "parent": node.get("parent"),
                        "implementation": state.get("implementation", "")})


def rank(state, report, config, listed, version):
    """Pure preview; the controller persists the frozen references and pool together."""
    cases = config["cases"]
    rows = report["performance"]
    if set(rows) != set(cases):
        raise Blocked("Candidate has incomplete case timings")
    candidate = {k: rows[k]["candidate_mean_us"] for k in cases}
    if any(type(v) not in (float, int) or not math.isfinite(v) or v <= 0 for v in candidate.values()):
        raise Blocked("Invalid candidate latency")
    ref = dict(state.get("score_reference") or {"latencies_us": candidate, "latency_version": version})
    if set(ref["latencies_us"]) != set(candidate):
        raise Blocked("Timing cases differ from the frozen reference")
    lat = fmean(100 / (1 + t / ref["latencies_us"][k]) for k, t in candidate.items())
    bench = raw = None
    if listed:
        side = report.get("cannbench", {}).get("results", {}).get("candidate", {})
        raw = side.get("score")
        if type(raw) not in (float, int) or not math.isfinite(raw) or raw < 0:
            raise Blocked("Listed operator requires a valid CANNBench measurement")
        if raw > 0 and "bench_score" not in ref:
            ref.update(bench_score=raw, bench_version=version)
        bench = 100 / (1 + ref["bench_score"] / raw) if raw else 0
    score = lat if not listed else .7 * lat + .3 * bench
    item = {"version": version, "score": score, "latency_score": lat, "bench_score": bench,
            "raw_bench_score": raw, "latencies_us": candidate, "source": state["candidate"],
            "digest": state["candidate_sha256"], "executable": state.get("executable"),
            "trace": lane_number(state), "round": state["round"]}
    old = state.get("top3", [])
    duplicate = any(i["digest"] == item["digest"] for i in old)
    admitted = not duplicate and (len(old) < 3 or score > old[-1]["score"])
    updated = sorted([*old, item], key=lambda i: -i["score"])[:3] if admitted else list(old)
    return {"reference": ref, "candidate": item, "pool": updated, "admitted": admitted,
            "threshold_before": old[-1]["score"] if len(old) == 3 else None}


def skill_directory(store, operator):
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,100}", operator):
        raise ValueError("Invalid canonical operator name")
    return store / "operator-skills" / operator


def lookup_skill(store, operator):
    directory = skill_directory(store, operator)
    skill = directory / "SKILL.md"
    if not skill.is_file():
        return []
    return [{"name": operator, "kind": "operator-skill", "retrieval": "exact-operator-name",
             "path": str(skill), "project_directory": str(PROJECT), "content": skill.read_text(encoding="utf-8")}]


def report_reference(report, run, run_id):
    if report.is_relative_to(PROJECT):
        return "{project}/" + report.relative_to(PROJECT).as_posix()
    return "run " + run_id + " / " + report.relative_to(run).as_posix()


def publish_skill(store, operator, root, state, report, lesson):
    directory = skill_directory(store, operator)
    directory.mkdir(parents=True, exist_ok=True)
    key = f"{state['run_id']}/r{state['round']:03d}"
    with run_lock(directory):
        index = directory / "observations.json"
        items = read_json(index) if index.exists() else {}
        result = report["attempts"][-1]
        if report.get("selection"):
            result = {"version":", ".join(v["version"] for v in report["attempts"]), "outcome":report["outcome"]}
        items[key] = {"version": result.get("version"), "outcome": result["outcome"],
                      "summary": lesson["lesson"], "limit": lesson["applicability"],
                      "soc": report["environment"]["soc"], "report": report_reference(
                          root / "rounds" / f"{state['round']:03d}" / "report.json", root, state["run_id"])}
        write_json(index, items)
        lines = ["---", f"name: {operator}", f"description: {operator} 算子的已归档实现与验收经验",
                 "---", "", f"# {operator}", ""]
        for row in list(items.values())[-8:]:
            lines.extend([f"- {row['version']} · {row['soc']} · {row['outcome']}：{row['summary']}",
                          f"  适用范围：{row['limit']}。证据：{row['report']}"])
        tmp = directory / "SKILL.tmp"
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(directory / "SKILL.md")

