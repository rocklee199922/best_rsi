"""Find a reproducible precision-recovery starting point in registered CANNBench runs."""

from pathlib import Path

from cannbench.adapter import parse_report
from harness.operator_history import runs
from harness.runtime import Blocked, file_digest, read_json, tree_digest


def contract(root, config):
    command = config.get("measure", [])
    if len(command) != 3 or Path(command[1]).resolve() != Path(__file__).with_name("adapter.py").resolve():
        return None
    settings_path = Path(command[2])
    settings = read_json(settings_path)
    cases = config["cases"]
    if cases != settings.get("cases") or config["operator"] != settings.get("operator"):
        return None
    official = settings_path.parent / "official"
    files = ["proto.yaml", "golden.py", "cases.yaml", "cases.csv", "desc.md"]
    state = read_json(root / "state.json")
    reference = root / state["reference"]
    if (tree_digest(reference) != state["reference_sha256"]
            or file_digest(reference / "golden.py") != file_digest(official / "golden.py")):
        return None
    return (config["goal"], config["environment"], settings["runner_revision"], settings["task_dir"], settings["build_soc"], tuple(cases),
            tuple(file_digest(official / name) for name in files))


def archived_attempts(peer, config):
    tree = read_json(peer / "evolution.json")
    nodes = {node["id"]: node for node in tree["nodes"]}
    for path in sorted((peer / "rounds").glob("*/report.json")):
        for attempt in read_json(path).get("attempts", []):
            node = nodes.get(attempt.get("version"))
            if not node or not node.get("source_digest") or node["source_digest"] != attempt.get("candidate_sha256"):
                continue
            side = attempt.get("cannbench", {}).get("results", {}).get("candidate", {})
            if not side.get("report") or not attempt.get("artifact_subdir"):
                continue
            work = (path.parent / attempt["artifact_subdir"]).resolve()
            report = (work / side["report"]).resolve()
            source = (peer / node["source"]).resolve()
            if not (work.is_relative_to(path.parent.resolve()) and report.is_relative_to(work)
                    and source.is_relative_to(peer.resolve()) and source.is_dir() and report.is_file()):
                continue
            try:
                request = read_json(work / "measure/request.json")
                if (request.get("candidate_sha256") != node["source_digest"]
                        or request.get("cases") != config["cases"] or request.get("evidence_kind") != "device"):
                    continue
                raw = read_json(report)
                if raw.get("result_stage") != "final":
                    continue
                rows = parse_report(raw, config["operator"], config["cases"], 0)["cases"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
            failures = {case: row["status"] for case, row in rows.items() if not row["passed"]}
            operator = next(op for op in raw["operators"] if op["operator"] == config["operator"])
            outputs = {row["case_id"]: [out["name"] for out in (row.get("accuracy") or {}).get("output_results", [])
                                        if out.get("passed") is False and out.get("name")] for row in operator["cases"]}
            yield {"run_id": tree["run_id"], "version": node["id"], "source": str(source),
                   "source_digest": node["source_digest"], "report": str(report),
                   "passed": len(rows) - len(failures), "total": len(rows), "failures": failures,
                   "failed_outputs": {case: outputs.get(rows[case]["case_id"], []) for case in failures}}


def best_partial(root, store, config):
    try:
        current_contract = contract(root, config)
    except (Blocked, OSError, KeyError, ValueError):
        return None
    if current_contract is None:
        return None
    local_best = 0
    candidates = []
    for peer in runs(root, store, config["operator"]):
        try:
            peer_config = read_json(peer / "config.json")
            if contract(peer, peer_config) != current_contract:
                continue
            for item in archived_attempts(peer, peer_config):
                if peer == root:
                    local_best = max(local_best, item["passed"])
                elif 0 < item["passed"] < item["total"]:
                    candidates.append(item)
        except (Blocked, OSError, ValueError, KeyError):
            continue  # An incomplete peer archive is not evidence for a starting point.
    for item in sorted(candidates, key=lambda item: -item["passed"]):
        if item["passed"] <= local_best:
            break
        try:
            if tree_digest(Path(item["source"])) == item["source_digest"]:
                return item
        except (Blocked, OSError):
            continue
    return None
