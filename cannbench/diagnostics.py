"""Diagnostic hints for RSI. These never constitute a measurement or a ranking."""
from pathlib import Path
import re

from harness.runtime import Blocked, read_json, tree_digest


def latest(request):
    for key in ("measurement", "feedback", "parent_measurement", "report", "previous_report"):
        item = request.get(key)
        if isinstance(item, dict) and item:
            return (item.get("attempts") or [item])[-1]
    return {}


def classify(report, details=None):
    """Split mixed runner failures. An unexecuted case has no observed numerical error."""
    candidate = report.get("cannbench", {}).get("results", {}).get("candidate", {})
    rows = candidate.get("cases", {})
    checks = report.get("precision", {})
    groups = {"precision": [], "runtime": [], "skipped": []}
    for case in dict.fromkeys([*rows, *checks]):
        row, check = rows.get(case, {}), checks.get(case, {})
        if row.get("passed") is not False and check.get("passed") is not False:
            continue
        status = row.get("status") or check.get("status")
        message = str((details or {}).get(case, {}).get("official_message", ""))
        if status in ("cascade_device", "cascade", "skipped", "reference_invalid", "perf_unmeasured"):
            kind = "skipped"
        elif status in ("compile_runtime_error", "runtime_error", "runtime_failed", "crash", "timeout"):
            kind = "precision" if message.startswith("精度不达标") else "runtime"
        elif status in ("precision_mismatch", "precision_unstable") or check.get("passed") is False:
            kind = "precision"
        else:
            continue
        groups[kind].append(case)
    return groups


def preflight(run, config, source, version=None):
    """Read an independent correctness-only result for this exact implementation work ID.

    Support validation/rN-draft-ID-* and rN-vK-ID-* from the original runner.
    Legacy results without a digest remain explicitly unverified diagnostic hints.
    """
    run, source = run.resolve(), source.resolve()
    if not source.is_relative_to(run / "rounds") or not source.is_dir():
        return None
    work = source.parent
    ident = re.fullmatch(r"\d+-implement-([a-f0-9]{8})", work.name)
    if not ident or not work.parent.name.isdecimal() or work.parent.parent != run / "rounds":
        return None
    number = int(work.parent.name)
    suffix = "draft"
    if version:
        match = re.fullmatch(r".+_round" + str(number) + r"_(v\d+)", version)
        if not match or source.name != "submitted":
            return None
        suffix = match[1]
    elif source.name != "candidate":
        return None
    base = run.parent / "validation"
    if not base.is_dir() or base.resolve().parent != run.parent:
        return None
    prefix = f"r{number}-{suffix}-{ident[1]}-"
    found = list(base.glob(prefix + "*/result.json"))
    if not found:
        return None
    try:
        # Never fall back to a stale failure if a more recent report is invalid or passed.
        path = max(found, key=lambda p: p.stat().st_mtime_ns)
        if path.resolve() != path:
            return None
        result = read_json(path)
        report = Path(result["report"]).resolve()
        directory = path.parent / "measurement"
        if report.parent != directory / "reports" or not report.match("cann_correctness_eval_*.json"):
            return None
        exit_file = directory / "exit-code"
        if exit_file.resolve() != exit_file or not report.is_file():
            return None
        code = int(exit_file.read_text(encoding="utf-8-sig").strip())
        if code == 75:
            return None
        from cannbench.adapter import parse_report
        raw = read_json(report)
        facts = parse_report(raw, config["operator"], config["cases"], code, correctness_only=True)
        if not facts.get("cases") or facts["cases"] != result["cases"]:
            return None
        for name in ("soc", "cann"):
            target = config["environment"].get(name)
            actual = facts["environment"].get("npu" if name == "soc" else name)
            if target and actual and str(target).lower() not in ("unknown", "未知"):
                if str(target) != (actual.split(" × ")[0] if name == "soc" else str(actual)):
                    return None
        digest = tree_digest(source)
        if result.get("candidate_sha256"):
            if result["candidate_sha256"] != digest:
                return None
        elif any(p.stat().st_mtime_ns > report.stat().st_mtime_ns for p in source.rglob("*") if p.is_file()):
            return None
        op = next(o for o in raw["operators"] if o["operator"] == config["operator"])
        errors = {str(r["case_id"]): str(r.get("error_msg") or "") for r in op["cases"]}
        details = {k: {"status": r["status"], "official_message": errors[r["case_id"]][:500]}
                   for k, r in facts["cases"].items() if not r["passed"]}
        groups = classify({"cannbench": {"results": {"candidate": facts}}}, details)
        if not groups["precision"] and not groups["runtime"]:
            return None
        return {"kind": "independent_preflight", "diagnostic_only": True,
                "version": version or work.name, "source": str(source), "source_at_read": digest,
                "binding": "digest" if result.get("candidate_sha256") else "work_id_only",
                "report_path": str(report), "failure_cases": groups, "details": details}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, Blocked):
        # An incomplete or incompatible sidecar must not block the normal tester.
        return None


def draft_feedback(run, state, config):
    """A model timeout may leave a tested draft. Never cross variants or submissions."""
    for event in reversed(state["events"]):
        if event["action"] != "implement":
            break
        work = Path(event["work"])
        if (event["status"] != "blocked" or work.parent != Path("rounds") / f"{state['round']:03d}"
                or not work.name.startswith(f"{state['attempt']:02d}-implement-")):
            break
        hint = preflight(run, config, run / work / "candidate")
        if hint:
            return hint
    return None
