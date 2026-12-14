"""Event-driven, versioned policies around operator/v1. The kernel gate is independent."""

from contextlib import contextmanager, ExitStack
from pathlib import Path
import re
import time

from harness import performance_review
from harness.runtime import file_digest, read_json, run_lock, write_json


PROJECT = Path(__file__).resolve().parents[1]
CONTROL = "original"
TREATMENT = "designer-assess-contract-v1"
FORMAT = "invalid_architecture_response"
UNGROUNDED = "repeated_tune_without_case_reference"


def store():
    return PROJECT / ".rsi/harness-evolution"


def database():
    path = store() / "registry.json"
    return read_json(path) if path.exists() else {
        "schema": 1, "active": CONTROL, "batches": {}, "runs": {}, "proposals": {}}


@contextmanager
def transaction():
    folder = store()
    folder.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        for attempt in range(60):
            try:
                stack.enter_context(run_lock(folder))
                break
            except ValueError:
                if attempt == 59:
                    raise
                time.sleep(.1)
        data = database()
        yield data
        write_json(folder / "registry.json", data)


def location(root):
    root = root.resolve()
    if root.name == "run" and root.parent.parent in (PROJECT / ".rsi/experiments", PROJECT / "cannbench/runs"):
        return root.relative_to(PROJECT).as_posix()
    return None


def batch_version(data, members):
    versions = {data["runs"][m]["policy"] for m in members if m in data["runs"]}
    for key in members:
        path = PROJECT / key
        for name in ("config.json", "setup.json"):
            if (path / name).is_file():
                versions.add(read_json(path / name).get("outer_policy", CONTROL))
                break
    if len(versions) > 1:
        raise ValueError("A batch cannot mix previously pinned harness policies")
    return next(iter(versions), data["active"])


