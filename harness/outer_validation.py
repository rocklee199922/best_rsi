"""Isolated designer replay followed by native, paired CANNBench holdouts."""

from copy import deepcopy
from pathlib import Path
import shutil
import sys
from uuid import uuid4

from harness import outer, performance_review
from harness.evaluation import required_invariants, summarize
from harness.operator_loop import OperatorLoop, ask, config_from, initialize
from harness.runtime import (Blocked, file_digest, nonempty_text, positive_int, read_json,
                             run_lock, snapshot, staging_directory, tree_digest, write_json)


def prepare_plan(proposal, plan):
    model, command = plan["model"], plan["role_command"]
    if (not nonempty_text(model) or not isinstance(command, list) or not command
            or not all(nonempty_text(v) for v in command) or not any("{model}" in v for v in command)
            or any("session_role.py" in v for v in command)):
        raise ValueError("Configure a dedicated stateless role command with an explicit {model} argument")
    if not all(positive_int(plan.get(k)) for k in ("rounds", "phase_budget", "timeout_seconds")):
        raise ValueError("Validation requires positive rounds, phase_budget and timeout_seconds")
    families = plan["families"]
    discovery = {families[op].strip().casefold() for op in proposal["discovery_operators"]}
    if "" in discovery:
        raise ValueError("Every discovery operator needs a declared family")
    held = set()
    seeds = []
    for value in plan["held_out_runs"]:
        root = (outer.PROJECT / value).resolve()
        if not outer.location(root):
            raise ValueError("Holdout seed must be an archived project run")
        cfg = read_json(root / "config.json")
        family = families[cfg["operator"]].strip().casefold()
        if not family or family in discovery or family in held:
            raise ValueError("Holdouts must be from distinct families absent from discovery")
        if (cfg["evidence_kind"] != "device" or len(cfg["measure"]) != 3 or
                Path(cfg["measure"][1]).resolve() != outer.PROJECT / "cannbench/adapter.py"):
            raise ValueError("The first outer policy requires a native CANNBench device holdout")
        seeds.append(root)
        held.add(family)
    if len(held) < 2:
        raise ValueError("Use at least two held-out operator families")
    return [v.replace("{model}", model).replace("{python}", sys.executable)
            .replace("{project}", str(outer.PROJECT)) for v in command], seeds


def replay_valid(answer, req, target=outer.FORMAT):
    if not all(nonempty_text(answer.get(k)) for k in ("decision", "reason")):
        return False
    if answer["decision"] in req["available_tests"]:
        return True
    return (answer["decision"] in {"accept", "continue", "repair"}
            and not (target == outer.UNGROUNDED and outer.unanchored_tune(req, answer))
            and not performance_review.validate(answer.get("architecture_review"), req["performance_diagnosis"]["probes"]))


def replay(folder, proposal, command, timeout):
    counts = {"fixed": 0, "regressions": 0, "comparisons": 0}
    examples = proposal["examples"]
    target = proposal.get("target_issue", outer.FORMAT)
    if not any(e["issue"] == target for e in examples) or not any(
            not e["detail"] and not e["issue"] and not e.get("unanchored_tune") for e in examples):
        raise Blocked("Replay needs both a verified failure and an archived successful handoff")
    for i, example in enumerate(examples):
        logs = outer.PROJECT / example["run"] / example["logs"]
        if (file_digest(logs / "request.json") != example["request_digest"]
                or file_digest(logs / "stdout") != example["response_digest"]):
            raise Blocked("A frozen historical handoff changed")
        original = read_json(logs / "request.json")
        result = {}
        decisions = {}
        reviews = {}
        for policy in ((outer.CONTROL, outer.TREATMENT) if i % 2 == 0 else (outer.TREATMENT, outer.CONTROL)):
            work = folder / "replay" / str(i) / policy
            work.mkdir(parents=True, exist_ok=True)
            receipt = work / "answer.json"
            if receipt.exists():
                answer = read_json(receipt)
            else:
                # The dedicated driver receives the saved assessment, never an active
                # session/handoff address. Both arms see the same historical inputs.
                req = deepcopy(original)
                req.pop("experiment_directory", None)
                req["outer_replay"] = "Only return an assessment of the supplied historical evidence. No tools or writes."
                outer.apply_policy(policy, req)
                answer = ask(command, work, work / ("role-" + uuid4().hex[:8]), timeout, req)
                write_json(receipt, answer)
            result[policy] = replay_valid(answer, original, target)
            decisions[policy] = answer.get("decision")
            review = answer.get("architecture_review")
            reviews[policy] = review.get("disposition") if isinstance(review, dict) else None
        a, b = result[outer.CONTROL], result[outer.TREATMENT]
        counts["fixed"] += int(not a and b and example["issue"] == target
                               and (target != outer.UNGROUNDED or reviews[outer.TREATMENT] in {"tune", "reopen"})
                               and decisions[outer.TREATMENT] not in original["available_tests"])
        was_valid = not example["detail"] and not (target == outer.UNGROUNDED and example.get("unanchored_tune"))
        counts["regressions"] += int(not b and (a or was_valid))
        counts["comparisons"] += 1
    return counts


