"""Deferred, accuracy-gated selection of three variants per operator generation."""
from pathlib import Path
from statistics import fmean
import math

from harness.runtime import Blocked, file_digest, read_json, write_json

LEGACY_POLICY = "pytorch-speedup-top3/v1"
POLICY = "pytorch-speedup-top2-potential/v2"
CANNBENCH_POLICY = "cannbench-speedup-top2-potential/v1"
CANNBENCH_REFERENCE = "cannbench-official"
WIDTH = 3
LEGACY_PROMPT = ("每轮从轮初的全局前三派生三个变体。精度及冻结不变量全部通过后，以逐用例"
          "原生 PyTorch 耗时 / 候选耗时的等权算术平均排名。轮末一次合并旧前三和合格变体，"
          "相同源码去重，同速保留旧版本。CANNBench 分数只记录。")


def active(state):
    return state.get("selection_policy") in (LEGACY_POLICY, POLICY, CANNBENCH_POLICY)


PROMPT = ("尚无全过版本时，前两席优先修复通过数最多的不同源码，第三席保留其余至少通过半数且通过子集平均加速比最高的源码。冷启动父版只供修复，不晋级。出现全过版本后，前两席按全套用例全过后的逐例 PyTorch 加速比算术平均选出。第三席可修复一个至少通过半数用例、"
          "且在同一通过子集上胜过历代所有全过版本的候选，取领先比例最高者，否则沿用全过第三名。"
          "潜力父版只派生一次，子代复验全部用例。全局最佳和 Meta 只认全过版本。")


def has_potential(state):
    return state.get("selection_policy") in (POLICY, CANNBENCH_POLICY)


def prompt(state):
    if state.get("selection_policy") == CANNBENCH_POLICY:
        return ("精度仅采用 CANNBench 官方报告。"
                + PROMPT.replace("逐例 PyTorch 加速比", "逐例 CANNBench 官方基准加速比"))
    return LEGACY_PROMPT if state.get("selection_policy") == LEGACY_POLICY else PROMPT


def parents(state):
    return state.get("parent_pool", state.get("top3", []))


def eligible_parents(state):
    pool = parents(state)
    potential = next((row for row in pool if row.get("slot_kind") == "potential"), None)
    if potential and slot(state) == state.get("variants_per_round", WIDTH):
        return [potential]
    complete = [row for row in pool if row.get("slot_kind") != "potential"]
    if complete and (potential or complete[0].get("slot_kind") == "accuracy_repair"):
        return [complete[(slot(state) - 1) % len(complete)]]
    return complete


def enough_cases(passed, total):
    return passed > 0 and 2 * passed >= total


def slot(state):
    return min(state.get("variants_per_round",WIDTH),len(state.get("finished_variants", [])) + 1)


def default_parent(state):
    pool = eligible_parents(state)
    return pool[(slot(state) - 1) % len(pool)] if pool else None


def valid_times(values, cases):
    if not isinstance(values,dict) or set(values) != set(cases) or not all(
            type(v) in (int,float) and math.isfinite(v) and v > 0 for v in values.values()):
        raise Blocked("Expected positive finite latencies for every frozen case")
    return values


