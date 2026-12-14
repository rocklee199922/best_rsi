"""Adopt CANNBench's recorded results when migrating a running experiment."""
from pathlib import Path
import shutil

from cannbench import adapter
from harness import batch_selection as batch
from harness.evaluation import summarize
from harness.runtime import Blocked, read_json, tree_digest, write_json


def completed_pairs_after_budget_cut(previous, settings, request, old):
    """Accept completed pairs from one frozen batch after lowering its repeat count."""
    count = request.get("cannbench_pair_count")
    if (request.get("selection_policy") != batch.CANNBENCH_POLICY or not count
            or (old.get("cannbench_pair_count") or 0) <= count):
        return None
    progress = read_json(previous / "paired-progress.json")
    if progress["discarded"] or progress["accepted"][:count] != list(range(1, count + 1)):
        return None
    if tree_digest(previous / "baseline") != request["baseline_sha256"]:
        return None
    assignment = read_json(previous / "device-assignment.json")
    expected_device = f"npu:{assignment['device_id']}"
    first = ["baseline", "candidate"]
    if (request["round"] + request["attempt"]) % 2 == 0:
        first.reverse()
    pairs, evidence = {}, ["device-assignment.json", "paired-progress.json"]
    cases = request["cases"]
    for slot in range(1, count + 1):
        folder = previous / f"pair-{slot:02d}"
        if (folder / "exit-code").read_text().strip() != "0":
            return None
        order = first if slot % 2 else first[::-1]
        results = adapter.read_pair_reports(settings, request, folder, order)
        candidate, baseline = results["candidate"], results["baseline"]
        if not all(row["passed"] for side in results.values() for row in side["cases"].values()):
            return None
        if (candidate["device"] != expected_device or baseline["device"] != expected_device
                or candidate["environment"] != baseline["environment"]
                or pairs and baseline["environment"] != pairs[1]["results"]["baseline"]["environment"]):
            return None
        pairs[slot] = {"slot": slot, "sequence": slot, "order": order, "results": results}
        evidence.extend(adapter.pair_evidence(folder, previous))
    if adapter.slow_pair(pairs, cases):
        return None
    accepted = list(pairs.values())
    merged = adapter.merge_pairs(accepted, cases)
    raw = {key: request[key] for key in ("baseline_sha256", "candidate_sha256", "evidence_kind")}
    raw.update(compile={"passed": True, "detail": "Reused completed official same-card pairs"},
               precision={k: {"passed": row["passed"], "detail": "CANNBench " + row["status"]}
                          for k, row in merged["candidate"]["cases"].items()},
               evidence=evidence,
               cannbench={"operator": settings["operator"], "order": first, "results": merged,
                          "pairs": accepted, "discarded_pairs": [],
                          "measurement_host": assignment["host"], "device_id": assignment["device_id"]})
    return raw