def freeze_seed(seed, target):
    if target.exists():
        return
    state = read_json(seed / "state.json")
    cfg = read_json(seed / "config.json")
    if file_digest(seed / "config.json") != state["config_sha256"]:
        raise Blocked("Seed contract changed")
    committed = int(Path(state["previous_report"]).parent.name) if state.get("previous_report") else 0
    for n in range(1, committed + 1):
        path = seed / "rounds" / f"{n:03d}" / "report.json"
        if not path.exists():
            continue
        row = read_json(path)
        if row["outcome"] in ("baseline_ready", "improved"):
            item = row["attempts"][-1]
            if (item["evidence_kind"] == "device" and set(item["precision"]) == set(cfg["cases"])
                    and all(v["passed"] is True for v in item["precision"].values())):
                break
    else:
        raise Blocked("Holdout seed has no accepted device candidate")
    with staging_directory(target.parent, ".freeze-") as tmp:
        template = seed.parent / "template"
        snapshot(template, tmp / "template", tree_digest(template))
        source = path.parent / item["artifact_subdir"] / "candidate"
        snapshot(source, tmp / "source", item["candidate_sha256"])
        snapshot(seed / state["reference"], tmp / "reference", state["reference_sha256"])
        shutil.copyfile(seed / state["specification"], tmp / "spec.json")
        if file_digest(tmp / "spec.json") != state["specification_sha256"]:
            raise Blocked("Holdout Golden specification changed")
        write_json(tmp / "origin.json", dict(run=str(seed), round=n, operator=cfg["operator"],
                   source=tree_digest(tmp / "source"), template=tree_digest(tmp / "template"),
                   reference=state["reference_sha256"], specification=state["specification_sha256"]))
        tmp.rename(target)


def arm(folder, frozen, policy, command, plan):
    meta = read_json(frozen / "origin.json")
    root = folder / "run"
    if not folder.exists():
        with staging_directory(folder.parent, ".arm-") as tmp:
            snapshot(frozen / "template", tmp / "template", meta["template"])
            run = tmp / "run"
            run.mkdir()
            shutil.copyfile(frozen / "spec.json", run / "spec.json")
            snapshot(frozen / "reference", run / "reference", meta["reference"])
            snapshot(frozen / "source", run / "baseline", meta["source"])
            cfg = config_from(read_json(tmp / "template/template.json"), folder / "template/template.json")
            if cfg["operator"] != meta["operator"] or not cfg.get("bootstrap"):
                raise ValueError("Holdout requires the matching operator/v1 bootstrap template")
            cfg.update(roles={role: command for role in cfg["roles"]}, performance_review=True,
                       outer_policy=policy, max_rounds=plan["rounds"], timeout_seconds=plan["timeout_seconds"],
                       round_archive_relative="knowledge", knowledge_dir=str(root / "knowledge"))
            write_json(run / "setup.json", cfg)
            tmp.rename(folder)
    with run_lock(root):
        if not (root / "state.json").exists():
            initialize(read_json(root / "setup.json"), root)
        state = read_json(root / "state.json")
        if not state.get("outer_seeded"):
            if (state["events"] or file_digest(root / "spec.json") != meta["specification"]
                    or tree_digest(root / "reference") != meta["reference"]
                    or tree_digest(root / "baseline") != meta["source"]):
                raise Blocked("Cannot restore a holdout with a different seed")
            state.update(phase="design", baseline="baseline", baseline_sha256=meta["source"],
                         specification="spec.json", specification_sha256=meta["specification"],
                         reference="reference", reference_sha256=meta["reference"], outer_seeded=True)
            write_json(root / "state.json", state)
        loop = OperatorLoop(root)
        while loop.state["phase"] != "done" and len(loop.state["events"]) < plan["phase_budget"]:
            loop.run_phase()
            if loop.state["status"] == "blocked":
                raise Blocked(f"Holdout blocked in {root}: {loop.state['reason']}")
        if loop.state["phase"] != "done":
            return {"budget_exhausted": True}
        handoffs = outer.examples_for({"rounds": {str(n): outer.inspect_round(root, loop.state, n)
                                                 for n in range(1, loop.state["round"] + 1)}})
        unresolved = sum(bool(attempt.get("architecture_review_unresolved"))
                         for path in (root / "rounds").glob("*/report.json")
                         for attempt in read_json(path)["attempts"])
        if tree_digest(root / loop.state["baseline"]) != loop.state["baseline_sha256"]:
            raise Blocked("Changed final candidate in holdout")
        return dict(source=str(root / loop.state["baseline"]), digest=loop.state["baseline_sha256"],
                    returns=sum(h["issue"] == outer.FORMAT for h in handoffs), exposed=bool(handoffs),
                    unanchored=sum(h["issue"] == outer.UNGROUNDED for h in handoffs),
                    grounded=sum(not h["detail"] and not h["unanchored_tune"]
                                 and h["disposition"] in {"tune", "reopen"} for h in handoffs),
                    unresolved=unresolved, phases=len(loop.state["events"]))