def measure(root, work, state, config, raw, report, version, *, partial=False):
    cases=config["cases"]
    passed = [case for case in cases if report["precision"].get(case, {}).get("passed") is True]
    if set(report["precision"]) != set(cases) or (not partial and len(passed) != len(cases)):
        raise Blocked("Cannot rank a candidate without full precision coverage")
    if partial and (len(passed) == len(cases) or not enough_cases(len(passed), len(cases))):
        raise Blocked("Insufficient partial precision evidence")
    timings=valid_times({k:v.get("candidate_mean_us") for k,v in report["performance"].items()},passed)
    if state.get("selection_policy") == CANNBENCH_POLICY:
        return official_result(state, report, version, timings, cases, partial)
    anchor_file=root/"pytorch-timing.json"
    if anchor_file.exists():
        ref=read_json(anchor_file)
        evidence=root/ref["evidence"]
        if (not evidence.is_file() or file_digest(evidence)!=ref["digest"] or ref["config"]!=state["config_sha256"]):
            raise Blocked("Frozen PyTorch timing evidence changed")
    else:
        record=raw.get("pytorch_timing") or {}
        path=record.get("evidence")
        if (not path or path not in raw.get("evidence",[]) or not (work/path).resolve().is_relative_to(work.resolve())
                or not (work/path).is_file() or record.get("kind")!="native_pytorch"):
            raise Blocked("Missing measured native PyTorch timing evidence")
        measured=read_json(work/path)
        times=valid_times(measured.get("latencies_us"),cases)
        if measured.get("kind")!="native_pytorch" or measured.get("operator")!=config["operator"]:
            raise Blocked("PyTorch reference does not match the frozen operator")
        ref={"kind":"native_pytorch","latencies_us":times,"environment":measured.get("environment"),"config":state["config_sha256"],
             "evidence":(work/path).relative_to(root).as_posix(),"digest":file_digest(work/path)}
        write_json(anchor_file,ref)
    current_env=report.get("cannbench",{}).get("results",{}).get("candidate",{}).get("environment")
    if ref.get("environment") is not None and current_env!=ref["environment"]:
        raise Blocked("Candidate and frozen native PyTorch anchor have different runner environments")
    torch=valid_times(ref["latencies_us"],cases)
    ratios={k:torch[k]/timings[k] for k in passed}
    if any(not math.isfinite(v) for v in ratios.values()):
        raise Blocked("Invalid speedup")
    parent=next((v for v in parents(state) if v["version"]==state["plan"].get("base_version")),None)
    score=fmean(ratios.values())
    common = [k for k in passed if parent and k in parent.get("latencies_us", {})]
    ranking = ({"subset_speedup":score, "passed_cases":passed, "failed_cases":[k for k in cases if k not in ratios]}
               if partial else {"speedup":score, "score":score})
    return {"version":version, **ranking, "case_speedups":ratios,"latencies_us":timings,
            "parent_version":parent["version"] if parent else None,
            "speedup_vs_parent":fmean(parent["latencies_us"][k]/timings[k] for k in common) if common else None,
            "raw_bench_score":report.get("cannbench",{}).get("results",{}).get("candidate",{}).get("score"),
            "source":state["candidate"],"digest":state["candidate_sha256"],"executable":state.get("executable"),
            "round":state["round"],"variant":slot(state),"reference":"pytorch-timing.json"}


def official_result(state, report, version, timings, cases, partial):
    rows = report["cannbench"]["results"]["candidate"]["cases"]
    references = valid_times({k:rows[k].get("baseline_perf_us") for k in timings}, list(timings))
    ratios = {k:references[k]/v for k,v in timings.items()}
    if not all(math.isfinite(v) and v > 0 for v in ratios.values()):
        raise Blocked("Invalid CANNBench speedup")
    result = ({"subset_speedup":fmean(ratios.values()), "passed_cases":list(ratios),
               "failed_cases":[k for k in cases if k not in ratios]} if partial else
              {"speedup":fmean(ratios.values()), "score":fmean(ratios.values())})
    return dict(result, version=version, case_speedups=ratios, latencies_us=timings,
                baseline_perf_us=references, reference=CANNBENCH_REFERENCE,
                raw_bench_score=report["cannbench"]["results"]["candidate"].get("score"),
                source=state["candidate"], digest=state["candidate_sha256"], executable=state.get("executable"),
                round=state["round"], variant=slot(state))


def select(old, variants):
    # Stable sort preserves incumbents and then slot order for equal speedups.
    by_source={x["digest"]:x for x in old}
    for row in variants:
        item=row.get("speedup_result")
        if item is not None and row.get("outcome")=="qualified":
            by_source.setdefault(item["digest"],item)
    return sorted(by_source.values(),key=lambda x:-x["speedup"])[:WIDTH]


def cold_parents(rows, used, cases):
    """Repair seeds only. Never enter the leaderboard or establish an anchor."""
    eligible = {}
    for row in rows:
        passed = row.get("passed_cases", [])
        if (row.get("digest") and row.get("source") and 0 < len(passed) < len(cases)
                and len(set(passed)) == len(passed) and set(passed) < set(cases)):
            eligible.setdefault(row["digest"], row)
    ranked = sorted(eligible.values(), key=lambda r: -len(r["passed_cases"]))
    seeds = [dict(row, slot_kind="accuracy_repair") for row in ranked[:2]]
    fast = []
    for row in ranked[2:]:
        ratios = row.get("case_speedups", {})
        if (row["digest"] not in used and enough_cases(len(ratios), len(cases))
                and set(ratios) == set(row["passed_cases"])
                and all(math.isfinite(v) and v > 0 for v in ratios.values())):
            fast.append(dict(row, subset_speedup=fmean(ratios.values()), slot_kind="potential", cold_start=True))
    if fast:
        seeds.append(max(fast, key=lambda r: (r["subset_speedup"], len(r["passed_cases"]))))
    return seeds