def register(name, members):
    """Members are canonical run roots with their scheduled last round, or 0 for run limit."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", name) or not members:
        raise ValueError("Expected a batch name and at least one run")
    targets = {location(root): n for root, n in members.items()}
    if None in targets or any(type(n) is not int or n < 0 for n in targets.values()):
        raise ValueError("Expected project experiment run directories and nonnegative targets")
    with transaction() as data:
        current = data["batches"].get(name)
        if current:
            if (current["members"].keys() != targets.keys() or
                    any(targets[k] < n for k, n in current["members"].items())):
                raise ValueError("Use a new batch name for different members or reduced budgets")
            current["members"] = targets
        else:
            policy = batch_version(data, targets)
            for other in data["batches"].values():
                if other["policy"] != policy and targets.keys() & other["members"].keys():
                    raise ValueError("Run is already pinned to a different batch policy")
            data["batches"][name] = dict(members=targets, policy=policy)
        reconcile(data, name)
        return data["batches"][name]


def pin(root):
    key = location(root)
    if not key:
        return CONTROL
    # Serialize start against an activation or batch registration. Persist the
    # reservation before the new experiment directory becomes visible.
    with transaction() as data:
        if key not in data["runs"]:
            policy = next((b["policy"] for b in data["batches"].values() if key in b["members"]), data["active"])
            data["runs"][key] = {"policy": policy, "rounds": {}}
        return data["runs"][key]["policy"]


def apply_policy(policy, request):
    if policy not in (CONTROL, TREATMENT):
        raise ValueError(f"Unknown harness policy {policy}")
    if policy == TREATMENT and request.get("action") == "assess" and request.get("performance_diagnosis"):
        request["architecture_response_contract"] = {
            "choose_one": {
                "request_measurement": {"decision": request.get("available_tests", []),
                                        "reason": "指出用例、两个待区分的解释，以及什么结果会改变下一步"},
                "decide": {"required_top_level": ["decision", "reason", "architecture_review"],
                           "architecture_review": {"disposition": ["tune", "reopen", "defer"],
                                                   "mechanism": "引用实测用例 ID 或本次补测文件，区分观察与假设",
                                                   "next_action": "写明下一处待改动及什么测量结果会改变设计"}},
            },
            "reopen_requires": [k for k, v in request["performance_diagnosis"].get("probes", {}).items()
                                if v.get("supports_reopen") is True],
        }
        request["role_instructions"] = ("按 architecture_response_contract 选择一个分支。若给出结论，"
                                        "将 architecture_review 放在返回 JSON 顶层。\n" + request["role_instructions"])


def unanchored_tune(req, answer):
    """A narrow, auditable signal: a tune decision without an identifiable case or probe."""
    review = answer.get("architecture_review") or {}
    diagnosis = req["performance_diagnosis"]
    cases = req.get("measurement", {}).get("performance", {})
    if (not cases or not diagnosis.get("slowest_cases") or not isinstance(review, dict)
            or review.get("disposition") != "tune" or answer.get("decision") in req.get("available_tests", [])):
        return False
    prose = " ".join(str(v) for v in (answer.get("reason"), review.get("mechanism"), review.get("next_action"),
                                      review.get("evidence"))).casefold()
    if any(path.casefold() in prose for path in diagnosis.get("probes", {})):
        return False
    for case in cases:
        name = re.escape(str(case).casefold())
        pattern = (r"(?:\bcase(?:s)?|用例|样例|编号)\s*[#：:\[（(]?\s*0*" + name + r"(?!\d)"
                   if str(case).isdigit() else r"(?<![a-z0-9_])" + name + r"(?![a-z0-9_])")
        if re.search(pattern, prose):
            return False
    return True


def inspect_round(root, state, number):
    folder = root / "rounds" / f"{number:03d}"
    report = read_json(folder / "report.json")
    if report["round"] != number:
        raise ValueError("Archived round number mismatch")
    handoffs = []
    seen = set()
    for event in state.get("events", []):
        work = root / event["work"]
        if work.parent != folder or event["action"] != "assess" or work in seen:
            continue
        seen.add(work)
        logs = work / "role"
        if not all((logs / f).is_file() for f in ("request.json", "stdout")):
            continue
        req = read_json(logs / "request.json")
        diag = req.get("performance_diagnosis")
        if not diag or req.get("measurement", {}).get("evidence_kind") != "device":
            continue
        try:
            answer = read_json(logs / "stdout")
        except ValueError:
            continue
        if not isinstance(answer, dict):
            continue
        invalid = (answer.get("decision") not in req.get("available_tests", [])
                   and performance_review.validate(answer.get("architecture_review"), diag.get("probes", {})))
        handoffs.append({"logs": logs.relative_to(root).as_posix(), "request_digest": file_digest(logs / "request.json"),
                         "response_digest": file_digest(logs / "stdout"),
                         "digest": req.get("measurement", {}).get("candidate_sha256"),
                         "disposition": (answer.get("architecture_review") or {}).get("disposition")
                         if isinstance(answer.get("architecture_review"), dict) else None,
                         "unanchored_tune": bool(not invalid and event["status"] != "returned"
                                                 and unanchored_tune(req, answer)),
                         "issue": FORMAT
                         if invalid and event["status"] == "returned" and event.get("reason") == invalid else None,
                         "detail": invalid or None})
    return {"report": (folder / "report.json").relative_to(root).as_posix(), "handoffs": handoffs}


def examples_for(run):
    examples = []
    previous = None
    for number, archive in sorted(run.get("rounds", {}).items(), key=lambda item: int(item[0])):
        handoffs = [dict(h, round=int(number)) for h in archive["handoffs"]]
        last = next((h for h in reversed(handoffs) if not h["detail"]), None)
        if (last and last.get("unanchored_tune") and last.get("digest") and previous
                and previous.get("unanchored_tune") and previous.get("digest")
                and previous["digest"] != last["digest"] and previous["round"] + 1 == last["round"]):
            last.update(issue=UNGROUNDED, previous_logs=previous["logs"])
        examples.extend(handoffs)
        previous = last
    return examples


def reconcile(data, name):
    batch = data["batches"][name]
    affected = {FORMAT: set(), UNGROUNDED: set()}
    examples = []
    complete = True
    for key, target in batch["members"].items():
        run = data["runs"].get(key, {})
        complete &= bool(run.get("terminal") and run.get("last_round", 0) >= target)
        for handoff in examples_for(run):
            examples.append(dict(handoff, run=key, operator=run["operator"]))
            if handoff["issue"]:
                affected[handoff["issue"]].add(re.sub(r"[\s_-]", "", run["operator"].casefold()))
    batch["affected_operators"] = sorted(set.union(*affected.values()))
    batch["operators_by_issue"] = {k: sorted(v) for k, v in affected.items() if v}
    batch["complete"] = complete
    # Compare regressions and successful responses to the same type of request.
    recurring = [k for k, v in affected.items() if len(v) >= 2]
    if batch["policy"] == CONTROL and recurring:
        key = name + "--" + TREATMENT
        if key not in data["proposals"]:
            data["proposals"][key] = {
                "batch": name, "control": CONTROL, "candidate": TREATMENT, "status": "awaiting_control",
                "target_issue": recurring[0],
                "trigger": "batch_closed" if complete else "cross_operator_recurrence",
                "hypothesis": ("Presenting the assessment response contract reduces invalid architecture verdicts"
                               if recurring[0] == FORMAT else
                               "Requesting a measured case or a probe reduces repeated unsupported tuning decisions"),
                "examples": examples, "discovery_operators": sorted({
                    r["operator"] for k in batch["members"] if (r := data["runs"].get(k)) and r.get("operator")})}
        proposal = data["proposals"][key]
        if proposal["status"] == "awaiting_control" and any(not e["detail"] and not e["issue"]
                                                            and not e.get("unanchored_tune") for e in examples):
            proposal.update(status="awaiting_replay", examples=examples,
                            discovery_operators=sorted({e["operator"] for e in examples}))
        batch["proposal"] = key
    if complete:
        batch["closing_review"] = "proposal" if batch.get("proposal") else "no_recurrent_supported_defect"
    else:
        batch.pop("closing_review", None)


def observe(root, state, config):
    key = location(root)
    if not key or state.get("workflow") != "operator/v1":
        return
    last = int(Path(state["previous_report"]).parent.name) if state.get("previous_report") else 0
    if not last:
        return
    terminal = state.get("phase") == "done" and state["status"] in {"passed", "exhausted"}
    previous = database()["runs"].get(key, {})
    if previous.get("run_id") not in (None, state["run_id"]):
        raise ValueError("Archived experiment path was reused by a different run")
    indexed = previous.get("last_round", 0) if previous.get("index_version") == 3 else 0
    if indexed == last and previous.get("terminal") == terminal:
        return
    new = {str(n): inspect_round(root, state, n) for n in range(indexed + 1, last + 1)}
    with transaction() as data:
        entry = data["runs"].setdefault(key, {"policy": config.get("outer_policy", CONTROL), "rounds": {}})
        if entry.get("run_id") not in (None, state["run_id"]) or entry["policy"] != config.get("outer_policy", CONTROL):
            raise ValueError("Run identity or harness policy differs from the registry")
        if entry.get("last_round", 0) > last:
            return
        entry.update(run_id=state["run_id"], operator=config["operator"], last_round=last, terminal=terminal,
                     index_version=3)
        entry["rounds"].update(new)
        batches = [name for name, b in data["batches"].items() if key in b["members"]]
        if not batches:
            # Standalone experiments sharing one policy can corroborate each other
            # even if no campaign manifest was supplied.
            name = "standalone-" + entry["policy"]
            group = data["batches"].setdefault(name, {"members": {}, "policy": entry["policy"]})
            group["members"][key] = 0
            batches.append(name)
        for name in batches:
            reconcile(data, name)


def sync(root):
    if (root / "state.json").is_file():
        observe(root, read_json(root / "state.json"), read_json(root / "config.json"))