def compare_arms(folder, a, b, target):
    from cannbench.adapter import PAIR_COUNT, measurement_timeout

    control, treatment = folder / outer.CONTROL, folder / outer.TREATMENT
    cfg = read_json(treatment / "run/config.json")
    cfg_a = read_json(control / "run/config.json")
    if (any(cfg[k] != cfg_a[k] for k in ("operator", "cases", "environment", "roles", "max_rounds",
                                         "min_samples", "min_gain_pct", "evidence_kind"))
            or file_digest(control / "run/skills.json") != file_digest(treatment / "run/skills.json")):
        raise Blocked("Held-out arms used different contracts, models or skill catalogs")
    origin = read_json(folder / "seed/origin.json")
    for arm_folder, result in ((control, a), (treatment, b)):
        if (tree_digest(arm_folder / "template") != origin["template"]
                or tree_digest(arm_folder / "run/reference") != origin["reference"]
                or file_digest(arm_folder / "run/spec.json") != origin["specification"]
                or tree_digest(Path(result["source"])) != result["digest"]):
            raise Blocked("Holdout contract, Golden or measured source changed")
    pair = folder / "paired"
    pair.mkdir(exist_ok=True)
    req = dict(round=1, attempt=1, candidate=b["source"], baseline=a["source"], candidate_sha256=b["digest"],
               baseline_sha256=a["digest"], evidence_kind="device", cases=cfg["cases"], environment=cfg["environment"],
               operator=cfg["operator"], bootstrap=False, cannbench_pair_count=PAIR_COUNT,
               specification=str(treatment / "run/spec.json"), reference=str(treatment / "run/reference"),
               required_invariants=required_invariants(read_json(treatment / "run/spec.json")))
    evidence = pair / "accepted-measurement.json"
    if evidence.exists():
        work = pair / read_json(evidence)["work"]
        if read_json(work / "measure/request.json") != req:
            raise Blocked("Cached measurement belongs to different candidates")
        raw = read_json(work / "measure/stdout")
    else:
        work = pair / uuid4().hex
        work.mkdir()
        settings = read_json(Path(cfg["measure"][2]))
        raw = ask(cfg["measure"], work, work / "measure", max(cfg["timeout_seconds"],
                  measurement_timeout(settings, bootstrap=False)), req)
    report = summarize(raw, req, cfg, work)
    if not report.get("performance"):
        cases = raw.get("cannbench", {}).get("results", {}).get("candidate", {}).get("cases", {})
        confirmed = [case for case, row in cases.items()
                     if row.get("status") in {"precision_mismatch", "precision_unstable"}]
        if not confirmed and all(v.get("passed") is True for v in raw.get("precision", {}).values()):
            confirmed = [case for case, row in report.get("precision", {}).items() if row.get("passed") is False]
        if confirmed:
            write_json(evidence, {"work": work.name})
            return dict(passed=False, fewer_issues=False, reason="candidate_failed_correctness",
                        cases=confirmed, evidence=str(work), control=a, candidate=b)
        raise Blocked(f"Final paired measurement has no verified device timings: {work}")
    write_json(evidence, {"work": work.name})
    # Equal sources may establish a reduction in avoidable role calls, never a speedup.
    no_slower = a["digest"] == b["digest"] or report["outcome"] == "improved"
    metric = "unanchored" if target == outer.UNGROUNDED else "returns"
    return dict(passed=bool(a["exposed"] and b["exposed"] and no_slower and b["unanchored"] <= a["unanchored"]
                            and (target != outer.UNGROUNDED or b["grounded"] >= a["grounded"])
                            and b["returns"] <= a["returns"] and not b["unresolved"]),
                fewer_issues=b[metric] < a[metric] and (target != outer.UNGROUNDED or b["grounded"] > a["grounded"]),
                control=a, candidate=b, evidence=str(work),
                measured_outcome=report["outcome"], mean_reduction_pct=report["mean_reduction_pct"])