def choose_parents(full, partials, used, cases):
    """Compare incomplete candidates against all full candidates on identical subsets."""
    ranked = sorted(full, key=lambda row: -row["speedup"])
    if not ranked:
        return cold_parents(partials, used, cases)
    best = None
    for item in partials:
        ratios = item["case_speedups"]
        if (item["digest"] in used or not set(ratios) < set(cases)
                or not enough_cases(len(ratios), len(cases))):
            continue
        reference, reference_speed = max(
            ((row, fmean(row["case_speedups"][k] for k in ratios)) for row in ranked),
            key=lambda pair: pair[1])
        lead = fmean(ratios.values()) / reference_speed
        if lead > 1 and (best is None or (lead, len(ratios)) > (best["relative_speedup"], len(best["passed_cases"]))):
            best = dict(item, slot_kind="potential", relative_speedup=lead,
                        reference_version=reference["version"], reference_subset_speedup=reference_speed)
    return [*ranked[:2], best] if best else ranked[:WIDTH]


def breeding_pool(folder, state, finished, champions, cases):
    # A historical fourth place can be the fastest reference on a particular subset.
    full = {row["digest"]: row for row in champions}
    partials = {}
    used = set()

    sources = {event["source_digest"]:event["source"] for event in state.get("events", [])
               if event.get("action") == "implement" and event.get("status") == "active"
               and event.get("source_digest") and event.get("source")}

    def collect(attempts):
        for attempt in attempts:
            if attempt.get("outcome") == "qualified" and (row := attempt.get("speedup_result")):
                if state.get("selection_policy") != CANNBENCH_POLICY or row.get("reference") == CANNBENCH_REFERENCE:
                    full.setdefault(row["digest"], row)
            if attempt.get("outcome") == "precision_failed":
                row = attempt.get("potential_result")
                if row and state.get("selection_policy") == CANNBENCH_POLICY and row.get("reference") != CANNBENCH_REFERENCE:
                    row = None
                if row is None:
                    observed = attempt
                    official = None
                    if state.get("selection_policy") == CANNBENCH_POLICY:
                        official = attempt.get("cannbench", {}).get("results", {}).get("candidate", {}).get("cases")
                    if official is not None:
                        observed = dict(attempt, precision=official)
                    else:
                        row = attempt.get("repair_seed")
                    if row is None and attempt.get("candidate_sha256") in sources:
                        row = repair_seed(observed, cases, sources[attempt["candidate_sha256"]])
                if row and (row["digest"] not in partials or not partials[row["digest"]].get("case_speedups")):
                    partials[row["digest"]] = row
            if repaired := attempt.get("design", {}).get("repair_potential_digest"):
                used.add(repaired)

    for path in sorted(folder.parent.glob("*/report.json")):
        if path.parent.name.isdigit() and int(path.parent.name) < state["round"]:
            record = read_json(path)
            if active({"selection_policy":record.get("selection", {}).get("policy")}):
                collect(record["attempts"])
    collect(finished)
    if not partials:
        return champions
    if full:
        partials = {d:v for d,v in partials.items() if v.get("case_speedups")}
    return choose_parents(full.values(), partials.values(), used, cases)


def repair_seed(attempt, cases, source):
    rows = attempt.get("precision", {})
    passed = [k for k in cases if rows.get(k, {}).get("passed") is True]
    if (set(rows) == set(cases) and 0 < len(passed) < len(cases) and source
            and attempt.get("candidate_sha256") and attempt.get("version") and attempt.get("round")):
        return dict(version=attempt["version"], source=source, digest=attempt["candidate_sha256"],
                    round=attempt["round"], variant=attempt.get("variant",attempt.get("attempt")),
                    passed_cases=passed, failed_cases=[k for k in cases if k not in passed])


