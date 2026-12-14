"""Find consecutive, distinct candidates with verified correctness or performance failures."""

from pathlib import Path

from harness.runtime import read_json


def precision_cases(attempt, round_dir):
    failed = {case for case, row in attempt.get("precision", {}).items() if row.get("passed") is False}
    if not failed or "cannbench" not in attempt:
        return sorted(failed)
    candidate = attempt["cannbench"]["results"].get("candidate", {})
    rows = candidate.get("cases", {})
    confirmed = {case for case in failed if rows.get(case, {}).get("status") in
                 ("precision_mismatch", "precision_unstable") or
                 (rows.get(case, {}).get("passed") and attempt["precision"][case].get("invariant_checks"))}
    # Some CANNBench versions classify a dtype mismatch as compile_runtime_error.
    # Only a precision diagnostic in the candidate's official report disambiguates it.
    ambiguous = {case for case in failed if rows.get(case, {}).get("status") == "compile_runtime_error"}
    if ambiguous and candidate.get("report") and attempt.get("artifact_subdir"):
        report = round_dir / attempt["artifact_subdir"] / candidate["report"]
        if report.is_file():
            ids = {rows[case]["case_id"]: case for case in ambiguous}
            for operator in read_json(report).get("operators", []):
                for row in operator["cases"]:
                    if row["case_id"] in ids and str(row.get("error_msg", "")).startswith("精度不达标"):
                        confirmed.add(ids[row["case_id"]])
    return sorted(confirmed)


def unsuccessful_streak(run: Path, state, threshold, *, separate_performance=False):
    """Return the triggering evidence, ordered oldest first, or an empty list."""
    seen_versions, seen_sources, streak = set(), set(), []
    for number in range(state["round"], 0, -1):
        folder = run / "rounds" / f"{number:03d}"
        archive = folder / "report.json"
        if archive.is_file():
            attempts = read_json(archive)["attempts"]
        elif number == state["round"]:
            attempts = state.get("history", [])
        else:
            continue
        for attempt in reversed(attempts):
            if attempt.get("evidence_kind") != "device":
                continue
            outcome = attempt["outcome"]
            if outcome in ("improved", "baseline_ready"):
                return []
            if outcome not in ("precision_failed", "no_gain", "regressed"):
                continue
            source, version = attempt.get("candidate_sha256"), attempt.get("version")
            if not version or version in seen_versions or (source and source in seen_sources):
                continue
            if source and source == attempt.get("baseline_sha256"):
                continue
            item = {"version": version, "outcome": outcome}
            if outcome == "precision_failed":
                cases = precision_cases(attempt, folder)
                if not cases:
                    continue
                if separate_performance and streak and streak[0]["outcome"] != "precision_failed":
                    return []
                item["failed_cases"] = cases
            elif not attempt.get("performance") or (
                    "cannbench" in attempt and len(attempt["cannbench"].get("pairs", [])) != 5):
                continue
            elif separate_performance and streak and streak[0]["outcome"] == "precision_failed":
                return []
            seen_versions.add(version)
            seen_sources.add(source)
            item["report"] = (archive if archive.is_file() else folder / attempt["artifact_subdir"] /
                              "report.json").relative_to(run).as_posix()
            streak.append(item)
            if len(streak) == threshold:
                return list(reversed(streak))
    return []


def role_tier(run, state, request, policy, memory):
    role, number = request["role"], request["round"]
    if role == "tester":
        return "low", "fixed_verification", []
    violations = memory.get("violations", [])
    if len(violations) >= policy["implementation_failures"]:
        return ("high", "repeated_implementation_mismatch", violations) if role == "implementer" else (
            "low", "implementation_repair", [])
    if role == "designer":
        if memory.get("designer_round") == number:
            return "high", "finish_design_round", memory.get("design_evidence", [])
        streak = unsuccessful_streak(run, state, policy["after_unsuccessful_candidates"], separate_performance=True)
        previous_design = memory.get("design_evidence") or []
        if streak and (not previous_design or streak[-1]["version"] != previous_design[-1]["version"]):
            return "high", "review_failed_candidates", streak
    return "low", "default", []


def record_assessment(run, state, request, answer, memory, limit):
    """Count an implementation defect only with a design quote, source quote and failed case."""
    report = request["measurement"]
    version, source = report.get("version"), report.get("candidate_sha256")
    if not version or not source or report.get("evidence_kind") != "device":
        return
    previous = memory.get("violations", [])
    if report["outcome"] in ("baseline_ready", "improved", "no_gain", "regressed"):
        memory["violations"] = []
        return
    if report["outcome"] != "precision_failed":
        return
    if previous and report["precision"].get(previous[-1]["case"], {}).get("passed") is True:
        previous = memory["violations"] = []
    if answer.get("implementation_follows_design") is True:
        memory["violations"] = []
        return
    defect = answer.get("implementation_mismatch")
    if not isinstance(defect, dict):
        if len(previous) < limit and previous and previous[-1]["source"] != source:
            memory["violations"] = []
        return
    case, requirement, filename, snippet = (defect.get(k) for k in ("case", "requirement", "file", "code"))
    if not all(isinstance(v, str) and v.strip() for v in (case, requirement, filename, snippet)):
        return
    folder = run / "rounds" / f"{request['round']:03d}"
    if case not in precision_cases(report, folder) or source != state.get("candidate_sha256"):
        return
    if not any(requirement in str(request["design"].get(k, "")) for k in ("structure", "hypothesis", "expected_signal")):
        return
    root = (run / state["candidate"]).resolve()
    path = (root / filename).resolve()
    if not path.is_relative_to(root) or not path.is_file() or snippet not in path.read_text(encoding="utf-8", errors="replace"):
        return
    if previous and (previous[-1]["requirement"], previous[-1]["case"]) != (requirement, case):
        previous = []
    if not any(v["source"] == source or v["version"] == version for v in previous):
        previous = [*previous, {"version": version, "source": source, "case": case, "requirement": requirement,
                                "file": path.relative_to(root).as_posix(), "code": snippet,
                                "report": (folder / report["artifact_subdir"] / "report.json").relative_to(run).as_posix()}]
    memory["violations"] = previous[-limit:]