def validate(key, plan_file):
    proposal = outer.database()["proposals"].get(key)
    if not proposal:
        raise ValueError("Unknown outer proposal")
    if proposal["status"] in {"adopted", "rejected", "superseded", "awaiting_control"}:
        return proposal
    folder = outer.store() / "validations" / key
    folder.mkdir(parents=True, exist_ok=True)
    with run_lock(folder):
        with outer.transaction() as data:
            proposal = data["proposals"][key]
            if proposal["status"] in {"adopted", "rejected", "superseded"}:
                return proposal
            if data["active"] != proposal["control"]:
                proposal["status"] = "superseded"
                return proposal
        try:
            return run_validation(key, proposal, plan_file, folder)
        except (Blocked, ValueError, KeyError, OSError) as exc:
            with outer.transaction() as data:
                data["proposals"][key].update(status="blocked", detail=str(exc), evidence=str(folder))
            raise


def run_validation(key, proposal, plan_file, folder):
    def stage(status):
        with outer.transaction() as data:
            data["proposals"][key].update(status=status, evidence=str(folder))
            data["proposals"][key].pop("detail", None)

    stage("replaying")
    plan = read_json(plan_file)
    frozen = folder / "plan.json"
    command, seeds = prepare_plan(proposal, plan)
    if frozen.exists() and read_json(frozen) != plan:
        raise ValueError("The validation plan was already frozen")
    write_json(frozen, plan)
    code = {p: file_digest(outer.PROJECT / p) for p in (
        "harness/outer.py", "harness/outer_validation.py", "harness/operator_loop.py",
        "harness/performance_review.py", "harness/evaluation.py", "cannbench/adapter.py")}
    for arg in command[1:]:
        if Path(arg).is_absolute() and Path(arg).is_file():
            code[arg] = file_digest(Path(arg))
    revision = folder / "code.json"
    if revision.exists() and read_json(revision) != code:
        raise Blocked("Harness or role driver changed during the validation")
    write_json(revision, code)
    result = replay(folder, proposal, command, plan["timeout_seconds"])
    write_json(folder / "replay.json", result)
    pairs = []
    if result["fixed"] > 0 and not result["regressions"]:
        stage("validating_holdouts")
        for index, seed in enumerate(seeds):
            trial = folder / f"holdout-{index+1}"
            trial.mkdir(exist_ok=True)
            freeze_seed(seed, trial / "seed")
            policies = [outer.CONTROL, outer.TREATMENT]
            if index % 2:
                policies.reverse()
            arms = {p: arm(trial / p, trial / "seed", p, command, plan) for p in policies}
            if any(a.get("budget_exhausted") for a in arms.values()):
                pairs.append({"passed": False, "reason": "phase budget exhausted", "arms": arms})
            else:
                pairs.append(compare_arms(trial, arms[outer.CONTROL], arms[outer.TREATMENT],
                                          proposal.get("target_issue", outer.FORMAT)))
            write_json(trial / "result.json", pairs[-1])
    accept = bool(pairs and all(p["passed"] for p in pairs) and any(p.get("fewer_issues") for p in pairs))
    if any(file_digest(outer.PROJECT / k) != v for k, v in code.items()):
        raise Blocked("Validation code changed while the trial was running")
    with outer.transaction() as data:
        p = data["proposals"][key]
        p.update(status="rejected", replay=result, holdouts=pairs, evidence=str(folder))
        if data["active"] != p["control"]:
            p["status"] = "superseded"
        elif accept:
            p["status"] = "adopted"
            data["active"] = p["candidate"]
        return p