def official_measurement(previous, settings, request):
    """Read the same frozen sources and official reports without running the device again."""
    logs = previous / "measure"
    old = read_json(logs / "request.json")
    keys = ("round", "attempt", "baseline_sha256", "candidate_sha256", "cases", "bootstrap", "evidence_kind")
    if any(old.get(k) != request.get(k) for k in keys):
        return None
    if tree_digest(previous / "candidate") != request["candidate_sha256"]:
        return None
    if not request.get("bootstrap"):
        try:
            if paired := completed_pairs_after_budget_cut(previous, settings, request, old):
                return paired
        except (adapter.MeasurementUnavailable, OSError, ValueError, KeyError):
            pass
    saved = logs / "stdout"
    if saved.stat().st_size:
        raw = read_json(saved)
    elif request.get("bootstrap"):
        directory = previous / "cannbench-candidate"
        code = int((directory / "exit-code").read_text(encoding="utf-8"))
        side, path = adapter.read_side(settings, request, "candidate", directory, code)
        side["report"] = path.relative_to(previous).as_posix()
        raw = {k:request[k] for k in ("baseline_sha256","candidate_sha256","evidence_kind")}
        raw.update(compile={"passed":True,"detail":"CANNBench archived evaluation"},
                   evidence=[side["report"],"cannbench-candidate/runner.log"],
                   cannbench={"operator":settings["operator"],"order":["candidate"],"results":{"candidate":side}})
    else:
        return None
    if raw.get("compile", {}).get("passed") is not True:
        return None
    benchmark = raw["cannbench"]
    candidate = benchmark["results"]["candidate"]
    # Timing aggregates remain as originally measured. Load each metadata baseline from
    # the original official report instead of reading it from rounded markdown.
    path = previous / candidate["report"]
    exit_code = int((path.parent.parent / "exit-code").read_text(encoding="utf-8"))
    side = adapter.parse_report(read_json(path), settings["operator"], request["cases"], exit_code,
                                speedup_only=True)
    if set(side["cases"]) != set(candidate["cases"]):
        return None
    for case, row in candidate["cases"].items():
        if row["passed"] and not side["cases"][case]["passed"]:
            return None
        ref = side["cases"][case].get("baseline_perf_us")
        if ref is not None:
            row["baseline_perf_us"] = ref
    raw["precision"] = {k:{"passed":v["passed"],"detail":"CANNBench "+v["status"]}
                        for k,v in candidate["cases"].items()}
    raw["evidence"] = [name for name in raw["evidence"] if not name.endswith((
        "invariants.json","probe.log","/timing.json")) and not name.startswith("torch-reference/")]
    raw.pop("pytorch_timing",None)
    return raw


def reuse(loop, work, req, settings):
    for previous in sorted(work.parent.glob(f"{req['attempt']:02d}-test-*"),
                           key=lambda p:p.stat().st_mtime_ns,reverse=True):
        if previous == work:
            continue
        try:
            raw = official_measurement(previous, settings, req)
            if raw is None:
                continue
            report = summarize(raw, req, loop.config, previous)
        except (Blocked, ValueError, KeyError, TypeError, OSError):
            continue
        for name in raw["evidence"]:
            dest = work / name
            dest.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(previous/name,dest)
        from harness.early_repair import confirmed
        if draft := confirmed(previous, report, req["candidate_sha256"]):
            req["archived_repair_draft"] = draft
        logs = work / "measure"
        logs.mkdir(exist_ok=True)
        source = raw["cannbench"]["results"]["candidate"]["report"]
        provenance = "measure/reused-from.json"
        write_json(work/provenance, {"measurement":(previous/source).relative_to(loop.root).as_posix()})
        if provenance not in raw["evidence"]:
            raw["evidence"].append(provenance)
        write_json(logs/"request.json",req)
        write_json(logs/"stdout",raw)
        return raw
    return None


def adopt(loop):
    state = loop.state
    if state.get("selection_policy") == batch.CANNBENCH_POLICY or not batch.active(state):
        return
    if state["status"] in {"passed","exhausted"}:
        return
    old = state["selection_policy"]
    state["selection_policy"] = batch.CANNBENCH_POLICY
    state["selection_policy_migration"] = {"from":old,"round":state["round"],"attempt":state["attempt"]}
    # Existing incumbents can still serve as same-device timing controls. Rankings
    # use a common official reference from this point forward.
    state["top3"] = [v for v in state.get("top3",[]) if v.get("reference") == batch.CANNBENCH_REFERENCE]
    if state["top3"]:
        state["parent_pool"] = state["top3"]
    else:
        state.pop("parent_pool",None)
    if state["phase"] in {"assess","supplement","review"} and state.get("candidate"):
        if state["phase"] == "review":
            archived = loop.root/"rounds"/f"{state['round']:03d}"/"report.json"
            if archived.is_file():
                shutil.copyfile(archived,archived.with_name("report-before-cannbench-only.json"))
            state["finished_variants"] = state["finished_variants"][:-1]
        state.update(phase="test",status="active",reason=None,history=[],requested_test=None,
                     architecture_review_return=None)
    write_json(loop.root/"state.json",state)