def finish(loop, folder, attempt):
    state=loop.state
    number=slot(state)
    attempt=dict(attempt,variant=number,design=state["plan"],route="round_selection")
    if has_potential(state) and attempt["outcome"] == "precision_failed" and not attempt.get("potential_result"):
        attempt.setdefault("round", state["round"])
        attempt.setdefault("candidate_sha256", state.get("candidate_sha256"))
        if seed := repair_seed(attempt, loop.config["cases"], state.get("candidate")):
            attempt["repair_seed"] = seed
    write_json(Path(attempt["artifact_dir"])/"report.json",attempt)
    write_json(folder/f"variant-{number}.json",attempt)
    finished=[*state.get("finished_variants",[]),attempt]
    if number < loop.config.get("variants_per_round",WIDTH):
        # All three designs see exactly the incumbents at the beginning of the generation.
        return {"finished_variants":finished,"phase":"design","attempt":number+1,"candidate":None,
                "candidate_sha256":None,"executable":None,"plan":None,"implementation":None,
                "candidate_precision_repair":None,"build_count":0,"build_deadline":None,"build_feedback":None,
                "history_replay_source":None,"history":[],"invalid":0,"no_gains":0,"architecture_review_return":None}
    old=state.get("top3",[])
    pool=select(old,finished)
    policy = state.get("selection_policy", POLICY)
    breeding = breeding_pool(folder,state,finished,pool,loop.config["cases"]) if has_potential(state) else pool
    kept={v["digest"] for v in pool}
    added=[v["version"] for v in pool if v["digest"] not in {o["digest"] for o in old}]
    outcome="baseline_ready" if pool and not old else "improved" if added else "no_gain" if pool else "no_qualified_variant"
    report={"schema":"operator-generation/v2","round":state["round"],"design":state["plan"],
            "environment":loop.config["environment"],"cases":loop.config["cases"],"outcome":outcome,
            "candidate_sha256":state.get("candidate_sha256"),"baseline_sha256":state.get("baseline_sha256"),
            "attempts":finished,"selection":{"policy":policy,"before":old,"after":pool,"admitted":added,
            "parent_pool":breeding,
            "replaced":[o["version"] for o in old if o["digest"] not in kept],
            "best_changed":bool(pool and (not old or old[0]["digest"]!=pool[0]["digest"]))}}
    write_json(folder/"report.json",report)
    source_label = "CANNBench 基准" if policy == CANNBENCH_POLICY else "PyTorch"
    lines=[f"# 第 {state['round']} 轮 · 全局前三选拔","",
           f"| 变体 | 版本 | 验收 | 相对 {source_label} 加速比 | CANNBench |","|---:|---|---|---:|---:|"]
    for v in finished:
        item=v.get("speedup_result") or {}
        speed=f"{item['speedup']:.4f}×" if item else "—"
        if potential := v.get("potential_result"):
            speed = f"{potential['subset_speedup']:.4f}×（仅通过的 {len(potential['passed_cases'])}/{len(loop.config['cases'])} 例）"
        bench=(item or v.get("potential_result") or {}).get("raw_bench_score")
        lines.append(f"| {v['variant']} | [{v['version']}](variant-{v['variant']}.json) | {v['outcome']} | {speed} | {bench if bench is not None else '—'} |")
    lines.extend(["","下一轮父版本："+"、".join(x["version"] + ("（潜力修复）" if x.get("slot_kind") == "potential" else "") for x in breeding) if breeding else "本轮尚无合格父版本。",""])
    for parent in breeding:
        if parent.get("slot_kind") == "accuracy_repair" or parent.get("cold_start"):
            label = "精度修复" if parent["slot_kind"] == "accuracy_repair" else "速度潜力"
            lines.append(f"冷启动{label}：{parent['version']} 通过 {len(parent['passed_cases'])}/{len(loop.config['cases'])} 例，仅用于修复。")
        elif parent.get("slot_kind") == "potential":
            lines.extend([f"潜力位 {parent['version']} 通过 {len(parent['passed_cases'])}/{len(loop.config['cases'])} 例。"
                          f"在这组用例上平均 {parent['subset_speedup']:.4f}×，历史全过版本中最快的 "
                          f"{parent['reference_version']} 为 {parent['reference_subset_speedup']:.4f}×。"
                          f"待修复用例：{', '.join(parent['failed_cases'])}。", ""])
    (folder/"report.md").write_text("\n".join(lines),encoding="utf-8")
    return {"phase":"review","finished_variants":finished,"history":finished}
